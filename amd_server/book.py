"""Build a portable, checked document from ordered page results."""

import io
import hashlib
import json
import os
import re
from pathlib import Path
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED
from PIL import Image

from .document import IncompleteText, coverage_short, pages, recognize
from .layout import layout
from .quality import (
    PageResult,
    PageError,
    normalize,
    read_grid,
    reconcile,
    report,
    classify,
    needs_review,
    CAPTION,
    FIGURE,
)


def covers(box, target):
    x, y, u, v = box
    left, t, r, d = target
    return max(0, min(u, r) - max(x, left)) * max(0, min(v, d) - max(y, t)) >= 0.96 * (
        r - left
    ) * (d - t)


def process_page(engine, page, *, allow_partial=False):
    n = page.number
    assets = {}
    blocks = []
    regions = []
    issues = set()
    counts = {"images": 0, "review": 0}
    evidence = dict(size=list(page.image.size), regions=regions)

    def store(image, folder):
        counts[folder] += 1
        name = f"{folder}/{n:06d}-{counts[folder]}.png"
        data = io.BytesIO()
        image.save(data, format="PNG")
        assets[name] = data.getvalue()
        return name

    for i, (reg, crop) in enumerate(layout(page, evidence=evidence), 1):
        info = dict(id=i, kind=reg.kind, box=list(reg.box), basis=reg.basis)
        regions.append(info)
        flags = []
        if reg.kind == "table":
            uncertain = []
            info["grid"] = [len(v) - 1 for v in reg.grid]
            content = read_grid(engine, page, reg.grid, uncertain)
            if content is not None:
                info.update(action="table", review=store(crop, "review"))
                if uncertain:
                    flags.append("table_cell")
                    info["uncertainCells"] = uncertain
            else:
                flags.append("table_image")
        elif reg.kind == "figure":
            content = None
        else:
            try:
                expected = page.expected_chars(reg.box)
                content, flags = recognize(engine, crop, expected=expected)
                if expected >= 100:
                    info["expectedChars"] = expected
                    if coverage_short(content, expected):
                        flags.append("coverage_short")
                if "text_incomplete" in flags and not allow_partial:
                    raise PageError(n, "text_incomplete")
            except IncompleteText as exc:
                if not allow_partial:
                    raise PageError(n, "text_incomplete") from exc
                content = ""
            if not content.strip():
                if not allow_partial:
                    raise PageError(n, "empty_text")
                name = store(crop, "review")
                info.update(action="review", review=name, issues=["text_incomplete"])
                issues.add("text_incomplete")
                blocks.append(f"[此处文字识别不完整 · 查看原图]({name})")
                continue
            content = normalize(content)
            info["action"] = "text"
            if reg.kind == "sidebar":
                flags.append("sidebar_review")
                content = "> 旁注 · " + content.replace("\n", "\n> ")
            if reg.kind == "vertical":
                flags.append("vertical_review")
            if flags:
                info["review"] = store(crop, "review")
                if "text_incomplete" in flags or "coverage_short" in flags:
                    content += f"\n\n[此处文字可能不完整 · 查看原图]({info['review']})"
        if content is None:
            name = store(crop, "images")
            info.update(action="image", image=name)
            content = f"![图 {n}-{counts['images']}]({name})"
        if flags:
            issues.update(flags)
            info["issues"] = flags
        if (
            reg.basis == "wrap_continuation"
            and i > 1
            and regions[-2]["action"] == "text"
        ):
            # A crop boundary is a soft line break, not a new paragraph.
            blocks[-1] += "\n" + content
        else:
            blocks.append(content)
    if blocks and all(r["kind"] == "figure" for r in regions):
        issues.add("image_only")
        for r in regions:
            r.setdefault("issues", []).append("image_only")
    if "marginBox" in evidence and any(r["kind"] == "text" for r in regions):
        box = evidence["marginBox"]
        issues.add("margin_review")
        regions.append(
            dict(
                id=len(regions) + 1,
                kind="margin",
                basis="isolated_lines",
                box=box,
                action="review",
                issues=["margin_review"],
                review=store(page.image.crop(box), "review"),
            )
        )
    # A missing raw component must survive even if the layout detector missed it.
    for check in evidence["visualChecks"]:
        match = next(
            (
                r
                for r in regions
                if r["kind"] in ("figure", "table", "visual")
                and covers(r["box"], check["box"])
            ),
            None,
        )
        if match is None:
            # The raw component may be only the middle of a diagram. Its
            # arrows, labels and caption can be disconnected from the strokes.
            box = [0, 0, *page.image.size]
            issue = "layout_review"
            issues.add(issue)
            match = dict(
                id=len(regions) + 1,
                kind="visual",
                box=box,
                basis=check["basis"],
                action="review",
                review=store(page.image, "review"),
                issues=[issue],
            )
            regions.append(match)
        check["region"] = match["id"]
    if not blocks and not regions:
        region = dict(
            id=1,
            kind="background",
            basis="no_strokes",
            box=[0, 0, *page.image.size],
            action="blank",
        )
        lo, hi = page.image.convert("L").getextrema()
        if evidence.get("scanNoise"):
            issues.add("scan_noise")
            region.update(
                action="review",
                review=store(page.image, "review"),
                issues=["scan_noise"],
            )
        elif hi - lo >= 3 or hi < 128:
            issues.add("uncertain_background")
            region.update(
                action="review",
                review=store(page.image, "review"),
                issues=["uncertain_background"],
            )
        else:
            issues.add("blank")
        regions.append(region)
    body = "\n\n".join(blocks)
    caption = page.captions or CAPTION.search(body)
    if caption or (not counts["images"] and re.search(FIGURE, body, re.I)):
        # One successful crop says nothing about other diagrams on this page.
        name = next((r["review"] for r in regions if r["kind"] == "visual"), None)
        if name is None:
            name = store(page.image, "review")
            regions.append(
                dict(
                    id=len(regions) + 1,
                    kind="source",
                    basis="caption" if caption else "reference",
                    box=[0, 0, *page.image.size],
                    action="review",
                    review=name,
                )
            )
            label = "查看图题所在原页" if caption else "查看图号所在原页"
            blocks.append(f"[{label}]({name})")
        issues.add("figure_source")
        evidence["figureSource"] = name
    if not blocks and assets:
        blocks.extend(f"[原页复核]({name})" for name in assets)
    evidence["assetDigests"] = {
        name: hashlib.sha256(data).hexdigest() for name, data in assets.items()
    }
    text = "\n\n".join(blocks)
    evidence["recognizedDigest"] = hashlib.sha256(text.encode()).hexdigest()
    return PageResult(
        text,
        assets,
        sorted(issues),
        evidence,
    )


