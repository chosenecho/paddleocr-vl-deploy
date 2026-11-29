"""HTTP contract checks with a fake pool; no PaddleOCR or GPU is imported."""
import asyncio
import base64
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
HAS_HTTP = all(importlib.util.find_spec(name) for name in ("fastapi", "httpx"))
if HAS_HTTP:
    import server_pool as gateway
    from fastapi.testclient import TestClient
    from input_files import InputLimitError
    from worker_pool import QueueFull


class FakePool:
    def __init__(self, error=None, ready=True):
        self.error = error
        self.ready = ready
        self.calls = []

    def snapshot(self):
        return {"ready": self.ready, "queued": 0, "running": 0}

    async def submit(self, fn, payload):
        self.calls.append(payload)
        if self.error:
            raise self.error
        return {"logId": payload["logId"], "errorCode": 0,
                "result": {"pageCount": 1, "layoutParsingResults": []}}


@unittest.skipUnless(HAS_HTTP, "Install gateway HTTP dependencies to exercise HTTP contracts")
class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.pool = FakePool()
        self.pool_patch = patch.object(gateway, "_pool", self.pool)
        self.pool_patch.start()
        self.addCleanup(self.pool_patch.stop)
        self.client = TestClient(gateway.app)
        self.addCleanup(self.client.close)

    def test_health_live_status_do_not_start_gpu(self):
        self.assertEqual(self.client.get("/live").status_code, 200)
        self.assertTrue(self.client.get("/status").json()["ready"])

    def test_request_requires_exactly_one_source(self):
        for payload in ({}, {"file": "x", "files": ["y"]}, {"files": [""]}):
            self.assertEqual(self.client.post("/layout-parsing", json=payload).status_code, 422)
        self.assertFalse(self.pool.calls)

    def test_parameter_relationships_and_finite_values(self):
        for options in ({"fileType": 2}, {"minPixels": 9, "maxPixels": 4},
                        {"temperature": -1}, {"repetitionPenalty": 0}, {"topP": 2}):
            response = self.client.post("/layout-parsing", json={"file": "x", **options})
            self.assertEqual(response.status_code, 422, options)
        with self.assertRaises(ValueError):
            gateway.LayoutParsingRequest(file="x", temperature=float("inf"))

    def test_success_preserves_log_id_and_parameters(self):
        response = self.client.post("/layout-parsing", json={"file": "x", "logId": "trace", "temperature": 0.2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["logId"], "trace")
        self.assertEqual(self.pool.calls[0]["temperature"], 0.2)

    def test_busy_and_not_ready_responses(self):
        self.pool.error = QueueFull("queue full")
        response = self.client.post("/layout-parsing", json={"file": "x"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("Retry-After", response.headers)
        self.pool.ready = False
        self.assertEqual(self.client.post("/layout-parsing", json={"file": "x"}).status_code, 503)

    def test_broken_process_pool_returns_503(self):
        from concurrent.futures.process import BrokenProcessPool
        self.pool.error = BrokenProcessPool("worker exited")
        response = self.client.post("/layout-parsing", json={"file": "x"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("Retry-After", response.headers)

    def test_worker_input_limit_returns_413(self):
        self.pool.error = InputLimitError("too many pages")
        self.assertEqual(self.client.post("/layout-parsing", json={"file": "x"}).status_code, 413)

    def test_readiness_detects_backend_failure(self):
        class Backend:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def get(self, url):
                class Reply: status_code = 503
                return Reply()
        with patch.object(gateway.httpx, "AsyncClient", return_value=Backend()):
            self.assertEqual(self.client.get("/ready").status_code, 503)
            self.assertEqual(self.client.get("/health").status_code, 503)

    def test_worker_rejects_missing_pages_before_success(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "page.png"
            Image.new("RGB", (8, 8), "white").save(path)
            class Pipeline:
                def predict(self, *args, **kwargs): return iter(())
            with patch.object(gateway, "_worker_pipeline", Pipeline()):
                with self.assertLogs('ocr.gateway', level='INFO') as captured:
                    with self.assertRaisesRegex(RuntimeError, "expected 1"):
                        gateway._worker_predict({"file": str(path), "logId": "missing-pages"})
            events = [json.loads(record.getMessage()) for record in captured.records]
            self.assertEqual([event['event'] for event in events], ['ocr_started', 'ocr_failed'])
            self.assertEqual(events[-1]['logId'], 'missing-pages')
            self.assertEqual(events[-1]['workerPid'], gateway.os.getpid())
            self.assertEqual(events[-1]['errorType'], 'RuntimeError')
            self.assertGreaterEqual(events[-1]['executionSec'], 0)


@unittest.skipUnless(HAS_HTTP, "Install gateway HTTP dependencies")
class BodyLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_chunked_body_rejected_before_json_parser(self):
        called = False
        async def application(scope, receive, send):
            nonlocal called
            called = True
        messages = iter(({"type": "http.request", "body": b"123", "more_body": True},
                         {"type": "http.request", "body": b"456", "more_body": False}))
        async def receive(): return next(messages)
        sent = []
        async def send(message): sent.append(message)
        await gateway.RequestBodyLimit(application, 5)({"type": "http", "path": "/layout-parsing"}, receive, send)
        self.assertFalse(called)
        self.assertEqual(sent[0]["status"], 413)

    async def test_disconnect_cancels_queued_submission(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        class Pool:
            def snapshot(self): return {"ready": True}
            async def submit(self, *args):
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
        class Request:
            async def receive(self):
                await started.wait()
                return {"type": "http.disconnect"}
        with patch.object(gateway, "_pool", Pool()):
            with self.assertRaises(gateway.HTTPException) as caught:
                await gateway.layout_parsing(gateway.LayoutParsingRequest(file="x"), Request())
        self.assertEqual(caught.exception.status_code, 499)
        self.assertTrue(cancelled.is_set())
