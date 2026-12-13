import asyncio
from concurrent.futures import Future
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

from hypothesis import given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
from worker_pool import QueueFull, QueueTimeout, WorkerPool
from quality import process_page_quality


class TraceTests(unittest.TestCase):
    @given(st.uuids(), st.integers(0, 999), st.integers(1, 65535))
    def test_retry_events_correlate_without_content(self, token, page, pid):
        context = dict(logId=str(token), pageIndex=page, workerPid=pid)
        private = "Private handwritten material in the science book."
        retry = Mock(side_effect=[RuntimeError(private), (private, None, None)])
        with self.assertLogs("ocr.quality", "INFO") as logs:
            result = process_page_quality(("x" * 100, None, None), retry, page_image=object(),
                                          log_context={**context, "text": private})
        events = [json.loads(r.getMessage()) for r in logs.records]
        self.assertEqual([e["status"] for e in events[:-1]], ["error", "ok"])
        self.assertEqual([e["selected"] for e in events[:-1]], [False, True])
        self.assertEqual(events[-1]["selectedAttempt"], result["retryInfo"]["selectedAttempt"])
        for event in events:
            self.assertTrue(context.items() <= event.items())
            self.assertNotIn(private, json.dumps(event))

    @given(st.integers(1, 4), st.integers(1, 4), st.sampled_from(["cancel", "timeout", "normal"]))
    @settings(max_examples=14, deadline=None)
    def test_queue_and_worker_correlation(self, slots, queued, action):
        async def simulate():
            pool = WorkerPool(max_workers=slots, max_queued_requests=queued)
            pool._state = "ready"
            pool._loop = asyncio.get_running_loop()
            jobs = []

            def submit(fn, payload):
                future = Future()
                jobs.append((future, int(payload["logId"])))
                return future

            pool._executor = Mock(submit=submit)
            tasks = [asyncio.create_task(pool.submit(str, {"logId": str(i)})) for i in range(slots + queued)]
            await asyncio.sleep(0)
            self.assertEqual(len(jobs), slots)
            with self.assertRaises(QueueFull):
                await pool.submit(str, {})
            if action == "cancel":
                tasks[-1].cancel()
                tasks[0].cancel()
                await asyncio.sleep(0)
                self.assertEqual(len(jobs), slots)
            if action == "timeout":
                pool._expire(pool._queue[-1])
            for future, number in jobs:
                self.assertLessEqual(pool.snapshot()["running"], slots)
                future.set_result({"result": {"workerPid": 100 + number}})
                await asyncio.sleep(0)
            results = await asyncio.gather(*tasks, return_exceptions=True)
            self.assertEqual(len(jobs), len(tasks) - int(action != "normal"))
            if action == "timeout":
                self.assertIsInstance(results[-1], QueueTimeout)
            self.assertEqual((pool.snapshot()["running"], pool.snapshot()["queued"]), (0, 0))

        with self.assertLogs("ocr.pool", "INFO") as logs:
            asyncio.run(simulate())
        for record in logs.records:
            event = json.loads(record.getMessage())
            if event["event"] == "pool_request_complete":
                self.assertEqual(event["workerPid"], 100 + int(event["logId"]))
                self.assertGreaterEqual(min(event["executionSec"], event["queueSec"]), 0)
