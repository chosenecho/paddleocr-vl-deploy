"""Layout evidence in rendered coordinates. Never modify the source pixels."""

from dataclasses import dataclass
import cv2
import numpy as np


@dataclass
class Region:
    kind: str
    box: tuple
    basis: str
    grid: tuple | None = None


def runs(mask):
    edges = np.flatnonzero(np.diff(np.r_[False, mask, False]))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist()))


def foreground(image, *, faint=True):
    gray = np.asarray(image.convert("L"))
    # A slow change of paper colour is not a stroke. Preserve fine pale strokes.
    contrast = cv2.subtract(cv2.GaussianBlur(gray, (21, 21), 5), gray)
    mask = (contrast >= 17).astype("uint8")
    # Rescue pale, coherent glyphs without accepting isolated specks.
    weak = (contrast >= 6).astype("uint8")
    support = cv2.boxFilter(weak, cv2.CV_32F, (41, 13), normalize=False)
    if faint:
        mask |= (
            weak
            & (support > 48)
            & (cv2.boxFilter(mask, cv2.CV_32F, (41, 13), normalize=False) < 3)
        )
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    keep = (stats[:, cv2.CC_STAT_AREA] >= 3) & (
        (stats[:, cv2.CC_STAT_HEIGHT] >= 5) | (stats[:, cv2.CC_STAT_WIDTH] >= 5)
    )
    keep[0] = False
    return keep[labels]


