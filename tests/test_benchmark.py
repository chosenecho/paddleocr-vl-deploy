import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
from bench_test import call_payload, run_stage


class Response:
    status = 200
    def __init__(self, pages, declared=None):
        self.pages, self.declared = pages, declared
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass
    async def json(self):
        return {"errorCode": 0, "result": {"layoutParsingResults": self.pages,
                "pageCount": len(self.pages) if self.declared is None else self.declared, "workerPid": 1}}


class Session:
    def __init__(self, responses): self.responses = iter(responses)
    def post(self, *args, **kwargs): return next(self.responses)


class BenchmarkTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_pages_do_not_inflate_throughput(self):
        session = Session([Response([{}]), Response([{}, {}])])
        result = await run_stage(session, "http://test", [({}, 2), ({}, 2)], 1)
        self.assertEqual(result["actual_pages"], 2)
        self.assertEqual(result["failed_requests"], 1)
        self.assertEqual(result["failure_rate"], 0.5)
        self.assertIsNotNone(result["p95_sec"])

    async def test_declared_page_count_must_match_records(self):
        with self.assertRaises(ValueError):
            await call_payload(Session([Response([{}], 3)]), "http://test", {}, 1)

    async def test_retries_and_quality_flags_are_measured(self):
        pages = [{"retryInfo": {"attempts": [{}, {}]}, "qualityFlags": ["LOW_TEXT_PAGE"]}, {}]
        result = await run_stage(Session([Response(pages)]), "http://test", [({}, 2)], 1)
        self.assertEqual(result["quality_retry_attempts"], 2)
        self.assertEqual(result["flagged_pages"], 1)
        self.assertEqual(result["actual_pages"], 2)
