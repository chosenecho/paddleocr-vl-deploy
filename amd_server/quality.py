"""Page evidence and reading-order checks shared by the journal and publisher."""

from collections import Counter
from dataclasses import dataclass
import re

from .document import recognize
from .layout import foreground


class PageError(ValueError):
    def __init__(self, number, reason):
        self.page = number
        self.reason = reason
        super().__init__(f"Incomplete page {number}: {reason}")


@dataclass
class PageResult:
    text: str
    assets: dict
    issues: list
    evidence: dict

    def __getitem__(self, index):
        return (self.text, self.assets, self.issues)[index]


def normalize(text):
    # Limit cleanup to the observed inline emphasis and superscript forms.
    text = re.sub(r"\\\(\\underset\{\\cdot\}\{([一-鿿])\}\\\)", r"\1", text)
    text = re.sub(r"\\\(\^\{([①-⑳])\}\\\)", r"\1", text)
    text = re.sub(
        r"(\\\([^()\n]*=[^\n]*?[+−-])\\\)[ \t]*\n[ \t]*\\\((?=[a-zA-Z0-9\\])",
        r"\1",
        text,
    )
    return re.sub(
        r"(?m)^(第[一二三四五六七八九十百零〇\d]+章[ 　]+[^。！？\n]{1,40})$",
        r"\n## \1\n",
        text,
    ).strip()


def read_grid(engine, page, grid, uncertain):
    xs, ys = grid
    if (len(xs) - 1) * (len(ys) - 1) > 100:
        return None
    mask = foreground(page.image, faint=False)
    # A missing divider can indicate merged cells even in an otherwise regular grid.
    for t, d in zip(ys, ys[1:]):
        if any(mask[t:d, max(0, x - 3) : x + 4].any(1).mean() < 0.8 for x in xs):
            return None
    for left, u in zip(xs, xs[1:]):
        if any(mask[max(0, y - 3) : y + 4, left:u].any(0).mean() < 0.8 for y in ys):
            return None
    rows = []
    for i, (t, d) in enumerate(zip(ys, ys[1:]), 1):
        row = []
        for j, (left, u) in enumerate(zip(xs, xs[1:]), 1):
            if min(u - left, d - t) < 15:
                return None
            area = mask[t + 5 : d - 5, left + 5 : u - 5]
            if area.sum() <= 25:
                if (
                    area.any()
                    or foreground(
                        page.image.crop((left + 5, t + 5, u - 5, d - 5))
                    ).any()
                ):
                    uncertain.append([i, j])
                row.append("")
                continue
            try:
                text, flags = recognize(
                    engine, page.image.crop((left + 4, t + 4, u - 4, d - 4)), 128
                )
            except ValueError:
                return None
            if not text or "\n" in text or set(flags) - {"low_text"}:
                return None
            text = re.sub(r"\\\(\\underline\{\\text\{([^{}]+)\}\}\\\)", r"\1", text)
            row.append(text.replace("|", r"\|"))
        rows.append(row)
    rows.insert(1, ["---"] * (len(xs) - 1))
    return "\n".join("| " + " | ".join(row) + " |" for row in rows)


def mark(record, code, region=None):
    if code not in record["issues"]:
        record["issues"].append(code)
    if region is not None:
        if code not in region.setdefault("issues", []):
            region["issues"].append(code)


MESSAGES = {
    "figure_reference": "图号未与附近插图对应，请核对原页和跨页引用",
    "table_image": "表格结构无法可靠恢复，已保留原表裁图",
    "table_cell": "格内仅见微弱笔画，暂留空，请对照原表（行号含表头）",
    "vertical_review": "竖排页请核对圈点、异体字及旁注，见原图",
    "repetition": "有重复片段，请核对原页",
    "split_review": "分区重识别，请核对接缝",
    "low_text": "文字较少，请核对该区域",
    "blank": "空白页，保留页位",
    "uncertain_background": "无法确认是背景还是浅色内容，保留原图供复核",
    "layout_review": "图形与文字边界不确定，请核对原图",
    "margin_review": "页角有成组短行，可能是手写旁注或馆藏标记，请核对与标题的分界",
}
FIGURE = r"(?:图|圖|\bFig(?:ure)?\.?)[ \t]*[（(]?([0-9]+(?:[.\-－][0-9]+)*)"
CITE = re.compile(FIGURE, re.I)
CAPTION = re.compile(
    r"(?im)^[ \t]*(?:#+[ \t]*)?" + FIGURE + r"(?![\d.]*\d|所示|显示|中)"
)
CHAPTER = re.compile(
    r"(?im)^\s*(?:#+\s*)?(?:第[一二三四五六七八九十百零〇\d]+章|chapter\s+\d+)"
)


def separate_side(record, body):
    if not record.get("sideColumn"):
        return body
    lines = body.splitlines()
    if (
        len(lines) >= 4
        and re.fullmatch("[一二三四五六七八九十百零〇0-9]{1,6}", lines[-1])
        and re.fullmatch("[一-鿿]{2,12}", lines[-2])
        and len(lines[-3]) > len(lines[-2]) * 2
    ):
        record["sideText"], record["printedPage"] = lines[-2:]
        return "\n".join(lines[:-2])
    return body