def check_regions(record):
    if "regions" not in record:
        return
    n = record["page"]
    regions = record["regions"]
    w, h = record["size"]
    if not regions:
        raise PageError(n, "missing_region")
    for check in record["visualChecks"]:
        i = check["region"]
        if (
            not 1 <= i <= len(regions)
            or not covers(regions[i - 1]["box"], check["box"])
            or regions[i - 1]["kind"] not in ("figure", "visual", "table")
        ):
            raise PageError(n, "missing_figure")
    for index, r in enumerate(regions, 1):
        x, y, u, v = r["box"]
        if r["id"] != index or not (0 <= x < u <= w and 0 <= y < v <= h):
            raise PageError(n, "invalid_region")
        if r["kind"] == "figure" and not r.get("image"):
            raise PageError(n, "missing_figure")
        if r["kind"] == "table" and not (r.get("image") or r.get("review")):
            raise PageError(n, "missing_table")
        if (
            r["kind"] in ("vertical", "visual") or r["action"] == "review"
        ) and not r.get("review"):
            raise PageError(n, "missing_review")
    for key, field in (("image", "images"), ("review", "reviewImages")):
        if [r[key] for r in regions if key in r] != record[field]:
            raise PageError(n, "missing_asset")
    names = record["images"] + record["reviewImages"]
    if len(names) != len(set(names)) or set(names) != set(record["assetDigests"]):
        raise PageError(n, "missing_asset")


