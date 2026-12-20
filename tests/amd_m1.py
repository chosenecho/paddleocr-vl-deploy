"""Execute in an empty job directory, python -m tests.amd_m1 MODEL OUTPUT."""

import json
import sys
from pathlib import Path

import pymupdf
from PIL import Image, ImageDraw
from amd_server.engine import Engine, single_image, flags


def main(model, folder):
    folder.mkdir()
    pdf = folder / "sample.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=480, height=210)
        page.insert_text((20, 45), "文档识别测试", fontname="china-s", fontsize=24)
        page.insert_text((20, 100), "Document 7824", fontsize=24)
        page.insert_text((20, 150), "x + 7 = 19", fontsize=24)
        doc.save(pdf)
    dense = Image.new("RGB", (1000, 1500), "white")
    pen = ImageDraw.Draw(dense)
    for n in range(36):
        pen.text(
            (30, 30 + n * 39),
            f"Record {n + 1}   Field measurement {271 + n * 13}   units",
            font_size=29,
            fill="black",
        )
    pen.text((40, 1440), "END 5739", font_size=32, fill="black")
    dense.save(folder / "dense.png")
    blank = Image.new("RGB", (600, 700), "white")
    engine = Engine(model)
    try:
        print(json.dumps(engine.info), flush=True)
        assert "7800 XT" in engine.info["gpu"]
        for label, image, cap in [
            ("sample", single_image(pdf), 128),
            ("dense", single_image(folder / "dense.png"), 48),
            ("blank", blank, 48),
        ]:
            result = engine.read(image, cap)
            text = result.pop("text")
            (folder / (label + ".md")).write_text(text, encoding="utf8")
            print(label, json.dumps(result), flush=True)
            if label == "sample":
                assert all(
                    k in text for k in ("识别", "Document", "7824", "7", "19")
                ), text
            if label == "dense":
                assert "END 5739" in text or "truncated" in result["flags"]
        assert "repetition" in flags("repeat " * 8, False)
        assert "empty" in flags("", False)
    finally:
        engine.close()
    assert not engine.ready


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
