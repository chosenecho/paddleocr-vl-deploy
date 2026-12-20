"""Read pages on demand. Coordinates passed to inference use rendered pixels."""

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
import pymupdf
from PIL import Image, ImageOps


@dataclass
class Page:
    number: int
    image: Image.Image
    figures: list[tuple[int, int, int, int]]


def pages(source):
    path = Path(source)
    if path.suffix.lower() != ".pdf":
        with Image.open(path) as im:
            if im.width * im.height > 40_000_000:
                raise ValueError("Image too large")
            yield Page(1, ImageOps.exif_transpose(im).convert("RGB"), [])
        return
    with pymupdf.open(path) as doc:
        if doc.needs_pass or not doc.is_pdf or not len(doc):
            raise ValueError("Unreadable PDF")
        for number, page in enumerate(doc, 1):
            scale = min(150 / 72, 1800 / max(page.rect.width, page.rect.height))
            matrix = pymupdf.Matrix(scale, scale)
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            figures = []
            for item in page.get_image_info():
                rect = pymupdf.Rect(item["bbox"]) * page.rotation_matrix * matrix
                rect &= pymupdf.Rect(0, 0, *im.size)
                if (
                    min(rect.width, rect.height) >= 32
                    and rect.get_area() < im.width * im.height * 0.75
                ):
                    figures.append(tuple(rect.irect))
            yield Page(number, im, sorted(set(figures), key=lambda r: r[1]))


def runs(mask):
    edges = np.flatnonzero(np.diff(np.r_[False, mask, False]))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist()))


def ink(image):
    return np.asarray(image.convert("L")) < 225


def locate(image):
    """Find isolated non-text regions. Never crop the entire scanned sheet."""
    w, h = image.size
    pixels = np.asarray(image)
    mask = ink(image).astype("uint8")
    color = (np.ptp(pixels, axis=2) > 18).astype("uint8")
    joined = cv2.morphologyEx(mask | color, cv2.MORPH_CLOSE, np.ones((5, 9), "uint8"))
    regions = []
    for contour in cv2.findContours(joined, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[
        0
    ]:
        x, y, a, b = cv2.boundingRect(contour)
        if a < max(50, w * 0.12) or b < max(42, h * 0.07) or a * b > w * h * 0.72:
            continue
        m = mask[y : y + b, x : x + a]
        # Reject sparse ruled tables, page frames and neighboring text lines.
        if (
            color[y : y + b, x : x + a].mean() < 0.08
            and np.median(m.mean(axis=1)) < 0.2
        ):
            continue
        regions.append(
            (max(0, x - 3), max(0, y - 3), min(w, x + a + 3), min(h, y + b + 3))
        )
    return sorted(regions, key=lambda r: r[1])


def regions(page):
    image = page.image
    boxes = page.figures or locate(image)
    text = image.copy()
    for box in boxes:
        text.paste("white", box)
    mask = ink(text)
    # A continuous central gutter with multiple aligned lines on both sides.
    columns = [(0, image.width)]
    for left, right in runs(~mask.any(axis=0)):
        if (
            right - left < 0.045 * image.width
            or not 0.36 * image.width < (left + right) / 2 < 0.64 * image.width
        ):
            continue
        if all(
            len(runs(m.any(axis=1))) >= 3 for m in (mask[:, :left], mask[:, right:])
        ):
            mid = (left + right) // 2
            columns = [(0, mid), (mid, image.width)]
            break
    for x0, x1 in columns:
        y = 0
        for box in boxes:
            if not x0 <= (box[0] + box[2]) / 2 < x1:
                continue
            stop = box[1]
            # Preserve text beside a floating illustration.
            if mask[stop : box[3], x0:x1].any():
                stop = box[3]
            if stop > y and mask[y:stop, x0:x1].any():
                yield "text", text.crop((x0, y, x1, stop))
            yield "figure", image.crop(box)
            y = max(y, box[3])
        if mask[y:, x0:x1].any():
            yield "text", text.crop((x0, y, x1, image.height))


def recognize(engine, image, limit=1024, *, split=True):
    mask = ink(image)
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return "", []
    image = ImageOps.expand(
        image.crop(
            (int(xs.min()), int(ys.min()), int(xs.max() + 1), int(ys.max() + 1))
        ),
        24,
        "white",
    )
    result = engine.read(image, limit)
    flags = result["flags"]
    # Cut at a whitespace band only. A failed half invalidates the whole page.
    if split and "truncated" in flags:
        h = image.height
        gaps = [
            (a + b) // 2
            for a, b in runs(~ink(image).any(axis=1))
            if b - a >= 3 and h * 0.3 <= (a + b) / 2 <= h * 0.7
        ]
        if gaps:
            cut = min(gaps, key=lambda y: abs(y - h / 2))
            halves = [
                recognize(
                    engine, image.crop((0, a, image.width, b)), limit, split=False
                )
                for a, b in [(0, cut), (cut, h)]
            ]
            return "\n\n".join(t for t, _ in halves), [
                "split_review",
                *halves[0][1],
                *halves[1][1],
            ]
    if "truncated" in flags or "repetition" in flags or "empty" in flags:
        second = engine.read(image, min(4096, limit * 2))
        if not second["flags"] or len(second["text"]) > len(result["text"]):
            result = second
    if not result["text"] or "truncated" in result["flags"]:
        raise ValueError("Incomplete text region")
    issues = list(result["flags"])
    if len(result["text"].strip()) < 10:
        issues.append("low_text")
    return result["text"], issues
