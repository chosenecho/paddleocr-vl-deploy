"""Send a generated two-page PDF to the deployed private Modal function."""

import hashlib
import json
from pathlib import Path
from time import monotonic
from zipfile import ZipFile

import modal
import pymupdf


def main():
    out = Path("output")
    out.mkdir(exist_ok=True)
    lines = ["第一章 春天的田野 314159", "第二章 秋天的收获 271828"]
    with pymupdf.open() as doc:
        for n, line in enumerate(lines, 1):
            page = doc.new_page()
            page.insert_text((60, 130), line, fontsize=24, fontname="china-s")
            page.insert_text((60, 200), f"Modal OCR test page {n}", fontsize=26)
        data = doc.tobytes()
    (out / "modal.pdf").write_bytes(data)
    fn = modal.Function.from_name("paddleocr-vl-book-test", "recognize")
    start = monotonic()
    archive, status, device, load, run = fn.remote(data, "application/pdf")
    print(status, device, "load", load, "run", run, "total", monotonic() - start)
    if hashlib.sha256(archive).hexdigest() != status["checksum"]:
        raise ValueError("Transfer checksum mismatch")
    path = out / "modal.zip"
    path.write_bytes(archive)
    with ZipFile(path) as z:
        text = z.read("document.md").decode()
        print(text, z.read("quality.md").decode())
        pages = json.loads(z.read("pages.json"))
        if z.testzip() or [p["page"] for p in pages] != [1, 2]:
            raise ValueError("Invalid archive or page order")
        compact = "".join(text.split())
        for n, line in enumerate(lines, 1):
            for part in (line, f"Modal OCR test page {n}"):
                compact = compact.split("".join(part.split()), 1)[1]
    print("PASS")


if __name__ == "__main__":
    main()