def artifact_manifest(rows, source):
    info = {
        "format": "book",
        "version": "1.0",
        "pageCount": len(rows),
        "generator": {"model": "PaddleOCR-VL-1.8"},
        "quality": {"reviewPages": sum(map(needs_review, rows))},
    }
    if source is not None:
        info["source"] = source
    return info


def check_manifest(info, rows):
    required = {
        "reviewLevel",
        "reviewReasons",
        "reviewImages",
        "assetDigests",
        "bodyDigest",
    }
    if any(not required <= row.keys() for row in rows):
        raise ValueError("Incomplete v1 page")
    if (
        not isinstance(info, dict)
        or info.get("format") != "book"
        or not isinstance(info.get("version"), str)
        or not re.fullmatch(r"1\.[0-9]+", info["version"])
        or type(info.get("pageCount")) is not int
        or info["pageCount"] != len(rows)
        or not isinstance(info.get("generator"), dict)
        or not isinstance(info["generator"].get("model"), str)
        or not info["generator"]["model"]
        or not isinstance(info.get("quality"), dict)
        or type(info["quality"].get("reviewPages")) is not int
        or info["quality"]["reviewPages"] != sum(map(needs_review, rows))
    ):
        raise ValueError("Invalid book manifest")
    if "source" in info:
        source = info["source"]
        sha = source.get("sha256") if isinstance(source, dict) else None
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("Invalid source digest")


def verify(path, count):
    with ZipFile(path) as z:
        if z.testzip() or len(set(z.namelist())) != len(z.namelist()):
            raise ValueError("Invalid archive")
        manifest = json.loads(z.read("pages.json"))
        if [p["page"] for p in manifest] != list(range(1, count + 1)) or count < 1:
            raise ValueError("Invalid page sequence")
        text = z.read("document.md").decode()
        expected = report(manifest)
        if all(set(r) == {"page", "issues", "images"} for r in manifest):
            expected = "\n".join(
                ["# 质量报告"]
                + [
                    f"- 第 {r['page']} 页 · {', '.join(r['issues'])}"
                    for r in manifest
                    if r["issues"]
                ]
            )
        if z.read("quality.md").decode() != expected:
            raise ValueError("Quality report mismatch")
        parts = re.split(r"<!-- page (\d+) -->", text)
        if parts[0].strip() or parts[1::2] != [str(i) for i in range(1, count + 1)]:
            raise ValueError("Invalid Markdown page order")
        if any("reviewLevel" in r for r in manifest):
            expected_rows = [dict(r) for r in manifest]
            classify(expected_rows)
            if expected_rows != manifest:
                raise ValueError("Inconsistent review classification")
        entries = set(z.namelist())
        expected_files = {"document.md", "quality.md", "pages.json"}
        if "manifest.json" in entries:
            check_manifest(json.loads(z.read("manifest.json")), manifest)
            expected_files.add("manifest.json")
        for record, section in zip(manifest, parts[2::2], strict=True):
            check_regions(record)
            n = record["page"]
            if (
                "bodyDigest" in record
                and hashlib.sha256(section.strip().encode()).hexdigest()
                != record["bodyDigest"]
            ):
                raise PageError(n, "body_mismatch")
            if "figureSource" in record and (
                record["figureSource"] not in record["reviewImages"]
                or f"({record['figureSource']})" not in section
            ):
                raise PageError(n, "missing_figure_source")
            refs = re.findall(r"!\[[^\]]*\]\(([^)]*)\)", section)
            if refs != record["images"] or re.search(r"<img\b", section, re.I):
                raise PageError(n, "unresolved_image")
            for field, folder in (("images", "images"), ("reviewImages", "review")):
                for name in record.get(field, []):
                    if not re.fullmatch(rf"{folder}/{n:06d}-\d+\.png", name):
                        raise PageError(n, "invalid_image_path")
                    expected_files.add(name)
                    if name not in entries:
                        raise PageError(n, "missing_asset")
                    data = z.read(name)
                    if (
                        "assetDigests" in record
                        and hashlib.sha256(data).hexdigest()
                        != record["assetDigests"][name]
                    ):
                        raise PageError(n, "asset_mismatch")
                    with Image.open(io.BytesIO(data)) as im:
                        im.verify()
        if expected_files != entries:
            raise ValueError("Unlisted archive entry")


