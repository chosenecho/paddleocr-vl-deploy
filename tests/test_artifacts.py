import base64
import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from deploy.artifacts import Artifacts, ResultError


def png():
    def chunk(kind, value):
        return struct.pack(">I", len(value)) + kind + value + struct.pack(">I", zlib.crc32(kind+value) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b"")


def response(text="hello", images=None, count=1):
    return {"errorCode": 0, "result": {"pageCount": count, "layoutParsingResults": [
        {"markdown": {"text": text, "images": images}, "qualityFlags": ["TEST"], "effectiveChars": 5, "retryInfo": {"attempts": 1}}
    ]}}


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.artifacts = Artifacts(self.temp.name, "run")
        self.task = {"task_id": "task", "document_id": "doc", "chunk_idx": 0, "start_page": 0, "end_page": 1, "num_pages": 1, "status": "done"}
        self.doc = {"document_id": "doc", "expected_pages": 1}

    def tearDown(self):
        self.temp.cleanup()

    def test_blank_page_and_quality_always_saved(self):
        self.artifacts.publish_chunk(self.task, response(""))
        directory = self.artifacts.chunk_dir(self.task)
        self.assertTrue(self.artifacts.validate(directory, 1, "task"))
        record = json.loads((directory / "pages.json").read_text())[0]
        self.assertEqual(record["markdown"], "")
        self.assertEqual(record["qualityFlags"], ["TEST"])
        self.assertNotIn("prunedResult", record)

    def test_page_count_and_business_error(self):
        for data in (response(count=2), {"errorCode": 3, "errorMsg": "bad"}, {"result": {}}, response(count=True)):
            with self.assertRaises(ResultError):
                self.artifacts.publish_chunk(self.task, data)
        self.assertFalse(self.artifacts.chunk_dir(self.task).exists())

    def test_images_saved_rewritten_and_merged(self):
        data = base64.b64encode(png()).decode()
        self.artifacts.publish_chunk(self.task, response("![red](../../figure.png)", {"../../figure.png": data}), True)
        chunk = self.artifacts.chunk_dir(self.task)
        page = json.loads((chunk / "pages.json").read_text())[0]
        self.assertEqual((chunk / page["images"][0]).read_bytes(), png())
        self.assertIn(page["images"][0], (chunk / "content.md").read_text())
        self.artifacts.publish_document(self.doc, [self.task])
        final = self.artifacts.document_dir(self.doc)
        self.assertTrue((final / page["images"][0]).is_file())
        self.assertTrue(self.artifacts.validate(final, 1, "doc"))

    def test_image_targets_are_rewritten_once_without_changing_text(self):
        data = base64.b64encode(png()).decode()
        # A source name can overlap another name or even an emitted target.
        emitted_name = "images/c00000_p000001_0000.png"
        for names in (("a.png", "aa.png"), ("aa.png", "a.png"), ("a.png", emitted_name)):
            with self.subTest(names=names):
                first, second = names
                text = (f"Names: {first}, {second}. [download]({first})\n"
                        f"![first {first}]({first})\n![second]({second})\n![again]({first})")
                self.artifacts.publish_chunk(
                    self.task, response(text, dict.fromkeys(names, data)), True)
                chunk = self.artifacts.chunk_dir(self.task)
                page = json.loads((chunk / "pages.json").read_text())[0]
                target_first, target_second = page["images"]
                expected = (f"Names: {first}, {second}. [download]({first})\n"
                            f"![first {first}]({target_first})\n![second]({target_second})\n"
                            f"![again]({target_first})")
                self.assertEqual(page["markdown"], expected)
                self.assertEqual((chunk / "content.md").read_text(), expected)
                self.artifacts.publish_document(self.doc, [self.task])
                final = self.artifacts.document_dir(self.doc)
                self.assertEqual((final / "content.md").read_text(), expected)
                for target in page["images"]:
                    self.assertEqual((final / target).read_bytes(), png())

    def test_generated_target_does_not_mask_missing_source_image(self):
        data = base64.b64encode(png()).decode()
        text = "![known](a.png)\n![missing](images/c00000_p000001_0000.png)"
        with self.assertRaisesRegex(ResultError, "Unresolved markdown image"):
            self.artifacts.publish_chunk(self.task, response(text, {"a.png": data}), True)
        self.assertFalse(self.artifacts.chunk_dir(self.task).exists())

    def test_corrupt_images_and_missing_references(self):
        for images in ({"x.png": "%%bad"}, {"x.png": base64.b64encode(png()[:-6]).decode()}, {}):
            with self.assertRaises(ResultError):
                self.artifacts.publish_chunk(self.task, response("![](x.png)", images), True)
        self.assertFalse(self.artifacts.chunk_dir(self.task).exists())

    def test_tampered_file_invalidates_manifest(self):
        self.artifacts.publish_chunk(self.task, response())
        directory = self.artifacts.chunk_dir(self.task)
        (directory / "content.md").write_text("corrupt")
        self.assertFalse(self.artifacts.validate(directory, 1, "task"))
        with self.assertRaises(ResultError):
            self.artifacts.publish_document(self.doc, [self.task])

    def test_merge_rejects_missing_and_extra_coverage(self):
        self.artifacts.publish_chunk(self.task, response())
        with self.assertRaises(ResultError):
            self.artifacts.publish_document({"document_id": "doc", "expected_pages": 2}, [self.task])
        with self.assertRaises(ResultError):
            self.artifacts.publish_document(self.doc, [])

    def test_malformed_manifest_is_invalid_instead_of_crashing(self):
        self.artifacts.publish_chunk(self.task, response())
        directory = self.artifacts.chunk_dir(self.task)
        manifest = json.loads((directory / "manifest.json").read_text())
        manifest["files"] = []
        (directory / "manifest.json").write_text(json.dumps(manifest))
        self.assertFalse(self.artifacts.validate(directory, 1, "task"))

    def test_merge_interruption_then_recovery(self):
        self.artifacts.publish_chunk(self.task, response())
        import deploy.artifacts as module
        replace = module.os.replace
        def interrupt(source, destination):
            if Path(destination) == self.artifacts.document_dir(self.doc):
                raise OSError("simulated publish crash")
            return replace(source, destination)
        with patch.object(module.os, "replace", side_effect=interrupt):
            with self.assertRaises(OSError):
                self.artifacts.publish_document(self.doc, [self.task])
        self.assertFalse(self.artifacts.document_dir(self.doc).exists())
        self.artifacts.publish_document(self.doc, [self.task])
        self.assertTrue(self.artifacts.validate(self.artifacts.document_dir(self.doc), 1, "doc"))


if __name__ == "__main__":
    unittest.main()
