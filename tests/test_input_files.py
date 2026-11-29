import base64
import io
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
from input_files import InputLimitError, InputLimits, prepare_inputs, _download
from PIL import Image
from pypdf import PdfWriter


class InputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tmp = self.root / "materialized"
        self.tmp.mkdir()
        self.png = self.root / "page.png"
        Image.new("RGB", (10, 20), "white").save(self.png)
        self.limits = InputLimits()

    def test_path_and_base64_have_expected_page_count(self):
        for value in (str(self.png), base64.b64encode(self.png.read_bytes()).decode(),
                      "data:image/png;base64," + base64.b64encode(self.png.read_bytes()).decode()):
            paths, pages = prepare_inputs([value], 1, self.tmp, self.limits)
            self.assertEqual(pages, 1)
            self.assertEqual(Path(paths[0]).suffix, ".png")

    def test_pdf_page_limit(self):
        pdf = self.root / "two.pdf"
        writer = PdfWriter()
        writer.add_blank_page(10, 10)
        writer.add_blank_page(10, 10)
        writer.write(pdf)
        self.assertEqual(prepare_inputs([str(pdf)], 0, self.tmp, self.limits)[1], 2)
        with self.assertRaises(InputLimitError):
            prepare_inputs([str(pdf)], 0, self.tmp, replace(self.limits, max_pages=1))

    def test_aggregate_page_limit(self):
        with self.assertRaises(InputLimitError):
            prepare_inputs([str(self.png)] * 2, 1, self.tmp, replace(self.limits, max_pages=1))

    def test_aggregate_bytes(self):
        with self.assertRaises(InputLimitError):
            prepare_inputs([str(self.png)] * 2, 1, self.tmp,
                           replace(self.limits, max_bytes=self.png.stat().st_size + 1))

    def test_base64_bytes_limit(self):
        with self.assertRaises(InputLimitError):
            prepare_inputs([base64.b64encode(self.png.read_bytes()).decode()], 1, self.tmp,
                           replace(self.limits, max_bytes=5))

    def test_pixel_limit(self):
        with self.assertRaises(InputLimitError):
            prepare_inputs([str(self.png)], 1, self.tmp, replace(self.limits, max_image_pixels=100))

    def test_invalid_and_mismatching_type(self):
        for value, file_type in (("not_existing_path", None), (str(self.png), 0), ("data:text/plain,abc", None)):
            with self.assertRaises(ValueError):
                prepare_inputs([value], file_type, self.tmp, self.limits)

    def test_maximum_file_count(self):
        with self.assertRaises(InputLimitError):
            prepare_inputs([str(self.png)] * 2, 1, self.tmp, replace(self.limits, max_files=1))

    def test_multiframe_image_counts_pages(self):
        path = self.root / "frames.tiff"
        Image.new("RGB", (5, 5)).save(path, save_all=True, append_images=[Image.new("RGB", (5, 5))])
        self.assertEqual(prepare_inputs([str(path)], 1, self.tmp, self.limits)[1], 2)

    def test_slow_trickling_body_obeys_deadline(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                try:
                    for _ in range(100):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        time.sleep(0.02)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
            def log_message(self, *args): pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            started = time.monotonic()
            with self.assertRaises(ValueError):
                _download(f"http://127.0.0.1:{server.server_port}/slow", self.tmp / "slow", 1000, .12)
            self.assertLess(time.monotonic() - started, .7)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_download_stream_without_length_is_bounded(self):
        payload = self.png.read_bytes()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                if self.path == "/fixed":
                    self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
            def log_message(self, *args): pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/image"
            self.assertEqual(prepare_inputs([url], 1, self.tmp, self.limits)[1], 1)
            fixed = f"http://127.0.0.1:{server.server_port}/fixed"
            self.assertEqual(prepare_inputs([fixed], 1, self.tmp, self.limits)[1], 1)
            with self.assertRaises(InputLimitError):
                prepare_inputs([url], 1, self.tmp, replace(self.limits, max_bytes=10))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
