"""Layout evidence in rendered coordinates. Never modify the source pixels."""

from dataclasses import dataclass, replace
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


def axis_padding(side, limit):
    """Look outward from the plot. Do not erase prose across a gutter."""
    if not side[:, limit:].any():
        return min(limit, side.shape[1])
    gaps = runs(~side[:, :limit].any(0))
    if gaps:
        start, end = max(gaps, key=lambda gap: gap[1] - gap[0])
        if end - start >= 6:
            return (start + end) // 2
    return limit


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
        band = mask[top:bottom]
        left = x - axis_padding(band[:, :x][:, ::-1], w // 9)
        right = x + a + axis_padding(band[:, x + a :], w // 12)
        # A lone L-shaped border is weak evidence if cropping cuts through ink.
        if len(xs) == len(ys) == 1 and any(
            band[:, edge - 1 : edge + 1].all(1).sum() >= 5
            for edge in (left, right) if 0 < edge < w
        ):
            continue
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


def compact_diagrams(mask):
    """Keep short flow charts with connected branches and disconnected labels."""
    h, w = mask.shape
    if min(h, w) < 400:
        return
    gaps = runs(mask.sum(1) <= 3)
    for x, y, a, b, pixels in cv2.connectedComponentsWithStats(mask.astype("uint8"))[2][
        1:
    ].tolist():
        if not (
            0.24 * w < a < 0.85 * w
            and 0.035 * h < b < 0.055 * h
            and pixels > 2 * (a + b)
        ):
            continue
        core = mask[y + b // 6 : y + b - b // 6, x + a // 6 : x + a - a // 6]
        if core.mean() < 0.015 or (core.sum(1) > a * 0.1).sum() < 2:
            continue
        top = max([0] + [v for t, v in gaps if v <= y and v - t >= 0.011 * h])
        bottom = min([h] + [t for t, v in gaps if t >= y + b and v - t >= 0.011 * h])
        if (
            bottom - top < 0.16 * h
            and not mask[top:bottom, : max(0, x - w // 8)].any()
            and not mask[top:bottom, x + a + w // 8 :].any()
        ):
            yield Region("figure", (0, top, w, bottom), "flow_diagram")


def diagram_boxes(mask, checks, captions, grouped, tiles, lines):
    """Bound connected charts by whitespace in the body column, excluding captions."""
    h, w = mask.shape
    result = list(grouped)
    # Large scans already discarded by group_figures are page backgrounds.
    tiles = [
        rect
        for rect in tiles
        if rect in grouped or (rect[2] - rect[0]) * (rect[3] - rect[1]) <= 0.45 * w * h
    ]
    for x, y, u, v in checks:
        # Ignore marginal notes only across a continuous clean gutter.
        gaps = runs(~mask[max(0, y - h // 10) : min(h, v + h // 10)].any(0))
        left = max(
            [0]
            + [
                (a + b) // 2
                for a, b in gaps
                if b - a > w * 0.012 and b <= x and (a + b) // 2 < w * 0.32
            ]
        )
        right = min(
            [w] + [a for a, b in gaps if b - a > w * 0.012 and a >= u and a > w * 0.87]
        )
        stripe = mask[:, left:right]
        spaces = [(a, b) for a, b in runs(stripe.sum(1) < 3) if b - a >= h * 0.012]
        above = [(a, b) for a, b in spaces if y - h * 0.065 <= b <= y + h * 0.005]
        if not above:
            continue
        a, b = above[-1]
        top = min(y, (a + b) // 2)
        ends = [(c, d) for c, d in spaces if v - h * 0.004 <= c and d <= v + h * 0.12]
        known = [
            (c, d) for c, d in ends if any(abs(d - t) < h * 0.009 for t, _ in captions)
        ]
        if known:
            c, d = known[0]
        else:
            # Scanned captions sometimes have no text layer. Require a PDF
            # tile or preceding caption, plus a centered line below the plot.
            if not (
                any(overlap((x, y, u, v), tile) > 0.45 for tile in tiles)
                or any(0 < y - end < h * 0.06 for _, end in captions)
            ):
                continue
            choices = []
            for c, d in ends:
                stop = next((i for i, j in spaces if i > d), h)
                cols = np.flatnonzero(stripe[d:stop].any(0))
                if (
                    h * 0.009 < stop - d < h * 0.024
                    and len(cols)
                    and 0.11 * w < cols[-1] - cols[0] < 0.55 * w
                    and abs(int(cols[0] + cols[-1]) + 2 * left - x - u) < 0.15 * w
                ):
                    choices.append((c, d))
            if not choices:
                continue
            c, d = choices[-1]
        bottom = max(v, (c + d) // 2)
        if bottom - top > 0.46 * h or any(
            l < right
            and r > left
            and r - l > 0.53 * w
            and min(end, bottom) - max(t, top) > 0.6 * (end - t)
            for l, t, r, end in lines
        ):
            continue
        cols = np.flatnonzero(stripe[top:bottom].any(0))
        if not len(cols):
            continue
        box = (
            max(left, left + int(cols[0]) - 6),
            top,
            min(right, left + int(cols[-1]) + 7),
            bottom,
        )

        # overlap() divides by the smaller rectangle. For tile safety the
        # denominator must always be the tile, even if it encloses the crop.
        def tile_fraction(tile):
            lft, t, r, end = tile
            return (
                max(0, min(box[2], r) - max(box[0], lft))
                * max(0, min(box[3], end) - max(box[1], t))
                / ((r - lft) * (end - t))
            )

        if any(0 < tile_fraction(tile) < 0.98 for tile in tiles):
            continue
        old = [r for r in result if overlap(r, box) > 0.45]
        if any(
            any(overlap(r, tile) > 0.95 for r in old) and tile_fraction(tile) < 0.98
            for tile in tiles
        ):
            continue
        result = [r for r in result if r not in old] + [box]
    return sorted(set(result), key=lambda r: r[1])


def sparse_diagrams(page, mask):
    """Look for disconnected networks between a whitespace band and a caption."""
    h, w = mask.shape
    if not page.text_boxes or min(w, h) < 400:
        return
    gaps = [(a, b) for a, b in runs(mask.sum(1) < 3) if b - a >= 0.015 * h]
    for (a, b), (c, d), (e, f) in zip(gaps, gaps[1:], gaps[2:]):
        if not (0.03 * h < c - b < 0.34 * h and 0.008 * h < e - d < 0.045 * h):
            continue
        known = any(abs(t - d) < 0.008 * h for t, _ in page.captions)
        if not known and (e - d > 0.021 * h or f - e < 0.025 * h):
            continue
        # Reject text and pseudocode, even when a cross-reference starts a line.
        if any(
            x2 - x > 0.46 * w and b <= (y + y2) / 2 < c
            for x, y, x2, y2 in page.text_boxes
        ):
            continue
        area = mask[b:c]
        cols = np.flatnonzero(area.any(0))
        label = np.flatnonzero(mask[d:e].any(0))
        if not len(cols) or not len(label):
            continue
        # A speck far outside an otherwise centered network is not a node.
        spans = runs(area.any(0))
        while (
            len(spans) > 1
            and spans[1][0] - spans[0][1] > 0.12 * w
            and spans[0][1] - spans[0][0] < 0.02 * w
        ):
            spans.pop(0)
        left, right = spans[0][0], spans[-1][1]
        if (
            right - left > 0.72 * w
            or right - left < 0.09 * w
            or abs(left + right - int(label[0] + label[-1])) > 0.18 * w
        ):
            continue
        stats = cv2.connectedComponentsWithStats(area.astype("uint8"))[2][1:].tolist()
        shapes = [(u, v) for x, y, u, v, n in stats if u > 0.10 * w and v > 0.03 * h]
        branches = sum(u > 0.04 * w and v > 0.024 * h for x, y, u, v, n in stats)
        if known:
            if not (
                shapes
                or branches >= 2
                or (
                    any(u > 0.08 * w and v > 0.014 * h for x, y, u, v, n in stats)
                    and sum(v > 0.035 * h for x, y, u, v, n in stats) >= 2
                )
            ):
                continue
        elif not (
            page.captions
            and c - b > 0.055 * h
            and (branches >= 3 or any(u > 0.16 * w and v > 0.08 * h for u, v in shapes))
        ):
            continue
        yield Region(
            "figure",
            (max(0, left - 7), (a + b) // 2, min(w, right + 7), (c + d) // 2),
            "sparse_caption",
        )


def graphics(page, mask):
    found = []
    for reg in [
        *(Region("figure", box, "pdf") for box in page.figures),
        *grid_regions(mask),
        *compact_diagrams(mask),
        *([] if vertical(mask) else pictures(page.image, mask)),
    ]:
        if not any(overlap(reg.box, old.box) > 0.5 for old in found):
            found.append(reg)
    if not found and page.captions:
        found.extend(sparse_diagrams(page, mask))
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


def visual_checks(page, mask, *, candidates=None):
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
        if candidates is not None:
            candidates.append((x, y, x + a, y + b))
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
    # Sparse isolated scanner specks are not words. Retain the full page
    # as evidence and never use this shortcut on a text/figure-bearing page.
    if (
        evidence is not None
        and min(image.size) >= 800
        and not page.figures
        and not page.text_boxes
        and mask.sum() <= 20
    ):
        gray = np.asarray(image.convert("L"))
        dark = gray < 253
        if 0 < dark.sum() < gray.size * 0.007 and (gray < 245).sum() > 100:
            stats = cv2.connectedComponentsWithStats(dark.astype("uint8"))[2][1:]
            if (
                len(stats) > 50
                and stats[:, 4].max() <= 40
                and max(stats[:, 2].max(), stats[:, 3].max()) <= 12
            ):
                evidence.update(scanNoise=True, visualChecks=[], background=[])
                return
    components = []
    checks = list(visual_checks(page, strong, candidates=components))
    if components and page.text_boxes and (page.captions or page.tiles):
        figures = diagram_boxes(
            strong, components, page.captions, page.figures, page.tiles, page.text_boxes
        )
        if figures != page.figures:
            page = replace(page, figures=figures)
            checks = [dict(box=list(box), basis="pdf") for box in figures] + [
                check for check in checks if check["basis"] == "connected_ink"
            ]
    if evidence is not None:
        evidence["visualChecks"] = checks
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
    # Separate a substantive marginal column before passing the body to OCR.
    # Require an actual gutter and several lines alongside a wider text block.
    w, h = image.size
    notes = []
    upright_columns = not vertical(strong)
    if upright_columns:
        for flip in (False, True):
            rects = [
                (w - u, t, w - x, b) if flip else (x, t, u, b)
                for x, t, u, b in page.text_boxes
            ]
            wide = [(x, t, b) for x, t, u, b in rects if u - x > 0.4 * w]
            if not wide:
                continue
            edge = int(np.median([x for x, t, b in wide]))
            if not 0.18 * w < edge < 0.4 * w:
                continue
            narrow = [
                (x, t, u, b)
                for x, t, u, b in rects
                if u <= edge - 0.009 * w
                and u - x > 0.06 * w
                and (
                    any(t < end and b > start for _, start, end in wide)
                    or (
                        boxes
                        and x < 0.18 * w
                        and 0.09 * w < u - x < 0.2 * w
                        and u > edge - 0.065 * w
                        and b - t > 0.025 * h
                        and (
                            any(
                                lft >= edge and start < b and end > t
                                for lft, start, _, end in rects
                            )
                            or any(r.box[1] <= t and b <= r.box[3] for r in boxes)
                        )
                    )
                )
            ]
            if not narrow:
                continue
            left = min(r[0] for r in narrow)
            right = max(r[2] for r in narrow)
            top = max(0, min(r[1] for r in narrow) - 3)
            bottom = min(h, max(r[3] for r in narrow) + 3)
            # A final short line (e.g. a threshold or citation) may end well
            # before the gutter and not overlap any line of the main column.
            for x, t, u, b in sorted(rects, key=lambda rect: rect[1]):
                if (
                    bottom - 3 <= t <= bottom + 0.012 * h
                    and left - 3 <= x <= left + 0.025 * w
                    and u <= right + 3
                    and b - t <= 0.025 * h
                ):
                    bottom = min(h, max(bottom, b + 3))
            stripe = strong[:, ::-1] if flip else strong
            # A gutter starting just below a shared heading can be a table
            # column. Require separation one line above the first note too.
            gutter_top = max(0, top - round(0.012 * h))
            if (
                bottom - top < (0.04 if boxes else 0.05) * h
                or not any(
                    v - t >= 0.007 * w
                    for t, v in runs(~stripe[gutter_top:bottom, right:edge].any(0))
                )
                or len(runs(stripe[top:bottom, left:right].sum(1) > 3)) < 3
            ):
                continue
            # Include short continuations that may lack a PDF text box.
            a, d = max(0, left - w // 32), right + 3
            box = (w - d, top, w - a, bottom) if flip else (a, top, d, bottom)
            if not any(
                overlap(box, r.box) > 0.1
                and strong[
                    max(top, r.box[1]) : min(bottom, r.box[3]),
                    max(box[0], r.box[0]) : min(box[2], r.box[2]),
                ].any()
                for r in boxes
            ) and not any(
                overlap(box, r) > 0.05 for r in page.text_boxes if r[2] - r[0] > 0.3 * w
            ):
                notes.append(Region("sidebar", box, "margin_column"))
    # A white stripe created by erasing a figure is not a real gutter.
    original = mask.copy()
    text = image.copy()
    for r in boxes + notes:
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

    def gutter(top, bottom):
        for left, right in runs(~original[top:bottom].any(0)):
            mid = (left + right) // 2
            if right - left < 0.015 * w or not 0.36 * w < mid < 0.64 * w:
                continue
            if any(
                x < mid < u and t < bottom and v > top
                for x, t, u, v in (r.box for r in boxes + notes)
            ):
                continue
            body = mask[top:bottom]
            if all(len(runs(m.any(1))) >= 3 for m in (body[:, :left], body[:, right:])):
                return mid

    horizontal = not is_vertical and upright_columns
    mid = gutter(0, h) if horizontal else None
    local_columns = horizontal and not mid
    columns = [(0, mid), (mid, w)] if mid else [(0, w)]
    if mid and evidence is not None:
        evidence["columnSplit"] = mid

    def block(x0, x1, y, stop):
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

    def body_limits(top, bottom, split):
        # A right-side header or left-side folio belongs outside both columns.
        lines = [
            (top + a, top + b)
            for a, b in runs(strong[top:bottom].any(1))
            if b - a >= 5
        ]
        if len(lines) < 3:
            return top, bottom
        first, last = lines[0][1], lines[-1][0]
        if (
            first < h * 0.14
            and lines[1][0] - first > h * 0.012
            and not strong[top:first, :split].any()
        ):
            top = (first + lines[1][0]) // 2
        if (
            last > h * 0.86
            and last - lines[-2][1] > h * 0.012
            and not strong[last : lines[-1][1], split:].any()
        ):
            bottom = (last + lines[-2][1]) // 2
        return top, bottom

    def paragraph(x0, x1, y, stop):
        # A spanning figure, heading or caption can interrupt the gutter.
        # Keep a shared edge line intact and read the body one column at a time.
        if local_columns:
            lines = runs(mask[y:stop].any(1))
            if len(lines) >= 3:
                for start, end in (
                    (y, stop),
                    (y + lines[1][0], stop),
                    (y, y + lines[-2][1]),
                ):
                    split = gutter(start, end)
                    if split:
                        start, end = body_limits(start, end, split)
                        yield from block(x0, x1, y, start)
                        yield from block(x0, split, start, end)
                        yield from block(split, x1, start, end)
                        yield from block(x0, x1, end, stop)
                        return
        for reg, crop in block(x0, x1, y, stop):
            if pending:
                reg.basis = "wrap_continuation"
            yield reg, crop

    top, bottom = body_limits(0, h, mid) if mid else (0, h)
    yield from block(0, w, 0, top)
    for x0, x1 in columns:
        y = top
        pending = []
        local = [r for r in boxes if x0 <= r.box[0] < x1]
        for r in local:
            left, t, u, v = r.box
            inset = (mask[t:v, x0:x1].sum(1) > 4).sum() > 4
            if inset:
                local_columns = False  # Text wrapping a figure is not a second column.
            stop = v if inset else t
            # Finish the crossing line first. If the photo hides the next
            # gap, back up. Prefer boundaries outside known captions.
            if inset and v < h and mask[v - 1 : v + 1, x0:x1].any(1).all():
                radius = max(12, h // 32)
                start = max(y, t, v - radius)
                cap = min(
                    [h, v + radius]
                    + [other.box[1] for other in local if other.box[1] >= v]
                )
                gaps = runs(~mask[start:cap, x0:x1].any(1))
                cuts = (start + a for a, b in gaps if b - a >= 2)
                stop = min(
                    cuts,
                    key=lambda cut: (
                        any(top < cut < bottom for top, bottom in page.captions),
                        cut < v,
                        abs(cut - v),
                    ),
                    default=v,
                )
            if stop > y:
                yield from paragraph(x0, x1, y, stop)
            y = max(y, stop if inset else v)
            # Keep OCR crops intact, but postpone inset images until the
            # next standalone block or the end of this column.
            if inset and r.kind == "figure":
                pending.append(r)
                continue
            for figure in pending:
                yield figure, image.crop(figure.box)
            pending.clear()
            yield r, image.crop(r.box)
        if y < bottom:
            yield from paragraph(x0, x1, y, bottom)
        for figure in pending:
            yield figure, image.crop(figure.box)
    yield from block(0, w, bottom, h)
    for note in notes:
        yield note, image.crop(note.box)