def numbered_edge(line):
    printed = re.fullmatch(r"[>—–-]*\s*(\d{1,5})\s*[—–-]*", line)
    if printed:
        return printed[1], ""
    # On facing pages the page number may precede or follow a running title.
    first = re.fullmatch(r"(\d{1,5})\s+(.{2,65})", line)
    last = re.fullmatch(r"(.{2,65}?)\s+(\d{1,5})", line)
    if first:
        return first[1], first[2]
    if last:
        return last[2], last[1]
    return None, line


def reconcile(records, bodies):
    # Only marginal lines recurring on distinct pages can become running matter.
    edges = Counter()
    numbers = {}
    for i, record in enumerate(records):
        body = bodies[i] = separate_side(record, bodies[i])
        lines = body.splitlines()
        if len(lines) >= 3:
            for pos in (0, -1):
                line = lines[pos].strip()
                if not record.get("edges", [False, False])[pos]:
                    continue
                edges[pos, line] += 1
                printed, title = numbered_edge(line)
                if printed:
                    numbers[i, pos] = printed
                    edges[pos, title] += 1
    chapters = []
    chapter = 0
    captions = []
    for i, (record, body) in enumerate(zip(records, bodies, strict=True)):
        lines = body.splitlines()
        for pos in (0, -1):
            if len(lines) < 3:
                break
            line = lines[pos].strip()
            printed, title = numbered_edge(line)
            repeated = (
                record.get("edges", [False, False])[pos]
                and edges[pos, line] >= 3
                and 2 <= len(line) <= 65
                and not re.search(r"[。！？.!?①-⑳]|^\d|^#|^\||^第.+章", line)
            )
            if (
                (i, pos) in numbers
                and (
                    not title
                    or (
                        edges[pos, title] >= 3
                        and not re.search(r"[。！？.!?①-⑳]|^[#|]", title)
                    )
                )
                and any(
                    (j, pos) in numbers and int(numbers[j, pos]) - int(printed) == j - i
                    for j in (i - 2, i - 1, i + 1, i + 2)
                )
            ):
                record["printedPage"] = printed
                if title:
                    record.setdefault("margins", []).append(line)
            elif (
                pos == -1
                and re.match(r"^Downloaded from https?://\S+ by .+ on .+", line, re.I)
            ) or repeated:
                record.setdefault("margins", []).append(line)
            else:
                continue
            lines[pos] = ""
        bodies[i] = "\n".join(lines).strip()
        if CHAPTER.search(bodies[i]):
            chapter += 1
        chapters.append(chapter)
        labels = set(CAPTION.findall(bodies[i]))
        for line in bodies[i].splitlines():
            if CAPTION.match(line) and not CITE.sub("", line).strip(" \t)）"):
                labels.update(CITE.findall(line))
        captions.append(labels)
    for i, (record, body) in enumerate(zip(records, bodies, strict=True)):
        nearby = [
            j
            for j in range(max(0, i - 1), min(i + 2, len(records)))
            if chapters[i] == chapters[j]
        ]

        def has_figure(j):
            return any(r["kind"] == "figure" for r in records[j].get("regions", []))

        prose = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", body)
        for label in dict.fromkeys(CITE.findall(prose)):
            if not any(
                label in captions[j]
                and (
                    has_figure(j)
                    or any(
                        abs(k - j) == 1 and has_figure(k) and not captions[k]
                        for k in nearby
                    )
                )
                for j in nearby
            ):
                mark(record, "figure_reference")
                for r in record.get("regions", []):
                    if label in r.get("references", []):
                        mark(record, "figure_reference", r)
                record.setdefault("unmatchedFigures", []).append(label)


def report(records):
    lines = ["# 质量报告"]
    for record in records:
        n = record["page"]
        for issue in record["issues"]:
            boxes = [
                str(r["box"])
                for r in record.get("regions", [])
                if issue in r.get("issues", [])
            ]
            suffix = " · 区域 " + ", ".join(boxes) if boxes else " · 整页"
            if issue == "table_cell":
                suffix += " · " + "、".join(
                    f"第 {i} 行第 {j} 列"
                    for r in record["regions"]
                    for i, j in r.get("uncertainCells", [])
                )
            if issue == "figure_reference":
                suffix += " · 图号 " + "、".join(record["unmatchedFigures"])
            lines.append(
                f"- 第 {n} 页 · {issue} · {MESSAGES.get(issue, '请核对原页')}" + suffix
            )
        for name in record.get("reviewImages", []):
            lines.append(f"- [第 {n} 页复核图]({name})")
        if record.get("sideText"):
            lines.append(
                f"- 第 {n} 页 · 侧栏 {record['sideText']} · 印刷页码 {record['printedPage']}"
            )
    return "\n".join(lines)