def centers(projection):
    return [(a + b - 1) // 2 for a, b in runs(projection)]


def overlap(a, b):
    x, y, r, d = a
    left, t, u, v = b
    area = max(0, min(r, u) - max(x, left)) * max(0, min(d, v) - max(y, t))
    return area / min((r - x) * (d - y), (u - left) * (v - t))


def paired_diagrams(mask, horizontal, vertical_lines):
    """Two adjacent diagrams can each be smaller than a standalone chart.

    Keep the labels joined to the line work, but leave separated captions for OCR.
    """
    h, w = mask.shape
    joined = cv2.dilate(mask.astype("uint8"), np.ones((5, 5), "uint8"))
    stats = cv2.connectedComponentsWithStats(joined)[2][1:]
    boxes = []
    for x, y, a, b, _ in stats.tolist():
        if not (0.16 * w <= a < 0.5 * w and 0.06 * h <= b < 0.5 * h):
            continue
        if (
            horizontal[y : y + b, x : x + a].sum() < a
            or vertical_lines[y : y + b, x : x + a].sum() < b
            or not mask[y + 6 : y + b - 6, x + 6 : x + a - 6].any()
        ):
            continue
        boxes.append((x, y, x + a, y + b))
    for left, top, right, bottom in boxes:
        peers = [
            y
            for x, y, u, v in boxes
            if (right < x or u < left)
            and abs(v - bottom) < 0.03 * h
            and min(v, bottom) - max(y, top) > 0.05 * h
        ]
        if peers:
            common_top = min(top, *peers)
            if not mask[common_top:top, left:right].any():
                top = common_top
            yield Region("figure", (left, top, right, bottom), "paired_diagrams")


def grid_regions(mask):
    h, w = mask.shape

    def lines(m, n):
        return cv2.morphologyEx(
            m.astype("uint8"), cv2.MORPH_OPEN, np.ones((1, n), "uint8")
        )

    hor = lines(mask, max(32, w // 17))
    ver = lines(mask.T, max(30, h // 40)).T
    paired = list(paired_diagrams(mask, hor, ver))
    connected = cv2.dilate(hor | ver, np.ones((5, 5), "uint8"))
    for contour in cv2.findContours(
        connected, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
    )[0]:
        x, y, a, b = cv2.boundingRect(contour)
        if a < w * 0.22 or b < h * 0.055 or a * b > w * h * 0.88:
            continue
        xs = [x + i for i in centers(ver[y : y + b, x : x + a].sum(0) > b * 0.48)]
        ys = [y + i for i in centers(hor[y : y + b, x : x + a].sum(1) > a * 0.35)]
        if not xs or not ys:
            continue
        if len(xs) == len(ys) == 2:
            # A simple frame around text has no interior connected to its rim.
            interior = mask[ys[0] + 5 : ys[-1] - 5, xs[0] + 5 : xs[-1] - 5]
            if not interior.any() or not any(
                max(cw / a, ch / b) > 0.3
                for _, _, cw, ch, _ in cv2.connectedComponentsWithStats(
                    interior.astype("uint8")
                )[2][1:]
            ):
                continue
        # A closed lattice with text in most cells can support table recovery.
        if (
            3 <= len(xs) <= 25
            and 3 <= len(ys) <= 120
            and (xs[-1] - xs[0]) > 0.85 * a
            and (ys[-1] - ys[0]) > 0.85 * b
        ):
            cells = [
                mask[t + 5 : d - 5, left + 5 : r - 5]
                for t, d in zip(ys, ys[1:])
                for left, r in zip(xs, xs[1:])
            ]
            if sum(int(m.sum()) > 25 for m in cells) >= 0.55 * len(cells):
                yield Region("table", (x, y, x + a, y + b), "ruled_grid", (xs, ys))
                continue
        if any(overlap((x, y, x + a, y + b), p.box) > 0.5 for p in paired):
            continue
        # Include nearby axis labels, stopping before the next caption/text line.
        top = max(0, y - 10)
        bottom = min(h, y + b + 5)
        for t, d in runs(mask[bottom:].sum(1) > max(3, w // 250)):
            if t < max(6, h // 100) and d < max(24, h // 36):
                bottom = min(h, bottom + d + 3)
            break
        left = max(0, x - w // 9)
        right = min(w, x + a + w // 12)
        yield Region("figure", (left, top, right, bottom), "axes")
    yield from sorted(paired, key=lambda r: r.box[0])


def pictures(image, mask):
    w, h = image.size
    rgb = np.asarray(image)
    # Subtract paper tint before considering colour evidence.
    chroma = rgb.astype(np.int16) - rgb[:, :, 1:2]
    sample = chroma[::12, ::12]
    tone = np.median(sample, axis=(0, 1)).astype(np.int16)
    color = np.max(np.abs(chroma - tone), axis=2) > 18
    joined = cv2.morphologyEx(
        (mask | color).astype("uint8"), cv2.MORPH_CLOSE, np.ones((5, 9), "uint8")
    )
    for contour in cv2.findContours(joined, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[
        0
    ]:
        x, y, a, b = cv2.boundingRect(contour)
        if a < max(50, w * 0.12) or b < max(42, h * 0.07) or a * b > w * h * 0.72:
            continue
        m = mask[y : y + b, x : x + a]
        if color[y : y + b, x : x + a].mean() < 0.08 and np.median(m.mean(1)) < 0.24:
            continue
        yield Region(
            "figure",
            (max(0, x - 3), max(0, y - 3), min(w, x + a + 3), min(h, y + b + 3)),
            "image_texture",
        )


def graphics(page, mask):
    found = []
    for reg in [
        *(Region("figure", box, "pdf") for box in page.figures),
        *grid_regions(mask),
        *([] if vertical(mask) else pictures(page.image, mask)),
    ]:
        if not any(overlap(reg.box, old.box) > 0.5 for old in found):
            found.append(reg)
    return sorted(found, key=lambda r: r.box[1])


def vertical(mask):
    h, w = mask.shape
    cols = runs(mask.sum(0) > h * 0.08)
    widths = [b - a for a, b in cols if b - a >= w * 0.02]
    return (
        len(widths) >= 5
        and np.std(widths) < 0.35 * np.mean(widths)
        and sum(b - a > w * 0.004 for a, b in runs(mask.sum(0) < h * 0.03)) >= 5
        and (mask.sum(1) > w * 0.015).mean() > 0.62
    )


def visual_checks(page, mask):
    """Inspect raw components independently of the layout/crop decisions."""
    h, w = mask.shape
    for box in page.figures:
        yield dict(box=list(box), basis="pdf")
    _, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype("uint8"))
    for index, (x, y, a, b, pixels) in enumerate(stats[1:].tolist(), 1):
        if a < w * 0.22 or b < h * 0.055 or a * b > w * h * 0.88:
            continue
        region = labels[y : y + b, x : x + a] == index
        # Ignore bare rectangles. A chart or an illustration has interior ink.
        if (
            pixels > 2 * (a + b)
            and region[b // 8 : -b // 8, a // 8 : -a // 8].mean() > 0.01
        ):
            yield dict(box=[x, y, x + a, y + b], basis="connected_ink")


def side_column(mask):
    h, w = mask.shape
    starts = [a for a, b in runs(mask.sum(0) > h * 0.08) if b - a >= w * 0.02]
    if not starts or not 0.05 * w < starts[0] < 0.24 * w:
        return None
    right = starts[0] - w // 60
    bands = [(a, b) for a, b in runs(mask[:, :right].sum(1) > 3) if b - a >= h * 0.012]
    if len(bands) >= 3 and bands[-1][0] > h * 0.7 and bands[0][0] > h * 0.1:
        return [0, bands[0][0], right, bands[-1][1]]


def marginal_note(mask):
    # Several short stacked lines confined to a corner can be a library mark.
    # The model may concatenate the last line with the book's actual heading.
    h, w = mask.shape
    if min(h, w) < 300:
        return None
    top, bottom = h // 35, h // 7
    inset = w // 16
    inner = mask[top:bottom, inset:-inset]
    for side in (inner, inner[:, ::-1]):
        strokes = side[:, : w // 6]
        isolated = (strokes.sum(1) > 3) & (side[:, w // 6 :].sum(1) < 3)
        lines = [(a, b) for a, b in runs(isolated) if b - a >= max(4, h // 160)]
        if len(lines) >= 3 and lines[-1][1] - lines[0][0] > h * 0.035:
            return [0, top, w, min(h, h // 5)]


def layout(page, *, evidence=None):
    image = page.image
    mask = foreground(image)
    strong = foreground(image, faint=False)
    if evidence is not None:
        evidence["visualChecks"] = list(visual_checks(page, strong))
        note = marginal_note(strong)
        if note:
            evidence["marginBox"] = note
        evidence["background"] = [
            dict(box=[0, a, image.width, b], basis="no_stroke_rows")
            for a, b in runs(~mask.any(1))
            if b - a >= image.height * 0.15
        ]
        # Require a physical margin as well as recurring OCR text.
        h = image.height
        inset = max(1, image.width // 12)
        middle = strong[:, inset:-inset].sum(1)
        bands = []
        for a, b in runs(middle > 3):
            if bands and a - bands[-1][1] <= h * 0.006:
                bands[-1] = (bands[-1][0], b)
            else:
                bands.append((a, b))
        bands = [
            (a, b)
            for a, b in bands
            if middle[a:b].sum() > 18
            and not (b - a <= 3 and middle[a:b].max() > image.width * 0.55)
            and not (
                (a < h * 0.03 or b > h * 0.97)
                and middle[a:b].max() > image.width * 0.35
            )
        ]
        if len(bands) >= 3:
            evidence["edges"] = [
                bands[0][1] < h * 0.14 and bands[1][0] - bands[0][1] > h * 0.012,
                bands[-1][0] > h * 0.86 and bands[-1][0] - bands[-2][1] > h * 0.012,
            ]
    boxes = graphics(page, strong)
    text = image.copy()
    for r in boxes:
        if r.basis == "axes":
            _, t, _, v = r.box
            if not strong[t:v, : r.box[0]].any() and not strong[t:v, r.box[2] :].any():
                r.box = (0, t, image.width, v)
        text.paste("white", r.box)
        left, t, u, v = r.box
        mask[max(0, t - 2) : v + 2, max(0, left - 2) : u + 2] = False
    w, h = image.size
    # Single-pixel borders around embedded images are not new text.
    for a, b in runs(mask.any(1)):
        if b - a <= 2 and mask[a:b].sum() > w * 0.35:
            mask[a:b] = False
    is_vertical = not boxes and vertical(mask)
    if is_vertical and evidence is not None:
        evidence["sideColumn"] = side_column(strong)
    columns = [(0, w)]
    if not boxes and not is_vertical:
        for left, right in runs(~mask.any(0)):
            mid = (left + right) // 2
            if right - left < 0.045 * w or not 0.36 * w < mid < 0.64 * w:
                continue
            if all(len(runs(m.any(1))) >= 3 for m in (mask[:, :left], mask[:, right:])):
                columns = [(0, mid), (mid, w)]
                break

    def paragraph(x0, x1, y, stop):
        area = mask[y:stop, x0:x1]
        if not area.any():
            return
        x, t, a, b = cv2.boundingRect(area.astype("uint8"))
        if a < 3 and b > h * 0.2:
            return
        box = (x0 + x, y + t, x0 + x + a, y + t + b)
        yield (
            Region("vertical" if is_vertical else "text", box, "strokes"),
            text.crop(box),
        )

    for x0, x1 in columns:
        y = 0
        for r in boxes:
            left, t, u, v = r.box
            stop = v if (mask[t:v, x0:x1].sum(1) > 4).sum() > 4 else t
            if stop > y:
                yield from paragraph(x0, x1, y, stop)
            yield r, image.crop(r.box)
            y = max(y, v)
        if y < h:
            yield from paragraph(x0, x1, y, h)
