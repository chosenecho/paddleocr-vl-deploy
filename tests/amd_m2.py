"""Self-contained document fixtures for real-device runs."""

import io
import sys
from pathlib import Path
from zipfile import ZipFile
import pymupdf
from PIL import Image, ImageDraw
from amd_server.book import build
from amd_server.engine import Engine


def samples(root):
    root.mkdir()
    chart = Image.new("RGB", (360, 170), "#ddf3ff")
    draw = ImageDraw.Draw(chart)
    draw.rectangle((35, 45, 120, 155), fill="navy")
    draw.rectangle((180, 15, 270, 155), fill="green")
    buf = io.BytesIO()
    chart.save(buf, "PNG")
    with pymupdf.open() as doc:
        p = doc.new_page(width=350, height=200)
        p.insert_text((22, 30), "实验记录 7824", fontname="china-s", fontsize=15)
        p.insert_image((80, 45, 270, 135), stream=buf.getvalue())
        p.insert_text((80, 170), "Figure 1. Output 42", fontsize=14)
        doc.save(root / "native.pdf")
        png = p.get_pixmap(dpi=150).tobytes("png")
        (root / "image.png").write_bytes(png)
    with pymupdf.open() as doc:
        p = doc.new_page(width=350, height=200)
        p.insert_image(p.rect, stream=png)
        p = doc.new_page(width=350, height=200)
        for j, word in enumerate(["Left 101", "Left 102", "Left 103"]):
            p.insert_text((25, 35 + 45 * j), word, fontsize=16)
            p.insert_text(
                (220, 35 + 45 * j), word.replace("Left", "Right"), fontsize=16
            )
        p = doc.new_page(width=350, height=200)
        p.insert_text((20, 25), "x + 7 = 19", fontsize=16)
        for j in range(4):
            p.draw_line((25, 45 + 40 * j), (325, 45 + 40 * j))
        for j in range(3):
            p.draw_line((25 + 150 * j, 45), (25 + 150 * j, 165))
        for i, line in enumerate([("ID", "Value"), ("A", "17"), ("B", "28")]):
            for j, word in enumerate(line):
                p.insert_text((60 + 150 * j, 70 + 40 * i), word, fontsize=14)
        for i in range(4, 26):
            p = doc.new_page(width=260, height=110)
            if i not in (5, 13, 20):
                p.insert_text((30, 65), f"Sheet {i if i != 9 else 8:03d}", fontsize=18)
        doc.save(root / "book.pdf")


if __name__ == "__main__":
    root = Path("m2")
    samples(root)
    engine = Engine(sys.argv[1])
    try:
        for filename in ("native.pdf", "image.png", "book.pdf"):
            out = root / (filename + ".zip")
            build(engine, root / filename, out)
            with ZipFile(out) as z:
                print(filename, len(z.namelist()), flush=True)
    finally:
        engine.close()
