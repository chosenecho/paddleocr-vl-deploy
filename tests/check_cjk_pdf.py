"""Live GPU regression probe. Run with PyMuPDF and a local gateway URL."""
import argparse
import base64
import json
from urllib.request import Request, urlopen

import pymupdf


def main(url):
    lines = ["在恒温条件下，研究人员测量了不同长度导线的电阻。",
             "每组数据独立记录三次，并报告平均值和标准偏差。"]
    with pymupdf.open() as doc:
        for font in ("china-s", None, "china-s"):
            page = doc.new_page()
            if font:
                for number, text in enumerate(lines):
                    page.insert_text((50, 80 + number * 32), text, fontname=font, fontsize=16)
        encoded = base64.b64encode(doc.tobytes()).decode("ascii")
    payload = {"file": encoded, "fileType": 0, "compactPrunedResult": True}
    request = Request(url.rstrip("/") + "/layout-parsing", json.dumps(payload).encode(),
                      {"Content-Type": "application/json"})
    with urlopen(request, timeout=180) as response:
        result = json.load(response)["result"]
    pages = result["layoutParsingResults"]
    if [p["pageIndex"] for p in pages] != [0, 1, 2]:
        raise RuntimeError("Incorrect page count or order")
    expected = "".join(lines)
    actual = ["".join(p["markdown"]["text"].split()) for p in pages]
    if actual != [expected, "", expected]:
        raise RuntimeError(f"Check PDFium CJK fonts and OCR output. Text lengths: {list(map(len, actual))}")
    print(result["modelIdentity"], "CJK / blank / CJK passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    main(parser.parse_args().url)
