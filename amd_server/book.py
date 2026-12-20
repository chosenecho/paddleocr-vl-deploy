"""Build a portable, checked document from ordered page results."""

import io
import json
import os
import re
from pathlib import Path
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED
from PIL import Image

from .document import pages, regions, recognize


def process_page(engine, page):
    assets = {}
    contents = []
    issues = []
    for kind, region in regions(page):
        if kind == "figure":
            name = f"images/{page.number:06d}-{len(assets) + 1}.png"
            data = io.BytesIO()
            region.save(data, format="PNG")
            assets[name] = data.getvalue()
            contents.append(f"![图 {page.number}-{len(assets)}]({name})")
        else:
            text, flags = recognize(engine, region)
            contents.append(text)
            issues.extend(flags)
    if not contents:
        issues.append("blank")
    return "\n\n".join(contents), assets, sorted(set(issues))


def verify(path, count):
    with ZipFile(path) as z:
        if z.testzip() or len(set(z.namelist())) != len(z.namelist()):
            raise ValueError("Invalid archive")
        manifest = json.loads(z.read("pages.json"))
        if [p["page"] for p in manifest] != list(range(1, count + 1)) or count < 1:
            raise ValueError("Invalid page sequence")
        text = z.read("document.md").decode()
        z.read("quality.md").decode()
        parts = re.split(r"<!-- page (\d+) -->", text)
        if parts[1::2] != [str(i) for i in range(1, count + 1)]:
            raise ValueError("Invalid Markdown page order")
        for record, section in zip(manifest, parts[2::2], strict=True):
            refs = re.findall(r"!\[[^\]]*\]\(([^)]*)\)", section)
            if refs != record["images"] or re.search(r"<img\b", section, re.I):
                raise ValueError("Unresolved image reference")
            for name in record["images"]:
                if not re.fullmatch(rf"images/{record['page']:06d}-\d+\.png", name):
                    raise ValueError("Invalid figure path")
                with Image.open(io.BytesIO(z.read(name))) as im:
                    im.verify()


def publish(records, count, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        target = Path(tmp) / "book.zip"
        manifest = []
        report = ["# 质量报告"]
        with ZipFile(target, "w", compression=ZIP_DEFLATED) as z:
            with tempfile.TemporaryFile(dir=tmp) as body:
                for number, (text, assets, issues) in records:
                    if number != len(manifest) + 1:
                        raise ValueError("Out of order page")
                    for name, data in assets.items():
                        z.writestr(name, data, compress_type=ZIP_STORED)
                    manifest.append(
                        dict(page=number, images=list(assets), issues=issues)
                    )
                    body.write(f"<!-- page {number} -->\n\n{text}\n\n".encode())
                    if issues:
                        report.append(f"- 第 {number} 页 · {', '.join(issues)}")
                body.seek(0)
                z.writestr("document.md", body.read())
            z.writestr("quality.md", "\n".join(report))
            z.writestr("pages.json", json.dumps(manifest))
        verify(target, count)
        os.replace(target, path)


def build(engine, source, target):
    import pymupdf

    count = 1
    if Path(source).suffix.lower() == ".pdf":
        with pymupdf.open(source) as pdf:
            count = len(pdf)

    def records():
        for page in pages(source):
            result = process_page(engine, page)
            print(
                f"page={page.number} images={len(result[1])} issues={result[2]}",
                flush=True,
            )
            yield page.number, result

    publish(records(), count, target)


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
