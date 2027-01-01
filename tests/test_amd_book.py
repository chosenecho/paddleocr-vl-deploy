import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from jsonschema import Draft202012Validator

from amd_m2 import samples
from amd_server.document import pages, regions, recognize
from PIL import Image, ImageDraw
from amd_server.book import build, publish, verify


class Stub:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    def read(self, image, limit):
        self.calls += 1
        return {
            "text": f"region {self.calls}",
            "flags": ["truncated"] if self.fail else [],
        }


class DocumentTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "data"
        samples(self.root)
        self.out = self.root / "sample.zip"

    def test_scan_and_native_figures(self):
        for name in ("native.pdf", "image.png", "book.pdf"):
            p = next(pages(self.root / name))
            parts = list(regions(p))
            self.assertEqual([k for k, _ in parts], ["text", "figure", "text"])
            w, h = parts[1][1].size
            self.assertGreater(w, 380)
            self.assertLess(h, 205)

    def test_book(self):
        build(Stub(), self.root / "book.pdf", self.out)
        verify(self.out, 25)
        with ZipFile(self.out) as z:
            lines = json.loads(z.read("pages.json"))
            info = json.loads(z.read("manifest.json"))
            schemas = Path(__file__).resolve().parents[1] / "schemas"
            for name, data in (("manifest", info), ("pages", lines)):
                schema = json.loads((schemas / f"{name}.v1.schema.json").read_bytes())
                Draft202012Validator.check_schema(schema)
                Draft202012Validator(schema).validate(data)
            self.assertEqual(
                (info["format"], info["version"], info["pageCount"]),
                ("book", "1.0", 25),
            )
            self.assertEqual(info["source"]["filename"], "book.pdf")
            self.assertEqual(
                info["source"]["sha256"],
                hashlib.sha256((self.root / "book.pdf").read_bytes()).hexdigest(),
            )
            self.assertEqual(
                info["quality"]["reviewPages"],
                sum(r["reviewLevel"] in ("check", "required") for r in lines),
            )
            self.assertEqual(
                [row["page"] for row in lines if "blank" in row["issues"]], [5, 13, 20]
            )
            self.assertEqual(lines[0]["images"], ["images/000001-1.png"])
            doc = z.read("document.md").decode()
            self.assertLess(doc.index("region 1"), doc.index("images/"))
            self.assertLess(doc.index("images/"), doc.index("region 2"))

    def test_legacy_and_invalid_manifest(self):
        publish([(1, ("text", {}, []))], 1, self.out)
        with ZipFile(self.out) as z:
            files = {name: z.read(name) for name in z.namelist()}
        info = json.loads(files.pop("manifest.json"))
        for change in (
            None,
            {"pageCount": 2},
            {"version": "2.0"},
            {"quality": {"reviewPages": 1}},
        ):
            with ZipFile(self.out, "w") as z:
                for name, data in files.items():
                    z.writestr(name, data)
                if change:
                    z.writestr("manifest.json", json.dumps(info | change))
            if change:
                with self.assertRaises(ValueError):
                    verify(self.out, 1)
            else:
                verify(self.out, 1)

    def test_no_incomplete_results(self):
        self.out.write_bytes(b"prior")
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            build(Stub(True), self.root / "native.pdf", self.out)
        for pos, count in [(2, 1), (1, 2)]:
            with self.assertRaises(ValueError):
                publish([(pos, ("text", {}, []))], count, self.out)
        self.assertEqual(self.out.read_bytes(), b"prior")

    def test_missing_image_and_fake_page(self):
        for body in ("![absent](images/no.png)", "<!-- page 2 -->"):
            with self.assertRaises(ValueError):
                publish([(1, (body, {}, []))], 1, self.out)
            self.assertFalse(self.out.exists())

    def test_truncated_region_split(self):
        class CropReader:
            def read(self, image, limit):
                if image.height > 150:
                    return {"text": "cut", "flags": ["truncated"]}
                name = "upper" if image.width < 150 else "lower"
                return {"text": name, "flags": []}

        im = Image.new("RGB", (300, 300), "white")
        draw = ImageDraw.Draw(im)
        draw.rectangle((10, 10, 80, 50), fill="black")
        draw.rectangle((10, 200, 220, 240), fill="black")
        text, issues = recognize(CropReader(), im)
        self.assertEqual(text, "upper\n\nlower")
        self.assertIn("split_review", issues)
