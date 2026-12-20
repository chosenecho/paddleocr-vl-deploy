"""Offline acceptance of the three ZIP files created by amd_m2.py."""

import json
import re
from pathlib import Path
from zipfile import ZipFile
import sys
from amd_server.book import verify


def check(root):
    for name in ("native.pdf", "image.png", "book.pdf"):
        target = root / (name + ".zip")
        length = 25 if name == "book.pdf" else 1
        verify(target, length)
        with ZipFile(target) as z:
            md = z.read("document.md").decode()
            records = json.loads(z.read("pages.json"))
            sections = re.split(r"<!-- page \d+ -->", md)[1:]
            assert len(sections) == length
            assert len(records[0]["images"]) == 1
            top = sections[0]
            assert "实验记录" in re.sub(r"\s+", "", top)
            assert top.index("7824") < top.index("images/") < top.index("42")
            assert "Figure" in top
            if length == 1:
                continue
            seq = re.findall(r"(Left|Right)\s*(10[123])", sections[1])
            assert seq == [
                (s, str(i)) for s in ("Left", "Right") for i in range(101, 104)
            ], seq
            assert "x+7=19" in re.sub(r"\s+", "", sections[2])
            table = re.sub(r"<[^>]*>", " ", sections[2])
            assert re.search(r"ID.*Value.*A.*17.*B.*28", table, re.S), table
            for i in range(4, 26):
                if i in (5, 13, 20):
                    assert (
                        records[i - 1]["issues"] == ["blank"]
                        and not sections[i - 1].strip()
                    )
                else:
                    assert f"{8 if i == 9 else i:03d}" in sections[i - 1], i
    print("M2_OK")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
