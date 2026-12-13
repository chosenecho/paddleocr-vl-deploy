"""Gateway HTTP contract, input limit, and real spawn WorkerPool tests."""
from __future__ import annotations

import asyncio
import base64
import os
import sys
import tempfile
import unittest
from concurrent.futures.process import BrokenProcessPool
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))

import server_pool as gateway
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfWriter
from input_files import InputLimitError, InputLimits, prepare_inputs
from worker_pool import PoolUnavailable, QueueFull, WorkerPool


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
        return {
            "logId": payload["logId"],
            "errorCode": 0,
            "result": {"pageCount": 1, "layoutParsingResults": []},
        }


def _identity(x):
    return x


def _crash_worker():
    os._exit(1)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.pool = FakePool()
        self.pool_patch = patch.object(gateway, "_pool", self.pool)
        self.pool_patch.start()
        self.addCleanup(self.pool_patch.stop)
        self.client = TestClient(gateway.app)
        self.addCleanup(self.client.close)

    def test_health_live_and_status(self):
        self.assertEqual(self.client.get("/live").status_code, 200)
        self.assertTrue(self.client.get("/status").json()["ready"])

        class UnhealthyBackend:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def get(self, url):
                class Reply:
                    status_code = 503
                return Reply()

        with patch.object(gateway.httpx, "AsyncClient", return_value=UnhealthyBackend()):
            self.assertEqual(self.client.get("/health").status_code, 503)

    def test_readiness_requires_the_served_model(self):
        for model, status in [(gateway.VLM_MODEL_NAME, 200), ("other", 503), (None, 503)]:
            client = AsyncMock()
            client.__aenter__.return_value = client
            client.get.side_effect = [
                gateway.httpx.Response(200),
                gateway.httpx.Response(200, json={"data": [{"id": model}]}),
            ]
            with patch.object(gateway.httpx, "AsyncClient", return_value=client):
                self.assertEqual(self.client.get("/ready").status_code, status)

    def test_request_validation_and_parameter_passthrough(self):
        for payload in ({}, {"file": "x", "files": ["y"]}, {"files": [""]}):
            self.assertEqual(self.client.post("/layout-parsing", json=payload).status_code, 422)
        for bad in ({"fileType": 2}, {"minPixels": 9, "maxPixels": 4}, {"temperature": -1}, {"topP": 2}):
            self.assertEqual(self.client.post("/layout-parsing", json={"file": "x", **bad}).status_code, 422)
        resp = self.client.post(
            "/layout-parsing",
            json={"file": "x", "logId": "trace", "temperature": 0.2, "compactPrunedResult": True},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["logId"], "trace")
        self.assertTrue(self.pool.calls[0]["compactPrunedResult"])

    def test_error_status_mapping(self):
        self.pool.error = QueueFull("queue full")
        r503 = self.client.post("/layout-parsing", json={"file": "x"})
        self.assertEqual(r503.status_code, 503)
        self.assertIn("Retry-After", r503.headers)

        self.pool.error = InputLimitError("too many pages")
        self.assertEqual(self.client.post("/layout-parsing", json={"file": "x"}).status_code, 413)

        self.pool.ready = False
        self.assertEqual(self.client.post("/layout-parsing", json={"file": "x"}).status_code, 503)

    def test_compact_pruned_result_and_missing_pages_guard(self):
        compact = gateway._compact_pruned_result(
            {"doc_preprocessor_res": {"angle": 90}, "layout_det_res": {"boxes": [{"score": 0.9}, {"score": 0.4}]}}
        )
        self.assertEqual(compact["blockCount"], 2)
        self.assertEqual(compact["lowConfCount"], 1)
        self.assertEqual(compact["detectedAngle"], 90)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "page.png"
            Image.new("RGB", (8, 8), "white").save(path)

            class EmptyPipeline:
                def predict(self, *args, **kwargs):
                    return iter(())

            with patch.object(gateway, "_worker_pipeline", EmptyPipeline()):
                with self.assertRaisesRegex(RuntimeError, "expected 1"):
                    gateway._worker_predict({"file": str(path), "logId": "missing-pages"})


class InputPreflightTests(unittest.TestCase):
    def test_prepare_inputs_paths_base64_and_limits(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tmp = root / "mat"
            tmp.mkdir()
            png = root / "page.png"
            Image.new("RGB", (10, 20), "white").save(png)
            limits = InputLimits()

            b64 = base64.b64encode(png.read_bytes()).decode()
            for val in (str(png), b64, f"data:image/png;base64,{b64}"):
                paths, pages = prepare_inputs([val], 1, tmp, limits)
                self.assertEqual((pages, Path(paths[0]).suffix), (1, ".png"))

            pdf = root / "two.pdf"
            writer = PdfWriter()
            writer.add_blank_page(10, 10)
            writer.add_blank_page(10, 10)
            writer.write(pdf)
            self.assertEqual(prepare_inputs([str(pdf)], 0, tmp, limits)[1], 2)
            with self.assertRaises(InputLimitError):
                prepare_inputs([str(pdf)], 0, tmp, replace(limits, max_pages=1))
            with self.assertRaises(InputLimitError):
                prepare_inputs([str(png)], 1, tmp, replace(limits, max_image_pixels=100))
            with self.assertRaises(ValueError):
                prepare_inputs([str(png)], 0, tmp, limits)


class RealWorkerPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_drained_shutdown_reaps_spawn_workers(self):
        pool = WorkerPool(max_workers=2, startup_timeout_sec=15)
        await pool.start()
        workers = list(pool._executor._processes.values())
        self.assertTrue(await pool.close())
        self.assertEqual([p.exitcode for p in workers], [0, 0])
        self.assertTrue(await pool.close())

    async def test_real_spawn_executes_and_detects_worker_crash(self):
        failures = []
        pool = WorkerPool(max_workers=2, startup_timeout_sec=15, shutdown_grace_sec=2, on_broken=failures.append)
        try:
            await pool.start()
            self.assertEqual(len(pool.snapshot()["worker_pids"]), 2)
            self.assertEqual(await pool.submit(_identity, "ok"), "ok")
            with self.assertRaises((BrokenProcessPool, PoolUnavailable)):
                await pool.submit(_crash_worker)
            self.assertFalse(pool.ready)
            self.assertEqual(len(failures), 1)
        finally:
            await pool.close()


if __name__ == "__main__":
    unittest.main()
