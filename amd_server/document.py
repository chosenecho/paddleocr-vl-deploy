"""Read pages on demand. Coordinates passed to inference use rendered pixels."""

from dataclasses import dataclass, field
from pathlib import Path
import re

from .layout import foreground, layout, runs
import numpy as np
import pymupdf
from PIL import Image, ImageOps


@dataclass
class Page:
    number: int
    image: Image.Image
    figures: list[tuple[int, int, int, int]]

    # Geometry only. Hidden OCR strings are not a reliable transcription.
    text_boxes: list[tuple[int, int, int, int]] = field(default_factory=list)

    text_counts: list[int] = field(default_factory=list)

    captions: set = field(default_factory=set)
    tiles: list = field(default_factory=list)

    def expected_chars(self, box):
        # The text layer may itself be wrong. Use only a conservative length
        # signal from blocks almost fully contained in this OCR region.
        x, y, u, v = box
        return sum(
            count
            for (a, b, c, d), count in zip(self.text_boxes, self.text_counts)
            if min(c, u) - max(a, x) >= 0.85 * (c - a)
            and min(d, v) - max(b, y) >= 0.75 * (d - b)
        )


def group_figures(figures, lines, size, captions=()):
    """Merge PDF image tiles in the same gap between body text bands."""
    w, h = size
    # A diagram label can be as wide as a narrow caption. Only the latter
    # should end a drawing. Wide prose still bounds the gap on either side.
    bands = [(t, b) for x, t, u, b in lines if u - x >= 0.22 * w or (t, b) in captions]
    if not bands:
        return figures
    # Narrow touching tiles embedded in a captioned schematic may be
    # surrounded by text labels. Keep the whole drawing up to its caption.
    grouped = []
    for top, _ in sorted(captions):
        start = max([0] + [d for x, t, u, d in lines if d <= top and u - x > 0.36 * w])
        if not 0.10 * h < top - start < 0.45 * h:
            continue
        tiles = [r for r in figures if start <= r[1] and r[3] <= top]
        labels = [r for r in lines if start <= r[1] and r[3] <= top]
        if (
            len(tiles) == 2
            and len(labels) >= 4
            and all(u - x < 0.09 * w for x, t, u, b in tiles)
            and min(r[2] for r in tiles) > max(r[0] for r in tiles)
            and max(r[1] for r in tiles) - min(r[3] for r in tiles) < 0.01 * h
            and any(x < tiles[0][0] for x, t, u, b in labels)
            and any(u > tiles[0][2] for x, t, u, b in labels)
        ):
            grouped.append((0, start, w, top))
            figures = [r for r in figures if r not in tiles]
    groups = {}
    for box in figures:
        x, t, u, b = box
        if (
            sum(t <= (a + d) / 2 <= b for a, d in bands) >= 3
            and (u - x) * (b - t) > 0.45 * w * h
        ):
            # A scan under a searchable text layer is not a separate illustration.
            continue
        if any(t < d and b > a for a, d in bands):
            # Only inline glyph tiles can be left in the text crop.
            inline = any(
                t < d and b > a and x < right and u > left
                for left, a, right, d in lines
            )
            if not inline or u - x > 0.1 * w or b - t > 0.1 * h:
                groups.setdefault(None, []).append(box)
            continue
        top = max([0] + [d for a, d in bands if d <= t])
        bottom = min([h] + [a for a, d in bands if a >= b])
        groups.setdefault((top, bottom), []).append(box)
    merged = grouped + groups.pop(None, [])
    for (top, bottom), tiles in groups.items():
        if (
            len(tiles) >= 3
            and bottom - top > 0.09 * h
            and not any(
                top <= t and b <= bottom and u - x > 0.19 * w for x, t, u, b in lines
            )
        ):
            merged.append((0, top, w, bottom))
        else:
            merged.extend(tiles)
    return sorted(set(merged), key=lambda r: r[1])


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
            boxes = []
            counts = []
            captions = set()
            for block in page.get_text("blocks", flags=0):
                if len(block[4].strip()) < 5:
                    continue
                rect = pymupdf.Rect(block[:4]) * page.rotation_matrix * matrix
                rect &= pymupdf.Rect(0, 0, *im.size)
                if not rect.is_empty:
                    boxes.append(tuple(rect.irect))
                    counts.append(sum(ch.isalnum() for ch in block[4]))
                    if re.match(r"^\s*(?:图|圖|Fig(?:ure)?\.?)\s*\d", block[4], re.I):
                        captions.add((rect.irect.y0, rect.irect.y1))
            yield Page(
                number,
                im,
                group_figures(sorted(set(figures)), boxes, im.size, captions),
                boxes,
                counts,
                captions,
                figures,
            )


def ink(image):
    return foreground(image)


def regions(page):
    for r, crop in layout(page):
        yield r.kind, crop


class IncompleteText(ValueError):
    """OCR returned no usable transcription after retry."""


def coverage_short(text, expected):
    return expected >= 100 and sum(c.isalnum() for c in text) < expected * 0.55


def _crop_text(image):
    ys, xs = np.nonzero(ink(image))
    if not len(xs):
        return None
    return ImageOps.expand(
        image.crop(
            (int(xs.min()), int(ys.min()), int(xs.max() + 1), int(ys.max() + 1))
        ),
        24,
        "white",
    )


def recognize(engine, image, limit=1024, *, retry=True, expected=0):
    """One pass, then either two independent halves or one alternate input."""
    original = image
    image = _crop_text(image)
    if image is None:
        return "", []
    if image.height <= 80 and image.width <= 1200:
        limit = min(limit, 256)
    result = engine.read(image, limit)
    flags = set(result["flags"])
    short = coverage_short(result["text"], expected)
    if (
        retry
        and (short or "truncated" in flags)
        and not flags & {"empty", "repetition"}
    ):
        h = image.height
        cut = min(
            (
                (a + b) // 2
                for a, b in runs(~ink(image).any(axis=1))
                if b - a >= 3 and 0.3 * h <= (a + b) / 2 <= 0.7 * h
            ),
            key=lambda y: abs(y - h / 2),
            default=None,
        )
        if cut is not None:
            parts = []
            notes = ["split_review"]
            for top, bottom in [(0, cut), (cut, h)]:
                piece = _crop_text(image.crop((0, top, image.width, bottom)))
                part = engine.read(piece, limit) if piece is not None else None
                if not part or part["flags"] or not part["text"].strip():
                    notes.append("text_incomplete")
                    parts.append("[此段文字未识别，见原图]")
                else:
                    parts.append(part["text"])
            joined = "\n\n".join(parts)
            if "truncated" in flags:
                if notes.count("text_incomplete") == 2:
                    raise IncompleteText("Both parts incomplete")
                return joined, list(dict.fromkeys(notes))
            if len(notes) == 1 and len(joined) > len(result["text"]):
                return joined, notes
            return result["text"], list(flags)
    if retry and (flags or short):
        padded = ImageOps.expand(original, 32, "white")
        budget = min(4096, limit * 2) if flags == {"truncated"} else limit
        second = engine.read(padded, budget)
        if (
            not second["flags"]
            and second["text"].strip()
            and (flags or len(second["text"]) > len(result["text"]))
        ):
            result = second
    if not result["text"].strip() or "truncated" in result["flags"]:
        raise IncompleteText("Incomplete text region")
    issues = list(result["flags"])
    if len(result["text"].strip()) < 10:
        issues.append("low_text")
    return result["text"], issues
