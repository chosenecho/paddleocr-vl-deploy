import asyncio
from contextlib import contextmanager
import json
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from deploy.batch_runner import HTTPFailure, build_parser, run_batch
from deploy.task_store import TaskStore


def good_response(text="hello"):
    return {"errorCode": 0, "result": {"pageCount": 1, "layoutParsingResults": [
        {"markdown": {"text": text, "images": {}}, "qualityFlags": [], "effectiveChars": len(text), "retryInfo": {}}
    ]}}


class BatchRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "input"
        self.source.mkdir()
        (self.source / "a.png").write_bytes(b"synthetic input")
        self.output = self.root / "output"
        self.calls = 0

    def tearDown(self):
        self.temp.cleanup()

    def args(self, *extra):
        return build_parser().parse_args(["--input-dir", str(self.source), "--output-dir", str(self.output), *extra])

    async def backend(self, payload):
        self.calls += 1
        return good_response()

    async def no_sleep(self, _delay):
        pass

    @contextmanager
    def database(self):
        conn = sqlite3.connect(self.output / "progress.db")
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    async def test_log_id_is_task_id_and_stable_across_retries(self):
        payloads = []
        async def backend(payload):
            payloads.append(payload)
            if len(payloads) == 1:
                raise HTTPFailure(503, "busy")
            return good_response()
        await run_batch(self.args(), backend, self.no_sleep)
        with self.database() as conn:
            task_id = conn.execute("SELECT task_id FROM tasks").fetchone()[0]
        self.assertEqual([p.get("logId") for p in payloads], [task_id, task_id])

    async def test_done_restart_deleted_final_and_finalize_without_http(self):
        result = await run_batch(self.args(), self.backend)
        self.assertEqual(self.calls, 1)
        rid = result[0]["run_id"]
        final = next((self.output / "runs" / rid / "documents").glob("*/content.md"))
        final.unlink()
        final_args = build_parser().parse_args(["--output-dir", str(self.output), "--finalize-only"])
        result = await run_batch(final_args, self.backend)
        self.assertEqual(self.calls, 1)
        self.assertTrue(final.exists())
        self.assertEqual(result[0]["documents"][0]["status"], "done")
        await run_batch(self.args(), self.backend)
        self.assertEqual(self.calls, 1)

    async def test_published_chunk_before_database_commit_is_adopted(self):
        await run_batch(self.args(), self.backend)
        with self.database() as conn:
            conn.execute("UPDATE tasks SET status='running',manifest_path=NULL")
            conn.execute("UPDATE documents SET status='finalizing'")
        await run_batch(self.args(), self.backend)
        self.assertEqual(self.calls, 1)
        with self.database() as conn:
            self.assertEqual(conn.execute("SELECT status FROM tasks").fetchone()[0], "done")

    async def test_corrupt_done_chunk_reprocessed(self):
        await run_batch(self.args(), self.backend)
        chunk = next(self.output.glob("runs/*/chunks/*/*/content.md"))
        chunk.write_text("broken")
        await run_batch(self.args(), self.backend)
        self.assertEqual(self.calls, 2)
        self.assertEqual(chunk.read_text(), "hello")

    async def test_input_replaced_and_output_config_create_versions(self):
        first = await run_batch(self.args(), self.backend)
        (self.source / "a.png").write_bytes(b"replacement")
        second = await run_batch(self.args(), self.backend)
        self.assertEqual(first[0]["run_id"], second[0]["run_id"])
        self.assertEqual(len(list(self.output.glob("runs/*/chunks/*"))), 2)
        third = await run_batch(self.args("--save-json"), self.backend)
        self.assertNotEqual(first[0]["run_id"], third[0]["run_id"])
        self.assertEqual(self.calls, 3)
        self.assertEqual(len(second[0]["documents"]), 1)
        self.assertEqual(second[0]["documents"][0]["status"], "done")
        # Reverting bytes reactivates the archived SHA identity and its outputs.
        (self.source / "a.png").write_bytes(b"synthetic input")
        restored = await run_batch(self.args(), self.backend)
        self.assertEqual(self.calls, 3)
        self.assertEqual(len(restored[0]["documents"]), 1)
        self.assertEqual(restored[0]["documents"][0]["status"], "done")

    async def test_no_merge_and_configuration_excludes_concurrency(self):
        first = await run_batch(self.args("--no-merge-md"), self.backend)
        second = await run_batch(self.args("--no-merge-md", "--concurrency", "1"), self.backend)
        self.assertEqual(first[0]["run_id"], second[0]["run_id"])
        self.assertEqual(self.calls, 1)
        self.assertFalse(list(self.output.glob("runs/*/documents/*/content.md")))
        self.assertTrue(list(self.output.glob("runs/*/chunks/*/*/content.md")))

    async def test_short_response_fails_without_counting_pages(self):
        async def short(_payload):
            self.calls += 1
            return {"errorCode": 0, "result": {"pageCount": 0, "layoutParsingResults": []}}
        result = await run_batch(self.args("--max-retries", "2"), short, self.no_sleep)
        self.assertEqual(self.calls, 2)
        self.assertEqual(result[0]["done_pages"], 0)
        with self.database() as conn:
            row = conn.execute("SELECT status,error_class,retries FROM tasks").fetchone()
            self.assertEqual(tuple(row), ("failed", "result", 2))
        import subprocess
        import sys
        completed = await asyncio.to_thread(subprocess.run, [sys.executable, "deploy/batch_runner.py", "--output-dir", str(self.output), "--finalize-only"], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertIn("[incomplete]", completed.stdout)

    async def test_invalid_timeout_and_empty_finalize_are_explicit_errors(self):
        with self.assertRaisesRegex(ValueError, "timeout"):
            await run_batch(self.args("--timeout", "0"), self.backend)
        with self.assertRaisesRegex(ValueError, "No stored runs"):
            await run_batch(self.args("--finalize-only"), self.backend)

    async def test_retry_classification_and_retry_after(self):
        delays = []
        async def backend(_payload):
            self.calls += 1
            if self.calls == 1:
                raise HTTPFailure(503, "busy", 10)
            return good_response()
        async def sleep(delay):
            delays.append(delay)
        await run_batch(self.args(), backend, sleep)
        self.assertEqual(self.calls, 2)
        self.assertGreaterEqual(delays[0], 10)
        # Another document triggers a permanent HTTP input error once.
        (self.source / "b.png").write_bytes(b"second")
        async def bad(_payload):
            self.calls += 1
            raise HTTPFailure(413, "too large")
        await run_batch(self.args(), bad, self.no_sleep)
        self.assertEqual(self.calls, 3)

    async def test_changed_during_request_never_publishes(self):
        async def mutate(_payload):
            self.calls += 1
            (self.source / "a.png").write_bytes(b"modified while running")
            return good_response()
        await run_batch(self.args(), mutate)
        self.assertEqual(self.calls, 1)
        self.assertFalse(list(self.output.glob("runs/*/chunks/*/*/manifest.json")))
        with self.database() as conn:
            self.assertEqual(conn.execute("SELECT error_class FROM tasks").fetchone()[0], "source_changed")

    async def test_merge_failure_repaired_with_all_chunks_already_done(self):
        with patch("deploy.artifacts.Artifacts.publish_document", side_effect=OSError("merge interrupted")):
            await run_batch(self.args(), self.backend)
        self.assertEqual(self.calls, 1)
        result = await run_batch(self.args(), self.backend)
        self.assertEqual(self.calls, 1)
        self.assertEqual(result[0]["documents"][0]["status"], "done")

    async def test_touch_same_content_keeps_completed_identity(self):
        import os
        first = await run_batch(self.args(), self.backend)
        path = self.source / "a.png"
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        second = await run_batch(self.args(), self.backend)
        self.assertEqual(self.calls, 1)
        self.assertEqual(first[0]["run_id"], second[0]["run_id"])
        self.assertEqual(second[0]["documents"][0]["status"], "done")

    async def test_recomputed_chunk_refreshes_final_document(self):
        await run_batch(self.args(), self.backend)
        chunk = next(self.output.glob("runs/*/chunks/*/*/content.md"))
        chunk.write_text("corruption")
        async def replacement(_payload):
            self.calls += 1
            return good_response("new OCR output")
        await run_batch(self.args(), replacement)
        final = next(self.output.glob("runs/*/documents/*/content.md"))
        self.assertEqual(final.read_text(), "new OCR output")
        self.assertEqual(self.calls, 2)

    async def test_finalize_only_uses_stored_configuration(self):
        await run_batch(self.args("--save-json"), self.backend)
        final = next(self.output.glob("runs/*/documents/*/content.md"))
        final.unlink()
        result = await run_batch(self.args("--finalize-only"), self.backend)
        self.assertEqual(len(result), 1)
        self.assertEqual(self.calls, 1)
        self.assertTrue(final.is_file())

    async def test_multiframe_tiff_has_single_full_range_task(self):
        from PIL import Image
        (self.source / "a.png").unlink()
        frames = [Image.new("RGB", (2, 2), color) for color in ("red", "blue")]
        frames[0].save(self.source / "pages.tiff", save_all=True, append_images=frames[1:])
        async def tiff_backend(_payload):
            self.calls += 1
            data = good_response()
            data["result"]["layoutParsingResults"] *= 2
            data["result"]["pageCount"] = 2
            return data
        result = await run_batch(self.args(), tiff_backend)
        self.assertEqual(result[0]["done_pages"], 2)
        with self.database() as conn:
            task = conn.execute("SELECT start_page,end_page,num_pages FROM tasks").fetchone()
            self.assertEqual(tuple(task), (0, 2, 2))
        self.assertEqual(self.calls, 1)

    async def test_pdf_chunks_and_same_stem_image_do_not_collide(self):
        from pypdf import PdfReader, PdfWriter
        writer = PdfWriter()
        for _ in range(3):
            writer.add_blank_page(width=72, height=72)
        with (self.source / "a.pdf").open("wb") as stream:
            writer.write(stream)
        async def pdf_backend(payload):
            self.calls += 1
            count = len(PdfReader(payload["file"]).pages) if payload["fileType"] == 0 else 1
            data = good_response()
            data["result"]["layoutParsingResults"] *= count
            data["result"]["pageCount"] = count
            return data
        result = await run_batch(self.args("--chunk-pages", "2"), pdf_backend)
        self.assertEqual(self.calls, 3)
        self.assertEqual(result[0]["done_pages"], 4)
        self.assertEqual(len(list(self.output.glob("runs/*/documents/*/content.md"))), 2)
        self.assertEqual(len(list(self.output.glob("runs/*/chunks/*/*/content.md"))), 3)

    async def test_real_http_fake_backend(self):
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{}')
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.assertTrue(Path(payload["file"]).is_file())
                owner.calls += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(good_response()).encode())
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            await run_batch(self.args("--server-url", f"http://127.0.0.1:{server.server_port}"))
            self.assertEqual(self.calls, 1)
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