def publish(records, count, path, *, source=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        target = Path(tmp) / "book.zip"
        manifest = []
        bodies = []
        with ZipFile(target, "w", compression=ZIP_DEFLATED) as z:
            for number, result in records:
                text, assets, issues = result[:3]
                if number != len(manifest) + 1:
                    raise PageError(number, "page_order")
                record = dict(
                    page=number,
                    images=[],
                    reviewImages=[],
                    issues=list(issues),
                    **getattr(result, "evidence", {}),
                )
                for name, data in assets.items():
                    field = "reviewImages" if name.startswith("review/") else "images"
                    record[field].append(name)
                    z.writestr(name, data, compress_type=ZIP_STORED)
                check_regions(record)
                if "assetDigests" not in record:
                    record["assetDigests"] = {
                        name: hashlib.sha256(data).hexdigest()
                        for name, data in assets.items()
                    }
                if (
                    "recognizedDigest" in record
                    and hashlib.sha256(text.encode()).hexdigest()
                    != record["recognizedDigest"]
                ):
                    raise PageError(number, "incomplete_regions")
                manifest.append(record)
                bodies.append(text)
            reconcile(manifest, bodies)
            classify(manifest)
            with z.open("document.md", "w") as body:
                for n, content in enumerate(bodies, 1):
                    for region in manifest[n - 1].get("regions", []):
                        if region["kind"] == "visual":
                            content += f"\n\n[图形与文字边界待核对 · 查看整页原图]({region['review']})"
                    if not content and "blank" not in manifest[n - 1]["issues"]:
                        raise PageError(n, "empty_page")
                    manifest[n - 1]["bodyDigest"] = hashlib.sha256(
                        content.strip().encode()
                    ).hexdigest()
                    body.write(f"<!-- page {n} -->\n\n{content}\n\n".encode())
            z.writestr("quality.md", report(manifest))
            z.writestr("pages.json", json.dumps(manifest, ensure_ascii=False))
            info = artifact_manifest(manifest, source)
            z.writestr("manifest.json", json.dumps(info, ensure_ascii=False))
        verify(target, count)
        os.replace(target, path)
        return info["quality"]["reviewPages"]


def build(engine, source, target):
    import pymupdf

    count = 1
    if Path(source).suffix.lower() == ".pdf":
        with pymupdf.open(source) as pdf:
            count = len(pdf)

    def records():
        for page in pages(source):
            result = process_page(engine, page, allow_partial=count > 1)
            print(
                f"page={page.number} images={len(result[1])} issues={result[2]}",
                flush=True,
            )
            yield page.number, result

    with open(source, "rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    publish(
        records(),
        count,
        target,
        source={"sha256": digest, "filename": Path(source).name},
    )


if __name__ == "__main__":
    import argparse
    from .engine import Engine

    parser = argparse.ArgumentParser()
    parser.add_argument("model")
    parser.add_argument("source")
    parser.add_argument("target")
    args = parser.parse_args()
    engine = Engine(args.model)
    try:
        build(engine, args.source, args.target)
    finally:
        engine.close()
