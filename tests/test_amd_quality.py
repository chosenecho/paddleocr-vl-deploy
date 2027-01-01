import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image, ImageDraw

from amd_server import book, journal, pipeline, quality, service, worker
from amd_server.document import Page
from amd_server.layout import layout
from amd_pipeline import Fake, submit


class Reader:
    def __init__(self, *texts):
        self.texts = iter(texts)
        self.sizes = []

    def read(self, image, limit):
        self.sizes.append(image.size)
        text = next(self.texts)
        return dict(text=text, flags=[] if text else ["empty"])


def sheet():
    page = Page(1, Image.new("RGB", (620, 760), "white"), [])
    return page, ImageDraw.Draw(page.image)


def chart(photo=False):
    page, pen = sheet()
    if photo:
        page.figures.append((100, 25, 430, 168))
        pen.rectangle((100, 25, 429, 167), fill="navy")
    pen.line([(120, 235), (120, 480), (530, 480)], fill="black", width=3)
    pen.line([(120, 456), (280, 320), (380, 375), (503, 275)], fill="black", width=4)
    pen.text((166, 560), "Fig. 3 Chart", fill="black", font_size=22)
    return page


def table():
    page, pen = sheet()
    for x in [45, 255, 365, 565]:
        pen.line((x, 180, x, 360), fill="black", width=3)
    for y in [180, 240, 300, 360]:
        pen.line((45, y, 565, y), fill="black", width=3)
    data = ["Source", "Value", "Category", "Alpha", "171", "", "Beta", "142", "Second"]
    for i, text in enumerate(data):
        pen.text(
            ([60, 270, 380][i % 3], 192 + 60 * (i // 3)),
            text,
            fill="black",
            font_size=21,
        )
    return page, Reader(*filter(bool, data))


class Quality(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "result.zip"

    def test_photo_and_line_graph(self):
        result = book.process_page(Reader("Fig. 3 Chart"), chart(True))
        regs = result.evidence["regions"]
        self.assertEqual(
            [r["basis"] for r in regs], ["pdf", "axes", "strokes", "caption"]
        )
        self.assertIn(result.evidence["figureSource"], result.text)
        self.assertEqual(regs[-1]["box"], [0, 0, 620, 760])
        self.assertTrue(book.covers(regs[1]["box"], (120, 235, 530, 480)))
        self.assertEqual(book.publish([(1, result)], 1, self.path), 0)
        with ZipFile(self.path) as z:
            self.assertEqual(len(json.loads(z.read("pages.json"))[0]["images"]), 2)

    def test_independent_visual_detection(self):
        with patch("amd_server.layout.graphics", return_value=[]):
            result = book.process_page(Reader("Chart title"), chart())
        self.assertIn("layout_review", result.issues)
        self.assertTrue(result.assets)
        self.assertEqual(book.publish([(1, result)], 1, self.path), 1)
        with ZipFile(self.path) as z:
            page = json.loads(z.read("pages.json"))[0]
            item = next(r for r in page["regions"] if r["kind"] == "visual")
            self.assertEqual(item["box"], [0, 0, *page["size"]])
            self.assertIn(item["review"], z.read("document.md").decode())

    def test_box_around_a_paragraph_is_not_a_figure(self):
        page, pen = sheet()
        pen.rectangle((35, 100, 580, 400), outline="black", width=3)
        pen.text((85, 160), "Some words in a frame", fill="black", font_size=20)
        data = book.process_page(Reader("Some words in a frame"), page)
        self.assertEqual(data.assets, {})
        self.assertEqual(data.issues, [])
        data.text = "Some words"
        with self.assertRaisesRegex(quality.PageError, "incomplete_regions"):
            book.publish([(1, data)], 1, self.path)

    def test_adjacent_line_drawings_with_separate_captions(self):
        page, pen = sheet()
        for x, y in [(140, 240), (312, 215)]:
            pen.rectangle((x, y, x + 116, 348), outline="black", width=2)
            pen.line((x, y + 35, x + 90, y + 70), fill="black", width=3)
        pen.text((168, 378), "Fig. 2.4     Fig. 2.5", fill="black", font_size=20)
        result = book.process_page(Reader("图（2.4）  图（2.5）"), page)
        self.assertEqual(
            [r["kind"] for r in result.evidence["regions"]],
            ["figure", "figure", "text", "source"],
        )
        self.assertEqual(
            [r["box"][0] for r in result.evidence["regions"][:2]], [138, 310]
        )
        self.assertEqual(book.publish([(1, result)], 1, self.path), 0)

    def test_removing_both_figure_and_link_blocks_publish(self):
        result = book.process_page(Reader("Fig. 3 Chart"), chart())
        result.text = "Fig. 3 Chart"
        info = result.evidence["regions"].pop(0)
        del result.assets[info["image"]]
        del result.evidence["assetDigests"][info["image"]]
        with self.assertRaisesRegex(quality.PageError, "missing_figure"):
            book.publish([(1, result)], 1, self.path)
        self.assertFalse(self.path.exists())

    def test_new_archive_integrity(self):
        data = book.process_page(Reader("Fig. 3 Chart"), chart())
        book.publish([(1, data)], 1, self.path)
        with ZipFile(self.path) as z:
            original = {name: z.read(name) for name in z.namelist()}
        for key in ["quality.md", "document.md", *data.assets]:
            with self.subTest(entry=key):
                with ZipFile(self.path, "w") as z:
                    for name, value in original.items():
                        z.writestr(name, value if name != key else b"broken")
                with self.assertRaises(ValueError):
                    book.verify(self.path, 1)

    def test_table_preserves_empty_cell(self):
        page, reader = table()
        result = book.process_page(reader, page)
        self.assertIn("| Alpha | 171 |  |\n| Beta | 142 | Second |", result.text)
        self.assertEqual(result.issues, [])
        self.assertEqual(len(reader.sizes), 8)
        self.assertEqual(len(result.assets), 1)

    def test_table_preserves_unreadable_content(self):
        page, reader = table()
        ImageDraw.Draw(page.image).text(
            (380, 252), "faint", fill="#efefef", font_size=21
        )
        result = book.process_page(reader, page)
        self.assertIn("table_cell", result.issues)
        self.assertEqual(result.evidence["regions"][0]["uncertainCells"], [[2, 3]])
        result = book.process_page(Reader("two\nlines"), page)
        self.assertIn("table_image", result.issues)
        self.assertEqual(result.text.count("![图"), 1)
        self.assertEqual(book.publish([(1, result)], 1, self.path), 1)

    def test_merged_cell_is_not_guessed(self):
        page, _ = table()
        ImageDraw.Draw(page.image).rectangle((252, 243, 258, 297), fill="white")
        data = book.process_page(Reader(), page)
        self.assertEqual(data.issues, ["table_image"])
        self.assertNotIn("|", data.text)

    def test_blank_noise_and_faint_footnote(self):
        page, pen = sheet()
        self.assertEqual(book.process_page(Reader(), page).issues, ["blank"])
        pen.text((35, 50), "Question 8.", fill="black", font_size=23)
        for x in range(18, 600, 12):
            for y in range(400, 710, 10):
                pen.point((x, y), fill="#eaeaea")
        self.assertEqual([r.kind for r, _ in layout(page)], ["text"])
        self.assertLess(next(layout(page))[0].box[-1], 100)
        pen.text((32, 700), "1 Footnote", fill="#ededed", font_size=14)
        self.assertGreater(next(layout(page))[0].box[-1], 700)
        page, pen = sheet()
        pen.text((30, 50), "pale", fill="#fbfbfb", font_size=16)
        result = book.process_page(Reader(), page)
        self.assertEqual(result.issues, ["uncertain_background"])
        self.assertEqual(book.publish([(1, result)], 1, self.path), 1)

    def test_unreadable_text_is_not_background(self):
        page, pen = sheet()
        pen.text((12, 13), "9.", fill="black", font_size=21)
        reader = Reader("", "")
        with self.assertRaisesRegex(quality.PageError, "text_incomplete"):
            book.process_page(reader, page)
        self.assertEqual(len(reader.sizes), 2)
        self.assertGreater(reader.sizes[1][0], reader.sizes[0][0])

    def test_footnote_formula_and_independent_questions(self):
        body = "第三章 例题\n" + r"\(\underset{\cdot}{近}\)处\(^{①}\)" + "\n①注释"
        self.assertEqual(
            quality.normalize(body), "## 第三章 例题\n\n" + body.split("\n", 1)[1]
        )
        equation = r"\(y=1+\)" + "\n" + r"\(x\)"
        self.assertEqual(quality.normalize(equation), equation)
        for original in ["\\(x+\\)\n\\(y\\)", "\\(x=3+\\)\n(2) \\(y\\)"]:
            self.assertEqual(quality.normalize(original), original)

    def test_chapter_boundaries_and_repeated_figure_number(self):
        texts = [
            "第一章 绪论\n见图 2",
            "图 2 示意图",
            "第二章 方法\n见图 2",
            "正文",
            "如图(4.1)所示",
        ]
        records = [dict(issues=[], regions=[]) for _ in texts]
        records[0]["regions"] = [dict(kind="figure")]
        quality.reconcile(records, texts)
        self.assertTrue(all(not row["issues"] for row in records))

    def test_alternating_headers_and_continued_note(self):
        bodies = [
            f"{'Left' if i % 2 else 'Right'}\n相同正文\n段落 {i}\n{i}"
            for i in range(1, 7)
        ]
        bodies[0] = bodies[0].replace("段落 1", "段落①未完")
        bodies[1] = bodies[1].replace("段落 2", "待续\n①注释内容")
        records = [dict(issues=[], edges=[True, True]) for _ in bodies]
        quality.reconcile(records, bodies)
        self.assertEqual([r["printedPage"] for r in records], list("123456"))
        self.assertTrue(all(t.startswith("相同正文") for t in bodies))
        self.assertIn("①未完", bodies[0])
        self.assertIn("①注释内容", bodies[1])
        bodies = ["正文\n计算结果\n42"] * 3
        quality.reconcile(
            [dict(issues=[], edges=[False, True]) for _ in bodies], bodies
        )
        self.assertEqual(bodies, ["正文\n计算结果\n42"] * 3)

    def test_vertical_note_requires_layout_evidence(self):
        content = "一列正文\n又一列很长很长的正文\n側記\n十九"
        record = {"issues": [], "sideColumn": [0, 0, 40, 300]}
        self.assertEqual(quality.separate_side({}, content), content)
        self.assertTrue(quality.separate_side(record, content).endswith("正文"))
        self.assertEqual(record["sideText"], "側記")
        self.assertEqual(record["printedPage"], "十九")

    def test_stacked_corner_note_keeps_title_and_crop(self):
        page, pen = sheet()
        for i, line in enumerate(["AC", "398", "Z12"]):
            pen.text((54, 24 + 19 * i), line, fill="black", font_size=15)
        pen.text((143, 112), "Chapter heading", fill="black", font_size=20)
        reader = Reader("AC\n398\nZ12 Chapter heading")
        data = book.process_page(reader, page)
        self.assertEqual(data.issues, ["margin_review"])
        self.assertIn("Chapter heading", data.text)
        self.assertEqual(len(data.assets), 1)
        self.assertEqual(book.publish([(1, data)], 1, self.path), 1)

    def test_mirrored_headers_with_printed_numbers(self):
        records = [dict(issues=[], edges=[True, False]) for _ in range(8)]
        bodies = [
            (f"{n} Chapter 1" if n % 2 == 0 else f"Running title {n}") + "\nBody\nMore"
            for n in range(8, 16)
        ]
        quality.reconcile(records, bodies)
        self.assertEqual(bodies, ["Body\nMore"] * 8)
        self.assertEqual(
            [r["printedPage"] for r in records], list(map(str, range(8, 16)))
        )


class Recovery(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(service, "ROOT", root))
        self.enterContext(patch.object(pipeline, "event"))
        service.init()
        self.task = submit("1", "owner", 1)

    def test_only_compatible_page_records_are_reused(self):
        row = worker.claim()
        data = book.process_page(Reader("Fig. 3 Chart"), chart())
        journal.save(row, 1, data)
        self.assertEqual(journal.load(row, 1), data)
        file = service.directory(self.task) / "1-1" / "page.json"
        for change in ({"version": 0}, {"page": 2}):
            file.write_text(
                json.dumps(
                    {
                        **json.loads(file.read_bytes()),
                        "version": journal.FORMAT,
                        "page": 1,
                        **change,
                    }
                )
            )
            with service.db() as c:
                c.execute(
                    "update checkpoint set digest=?",
                    (journal.digest(file.read_bytes()),),
                )
            self.assertIsNone(journal.load(row, 1))
        with service.db() as c:
            c.execute("update tasks set state='queued'")
        pipeline.run(Fake(), until_idle=True)
        self.assertEqual(service.status(self.task, "owner")["state"], "ready")

    def test_failed_page_retry_and_review_count(self):
        class Engine:
            def read_batch(self, images, limit):
                return [dict(text="", flags=["empty"]) for _ in images]

        pipeline.run(Engine(), until_idle=True)
        st = service.status(self.task, "owner")
        self.assertEqual(
            (st["state"], st["failedPage"], st["error"]),
            ("failed", 1, "text_incomplete"),
        )
        service.retry(self.task, "owner")
        self.assertIsNone(service.status(self.task, "owner")["failedPage"])
        with patch.object(
            Fake, "read_batch", return_value=[dict(text="见图 99", flags=[])]
        ):
            pipeline.run(Fake(), until_idle=True)
        st = service.status(self.task, "owner")
        self.assertEqual((st["state"], st["reviewPages"]), ("ready", 0))
        path = service.directory(self.task) / "result.zip"
        with ZipFile(path) as z:
            self.assertNotIn("figure_reference", z.read("quality.md").decode())
            self.assertTrue(json.loads(z.read("pages.json"))[0]["reviewImages"])
