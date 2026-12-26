"""Read pages on demand. Coordinates passed to inference use rendered pixels."""

from dataclasses import dataclass
from pathlib import Path

from .layout import foreground, layout, runs
import numpy as np
import pymupdf
from PIL import Image, ImageOps


@dataclass
class Page:
    number: int
    image: Image.Image
    figures: list[tuple[int, int, int, int]]


def pages(source, *, only=None):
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
        for number in [only] if only is not None else range(1, len(doc) + 1):
            page = doc[number - 1]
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


def ink(image):
    return foreground(image)


def regions(page):
    for r, crop in layout(page):
        yield r.kind, crop


def recognize(engine, image, limit=1024, *, split=True):
    original = image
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
        second = engine.read(
            ImageOps.expand(original, 32, "white") if "empty" in flags else image,
            min(4096, limit * 2),
        )
        if not second["flags"] or len(second["text"]) > len(result["text"]):
            result = second
    if not result["text"] or "truncated" in result["flags"]:
        raise ValueError("Incomplete text region")
    issues = list(result["flags"])
    if len(result["text"].strip()) < 10:
        issues.append("low_text")
    return result["text"], issues
