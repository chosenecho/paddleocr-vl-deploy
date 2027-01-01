"""Regression cases distilled from real scans, without bundling book contents."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

from amd_pipeline import Fake, submit
from amd_server import book, journal, pipeline, service
from amd_server.document import IncompleteText, group_figures, recognize
from amd_server.layout import layout
from test_amd_quality import Reader, sheet


class LayoutRecovery(unittest.TestCase):
    def test_narrow_columns_keep_shared_heading_and_caption_in_order(self):
        for edge in (80, 300):
            page, pen = sheet()
            for y in (130, 165, 200, 235):
                pen.rectangle((40, y, 303, y + 12), fill="black")
                pen.rectangle((316, y, 580, y + 12), fill="black")
            pen.rectangle((210, edge, 410, edge + 15), fill="black")
            with patch("amd_server.layout.graphics", return_value=[]):
                boxes = [r.box for r, _ in layout(page)]
            self.assertEqual(
                boxes.pop(0 if edge == 80 else -1), (210, edge, 411, edge + 16)
            )
            self.assertEqual(boxes, [(40, 130, 304, 248), (316, 130, 581, 248)])

    def test_right_header_and_left_folio_stay_outside_columns(self):
        page, pen = sheet()
        pen.rectangle((450, 25, 550, 40), fill="black")
        pen.rectangle((50, 704, 70, 719), fill="black")
        for y in range(110, 610, 40):
            for x in (40, 316):
                pen.rectangle((x, y, x + 263, y + 12), fill="black")
        with patch("amd_server.layout.graphics", return_value=[]):
            header, left, right, footer = (r.box for r, _ in layout(page))
        self.assertEqual(header, (450, 25, 551, 41))
        self.assertLess(left[2], right[0])
        self.assertEqual(footer, (50, 704, 71, 720))

    def test_short_gap_in_single_column_does_not_split_paragraph(self):
        page, pen = sheet()
        for y in (130, 165, 200, 235):
            pen.rectangle((40, y, 306, y + 12), fill="black")
            pen.rectangle((313, y, 580, y + 12), fill="black")
        with patch("amd_server.layout.graphics", return_value=[]):
            self.assertEqual(len(list(layout(page))), 1)

    def test_insets_follow_continuous_text_before_standalone_image(self):
        from amd_server.layout import Region

        page, pen = sheet()
        for y in (100, 145, 190, 275, 420):
            for x in range(30, 200, 16):
                pen.rectangle((x, y, x + 9, y + 17), fill="black")
        figures = [
            Region("figure", (300, y, 500, y + 70), "pdf")
            for y in (90, 180, 320)
        ]
        with patch("amd_server.layout.graphics", return_value=figures):
            first, middle, end, a, b, standalone, last = [r for r, _ in layout(page)]
            result = book.process_page(Reader("start", "middle", "end", "next"), page)
        self.assertIn("start\nmiddle\nend\n\n![", result.text)
        self.assertTrue(result.text.endswith("next"))
        self.assertEqual([a, b, standalone], figures)
        self.assertEqual((first.box[1], middle.box[1], end.box[3]), (100, 190, 293))
        self.assertEqual(last.box[1], 420)

    def test_inset_table_finishes_line_unless_gap_is_inside_caption(self):
        from amd_server.layout import Region

        page, pen = sheet()
        for y in (120, 145, 170):
            pen.rectangle((30, y, 200, y + 17), fill="black")
        figure = Region("table", (300, 100, 501, 150), "ruled_grid")
        with patch("amd_server.layout.graphics", return_value=[figure]):
            first, _, last = list(layout(page))
            self.assertEqual((first[0].box[3], last[0].box[1]), (163, 170))
            page.captions.add((145, 188))
            first, _, last = list(layout(page))
            self.assertEqual((first[0].box[3], last[0].box[1]), (138, 145))

    def test_lone_axes_do_not_slice_across_ink(self):
        from amd_server.layout import foreground, grid_regions

        page, pen = sheet()
        pen.line([(325, 90), (325, 410), (575, 410)], fill="black", width=3)
        mask = foreground(page.image)
        axis, = grid_regions(mask)
        self.assertEqual(axis.basis, "axes")
        for x in range(200, 325, 20):
            y = 190 + x % 40
            mask[y:y + 10, x:x + 23] = True
        self.assertFalse(list(grid_regions(mask)))

    def test_inset_preserves_crossing_line_until_page_end(self):
        from amd_server.layout import Region

        page, pen = sheet()
        pen.rectangle((30, 115, 200, 138), fill="black")
        pen.rectangle((30, 150, 200, 169), fill="black")
        # The detected figure ends mid-line and the photo continues below it.
        pen.rectangle((300, 100, 500, 225), fill="navy")
        figure = Region("figure", (300, 100, 501, 160), "pdf")
        with patch("amd_server.layout.graphics", return_value=[figure]):
            first, last, picture = list(layout(page))
        self.assertEqual(picture[0], figure)
        self.assertEqual(first[0].box[3], 139)
        self.assertEqual(last[0].box[1], 150)
        self.assertEqual(last[1].crop((0, 0, 171, 20)).getbbox(), None)

    def test_axis_padding_preserves_adjacent_prose(self):
        from PIL import ImageChops, ImageOps

        page, pen = sheet()
        for y in range(100, 410, 32):
            pen.text((30, y), "Ordinary text near a chart", font_size=24, fill="black")
        prose = ImageOps.invert(page.image).getbbox()
        pen.line([(325, 90), (325, 410), (575, 410)], fill="black", width=3)
        for image in (page.image, ImageOps.mirror(page.image)):
            page.image = image
            regions = list(layout(page))
            self.assertEqual([r.basis for r, _ in regions], ["strokes", "axes"])
            text, crop = regions[0]
            self.assertEqual(crop.width, prose[2] - prose[0])
            self.assertIsNone(ImageChops.difference(crop, image.crop(text.box)).getbbox())

    def test_illustrated_columns_are_independent(self):
        from amd_server.layout import Region

        page, pen = sheet()
        for x in (30, 355):
            for y in (70, 110, 150, 450, 500, 550):
                pen.rectangle((x, y, x + 220, y + 12), fill="black")
        left = Region("figure", (40, 300, 245, 410), "pdf")
        right = Region("table", (350, 200, 575, 280), "ruled_grid")
        evidence = {}
        with patch("amd_server.layout.graphics", return_value=[right, left]):
            regions = [r for r, _ in layout(page, evidence=evidence)]
        self.assertEqual(
            [r.kind for r in regions],
            ["text", "figure", "text", "text", "table", "text"],
        )
        mid = evidence["columnSplit"]
        self.assertTrue(all(r.box[2] <= mid for r in regions[:3]))
        self.assertTrue(all(r.box[0] >= mid for r in regions[3:]))
        spanning = Region("figure", (40, 220, 570, 290), "pdf")
        evidence = {}
        with patch("amd_server.layout.graphics", return_value=[spanning]):
            regions = [r for r, _ in layout(page, evidence=evidence)]
        self.assertNotIn("columnSplit", evidence)
        self.assertEqual(regions.count(spanning), 1)

    def test_inline_reference_keeps_source_only_when_no_image_was_exported(self):
        from test_amd_quality import chart

        page, pen = sheet()
        pen.text((100, 200), "See Figure 12.9", fill="black", font_size=22)
        for text in ("参见图2-3-1-1中的建筑", "See Figure 12.9 for details"):
            result = book.process_page(Reader(text), page)
            self.assertEqual(result.issues, ["figure_source"])
            self.assertIn(result.evidence["figureSource"], result.text)
            self.assertEqual(len(result.assets), 1)
            self.assertNotIn("figureSource", book.process_page(Reader(text), chart()).evidence)

    def test_source_uses_pdf_caption_even_if_ocr_misses_it(self):
        from test_amd_quality import chart

        page = chart()
        page.captions = {(560, 582)}
        result = book.process_page(Reader("unrelated words"), page)
        self.assertIn(result.evidence["figureSource"], result.text)
        self.assertEqual(len(result.assets), 2)
        with patch("amd_server.layout.graphics", return_value=[]):
            result = book.process_page(Reader("unrelated words"), page)
        self.assertEqual(len(result.assets), 1)
        self.assertEqual(
            result.evidence["figureSource"], result.evidence["regions"][-1]["review"]
        )

    def test_scan_background_and_figure_tiles(self):
        boxes = [(110, y, 490, y + 16) for y in (72, 100, 128, 480)]
        images = [
            (50, 50, 580, 690),
            (120, 200, 180, 245),
            (190, 215, 275, 301),
            (280, 303, 390, 368),
        ]
        self.assertEqual(group_figures(images, boxes, (620, 760)), [(0, 144, 620, 480)])
        self.assertEqual(group_figures(images, [], (620, 760)), images)

    def test_diagram_labels_do_not_split_tiles(self):
        lines = [(75, 30, 890, 55), (500, 162, 680, 184), (380, 412, 563, 433)]
        tiles = [(480, 115, 619, 208), (340, 137, 450, 167), (385, 163, 477, 215)]
        self.assertEqual(
            group_figures(tiles, lines, (1000, 1250), {(412, 433)}),
            [(0, 55, 1000, 412)],
        )
        # A small icon beside prose must remain a separate asset.
        self.assertEqual(
            group_figures([(10, 25, 70, 65)], lines, (1000, 1250)), [(10, 25, 70, 65)]
        )

    def test_extract_side_column_once(self):
        for flip in (False, True):
            page, pen = sheet()
            x, left = (36, 480) if flip else (152, 24)
            for y in range(140, 440, 26):
                pen.text(
                    (x, y),
                    "A body paragraph of several words",
                    fill="black",
                    font_size=19,
                )
            for y in range(200, 320, 20):
                pen.text((left, y), "Margin note", fill="black", font_size=13)
            page.text_boxes = [(x, 135, x + 390, 460), (left, 196, left + 92, 329)]
            data = book.process_page(Reader("Body paragraph", "Margin note"), page)
            self.assertEqual(data.text.count("Margin note"), 1)
            self.assertIn("sidebar_review", data.issues)
            self.assertEqual(data.evidence["regions"][-1]["kind"], "sidebar")
            self.assertEqual(len(data.assets), 1)

    def test_shared_header_keeps_row_labels_with_descriptions(self):
        page, pen = sheet()
        pen.rectangle((25, 144, 540, 159), fill="navy")
        page.text_boxes = [(25, 144, 260, 159)]
        for y in (164, 218, 271, 332):
            pen.text((26, y), "Row label", fill="black", font_size=14)
            pen.text((160, y), "A description for this row", fill="black", font_size=16)
            page.text_boxes.extend([(26, y, 95, y + 16), (160, y, 490, y + 18)])
        regions = list(layout(page))
        self.assertEqual([reg.kind for reg, _ in regions], ["text"])
        reg, crop = regions[0]
        self.assertEqual(crop.tobytes(), page.image.crop(reg.box).tobytes())

    def test_short_connected_diagram_is_preserved(self):
        page, pen = sheet()
        pen.rectangle((165, 314, 255, 345), outline="black", width=2)
        pen.line((255, 330, 338, 330), fill="black", width=3)
        pen.ellipse((338, 314, 390, 345), outline="black", width=2)
        pen.line((180, 330, 260, 330), fill="black", width=3)
        pen.text((190, 275), "above", fill="black", font_size=15)
        pen.text((190, 380), "below", fill="black", font_size=15)
        self.assertIn("flow_diagram", [r.basis for r, _ in layout(page)])

    def test_image_only_is_visible(self):
        page, pen = sheet()
        page.figures = [(100, 120, 420, 580)]
        pen.rectangle((100, 120, 419, 579), fill="black")
        data = book.process_page(Reader(), page)
        self.assertIn("image_only", data.issues)
        self.assertEqual(len(data.assets), 1)

    def test_repeated_strip_has_bounded_retry(self):
        page, pen = sheet()
        pen.text((50, 50), "small caption", fill="black", font_size=16)
        reader = Mock()
        reader.read.return_value = dict(
            text="loop" * 512, flags=["truncated", "repetition"]
        )
        with self.assertRaises(IncompleteText):
            recognize(reader, page.image.crop((40, 45, 245, 80)))
        self.assertEqual(
            [call.args[1] for call in reader.read.call_args_list], [256, 256]
        )

    def test_runtime_error_is_not_a_partial_success(self):
        page, pen = sheet()
        pen.text((60, 60), "Body text", fill="black", font_size=18)
        reader = Mock()
        reader.read.side_effect = ValueError("invalid tensor")
        with self.assertRaisesRegex(ValueError, "invalid tensor"):
            book.process_page(reader, page, allow_partial=True)


class PipelineRecovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(service, "ROOT", self.root))
        self.enterContext(patch.object(pipeline, "event"))
        service.init()

    def test_failed_region_does_not_block_another_page(self):
        task = submit("1", "owner", 2)
        real = recognize

        def break_first(engine, *args, **kwargs):
            if engine.n == 1:
                raise IncompleteText("test")
            return real(engine, *args, **kwargs)

        with patch.object(book, "recognize", break_first):
            pipeline.run(Fake(), until_idle=True)
        status = service.status(task, "owner")
        self.assertEqual(
            (status["state"], status["done"], status["reviewPages"]), ("ready", 2, 1)
        )
        path = service.directory(task) / "result.zip"
        book.verify(path, 2)
        with ZipFile(path) as z:
            records = json.loads(z.read("pages.json"))
            self.assertIn("text_incomplete", records[0]["issues"])
            text = z.read("document.md").decode()
            self.assertIn(records[0]["reviewImages"][0], text)
            self.assertIn("CPU test output", text)

    def test_cross_task_resume_and_corruption(self):
        cache = journal.PageCache(self.root / "cache", Mock())
        first = submit("1", "owner", 2)
        pipeline.run(Fake(), until_idle=True, caches={first: cache})
        cache.commit.assert_called()
        (cache.root / "2" / "page.json").write_bytes(b"broken")
        second = submit("1", "another-owner", 2)
        new = journal.PageCache(cache.root, Mock())
        pipeline.run(Fake(), until_idle=True, caches={second: new})
        self.assertEqual(new.reused, 1)
        self.assertIsNotNone(new.restore(2))
        book.verify(service.directory(second) / "result.zip", 2)


class AdaptiveRecovery(unittest.TestCase):
    def bands(self):
        page, pen = sheet()
        for n in range(4):
            pen.rectangle((40, 40 + n * 140, 360, 95 + n * 140), fill="black")
        return page

    def test_split_stops_after_two_failed_halves(self):
        reader = Mock()
        reader.read.return_value = dict(text="cut", flags=["truncated"])
        with self.assertRaises(IncompleteText):
            recognize(reader, self.bands().image)
        self.assertEqual(reader.read.call_count, 3)

    def test_empty_retry_once(self):
        reader = Reader("", "recognized body")
        text, flags = recognize(reader, self.bands().image)
        self.assertEqual((text, flags), ("recognized body", []))
        self.assertEqual(len(reader.sizes), 2)

    def test_short_success_is_rechecked_without_copying_layer(self):
        reader = Reader("a short guess", "upper body " * 12, "lower body " * 12)
        text, flags = recognize(reader, self.bands().image, expected=190)
        self.assertIn("upper body", text)
        self.assertIn("lower body", text)
        self.assertIn("split_review", flags)

    def test_partial_segment_preserved(self):
        reader = Mock()
        reader.read.side_effect = [
            dict(text="cut", flags=["truncated"]),
            dict(text="usable top half", flags=[]),
            dict(text="", flags=["empty"]),
        ]
        result = book.process_page(reader, self.bands(), allow_partial=True)
        self.assertIn("usable top half", result.text)
        self.assertIn("text_incomplete", result.issues)
        self.assertIn("review/", result.text)

    def test_unresolved_coverage_stays_actionable(self):
        page = self.bands()
        page.text_boxes = [(40, 40, 360, 510)]
        page.text_counts = [500]
        result = book.process_page(
            Reader("short", "upper content", "lower content"), page
        )
        self.assertIn("coverage_short", result.issues)
        self.assertIn("review/", result.text)

    def test_only_noise_bypasses_inference(self):
        from PIL import Image, ImageDraw
        from amd_server.document import Page

        page = Page(1, Image.new("RGB", (1000, 1100), "white"), [])
        pen = ImageDraw.Draw(page.image)
        for i in range(200):
            pen.point(((i * 71) % 1000, (i * 19) % 1100), fill="#ccc")
        self.assertEqual(book.process_page(Reader(), page).issues, ["scan_noise"])
        pen.text((60, 120), "1. Actual text", fill="black", font_size=18)
        self.assertIn(
            "Actual text", book.process_page(Reader("1. Actual text"), page).text
        )

    def test_caption_source_and_risks(self):
        from amd_server import quality

        page, pen = sheet()
        pen.text((100, 200), "Fig. 4.7 Chart", fill="black", font_size=22)
        result = book.process_page(Reader("Fig. 4.7 Chart"), page)
        self.assertIn(result.evidence["figureSource"], result.text)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "checked.zip"
            self.assertEqual(book.publish([(1, result)], 1, path), 0)
            book.verify(path, 1)
            with ZipFile(path) as archive:
                self.assertIn(
                    "未单独导出图片，已保留原页。页码 1",
                    archive.read("quality.md").decode(),
                )
        rows = [
            dict(page=1, issues=["sidebar_review", "split_review"]),
            dict(page=2, issues=["layout_review"]),
            dict(page=3, issues=["text_incomplete", "split_review"]),
            dict(page=4, issues=["figure_source"]),
        ]
        quality.classify(rows)
        self.assertEqual(
            [r["reviewLevel"] for r in rows], ["info", "check", "required", "info"]
        )
        self.assertEqual(sum(map(quality.needs_review, rows)), 2)
        self.assertIn("待复核 2 页", quality.report(rows))


class CaptionBoundaryTests(unittest.TestCase):
    def test_disconnected_labels_and_panels_stay_together(self):
        import numpy as np
        from amd_server.layout import diagram_boxes

        mask = np.zeros((1000, 1000), dtype=bool)
        mask[100:120, 300:920] = True
        mask[160:350, 300:500] = True
        mask[160:350, 550:860] = True
        mask[360:380, 310:840] = True
        mask[410:430, 400:750] = True
        mask[200:240, 50:160] = True
        seed = (300, 160, 500, 350)
        tile = (320, 200, 370, 230)
        args = (mask, [seed], {(410, 430)}, [tile], [tile])
        (box,) = diagram_boxes(*args, [])
        self.assertTrue(book.covers(box, (300, 160, 860, 380)))
        self.assertGreater(box[0], 160)
        self.assertGreater(box[1], 120)
        self.assertLess(box[3], 410)
        self.assertEqual(diagram_boxes(*args, [(280, 360, 900, 380)]), [tile])
        self.assertEqual(diagram_boxes(mask, [seed], set(), [], [], []), [])

    def test_short_text_is_info(self):
        from amd_server.quality import classify

        page, pen = sheet()
        pen.text((60, 14), "404", fill="black")
        pen.text((530, 14), "ABC", fill="black")
        page.figures = [(60, 60, 560, 300)]
        pen.rectangle(page.figures[0], fill="navy")
        pen.text((85, 410), "body text", fill="black")
        for body, expected in [("正文内容" * 40, "info"), ("短句", "info")]:
            result = book.process_page(Reader("404 附录", body), page)
            row = dict(result.evidence, issues=result.issues, images=["figure"])
            classify([row])
            self.assertIn("low_text", row["issues"])
            self.assertEqual(row["reviewLevel"], expected)

    def test_notes_next_to_diagram_and_table(self):
        page, pen = sheet()
        page.figures = [(230, 230, 510, 460)]
        pen.rectangle(page.figures[0], fill="navy")
        page.text_boxes = [
            (190, 80, 540, 120),
            (84, 265, 177, 310),
            (84, 315, 113, 330),
        ]
        pen.text((84, 315), "0.2", fill="black", font_size=12)
        pen.text((190, 80), "body text", fill="black")
        for top in (265, 280, 295):
            pen.text((84, top), "side note", fill="black", font_size=12)
        regions = [r for r, _ in layout(page)]
        self.assertEqual([r.kind for r in regions], ["text", "figure", "sidebar"])
        self.assertLess(regions[-1].box[2], 190)
        self.assertGreaterEqual(regions[-1].box[3], 330)


class DiagramAndMathTests(unittest.TestCase):
    def test_disconnected_panels_require_space_and_no_body(self):
        from amd_server.layout import sparse_diagrams, foreground

        page, pen = sheet()
        page.captions = {(280, 300)}
        page.text_boxes = [(200, 280, 440, 300)]
        pen.text((220, 40), "previous paragraph", fill="black", font_size=20)
        for x in (160, 275, 390):
            pen.ellipse((x, 110, x + 75, 210), outline="black", width=3)
        pen.text((200, 280), "Fig 1.2 caption", fill="black", font_size=20)
        pen.text((120, 350), "next paragraph", fill="black", font_size=20)
        mask = foreground(page.image, faint=False)
        (region,) = sparse_diagrams(page, mask)
        self.assertTrue(book.covers(region.box, (160, 110, 465, 210)))
        self.assertLess(region.box[3], 280)
        page.text_boxes.append((100, 170, 530, 191))
        self.assertEqual(list(sparse_diagrams(page, mask)), [])

    def test_table_budget_and_single_pass(self):
        from amd_server.quality import read_grid
        from test_amd_quality import table

        page, _ = table()
        reader = Reader("")
        self.assertIsNone(read_grid(reader, page, (range(7), range(7)), []))
        self.assertFalse(reader.sizes)
        grid = ([45, 255, 365, 565], [180, 240, 300, 360])
        self.assertIsNone(read_grid(reader, page, grid, []))
        self.assertEqual(len(reader.sizes), 1)

    def test_unrecognized_symbols_remain_visible(self):
        page, pen = sheet()
        pen.text((50, 50), "a line of text", fill="black", font_size=18)
        text = r"354 <UNK> 第5章 \(z_i\) 是 \(arnothing\) 对应于第 i 个分量"
        self.assertEqual(book.process_page(Reader(text), page).text, text)

    def test_cover_uses_regular_layout(self):
        page, pen = sheet()
        page.figures = [(50, 40, 220, 110), (240, 40, 405, 110)]
        page.text_boxes = [(50, 40, 405, 110)]
        pen.text((50, 45), "TITLE TEXT", fill="black", font_size=46)
        pen.text((150, 400), "Author and publisher", fill="black", font_size=22)
        result = book.process_page(Reader("TITLE TEXT", "Author and publisher"), page)
        self.assertIn("TITLE TEXT", result.text)
        self.assertNotIn(
            "title_tiles", [r["basis"] for r in result.evidence["regions"]]
        )
