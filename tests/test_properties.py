"""Generated regressions for the public gateway and its inference adapter."""
import asyncio
import base64
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import given, settings, strategies as st
from PIL import Image
from pydantic import ValidationError
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
import bench_test
import server_pool as gateway
from quality import QualityOptions, close_unclosed_code_blocks, process_page_quality
from input_files import prepare_inputs, InputLimits, InputLimitError


class GatewayProperties(unittest.TestCase):
    @given(st.floats(allow_nan=False, allow_infinity=True))
    def test_sampling_ranges(self, value):
        for field, valid in (("temperature", value >= 0), ("topP", 0 <= value <= 1),
                             ("repetitionPenalty", value > 0)):
            args = {"file": "x", field: value}
            if valid and abs(value) != float("inf"):
                gateway.LayoutParsingRequest(**args)
            else:
                with self.assertRaises(ValidationError):
                    gateway.LayoutParsingRequest(**args)

    @given(st.text(alphabet="\n~`xyz 数学", max_size=120))
    def test_fences_close_once(self, text):
        result, _ = close_unclosed_code_blocks(text)
        self.assertEqual(close_unclosed_code_blocks(result), (result, False))

    @given(st.integers(0, 6), st.lists(st.sampled_from(["error", "empty", "pass", "repeat"]), min_size=4, max_size=4))
    def test_shared_retry_budget(self, budget, outcomes):
        calls = []
        initial = ("X" * 100, {"imgs/a.png": "data"}, {"source": 0})

        def retry(params):
            calls.append(params)
            outcome = outcomes[len(calls) - 1]
            if outcome == "error":
                raise ValueError("injected")
            if outcome == "empty":
                return "", None, None
            return initial if outcome == "repeat" else ("A complete and accurate engineering result.", None, {})

        result = process_page_quality(initial, retry, page_image=object(),
                                      options=QualityOptions(retry_budget=budget))
        attempts = (result["retryInfo"] or {}).get("attempts", [])
        self.assertLessEqual(len(calls), budget)
        self.assertEqual(len(calls), len(attempts))
        self.assertLessEqual(sum(r["selected"] for r in attempts), 1)
        if "pass" not in outcomes[:len(calls)]:
            self.assertEqual(result["markdown"]["images"], initial[1])
            self.assertEqual(result["markdown"]["text"], initial[0])

    @settings(max_examples=15, deadline=None)
    @given(st.integers(1, 6), st.integers(1, 6), st.booleans())
    def test_input_batch_and_identity(self, n, limit, compact):
        buf = io.BytesIO()
        Image.new("RGB", (16, 20), "white").save(buf, "PNG")
        files = [base64.b64encode(buf.getvalue()).decode()] * n
        with tempfile.TemporaryDirectory() as tmp:
            if n > limit:
                with self.assertRaises(InputLimitError):
                    prepare_inputs(files, 1, Path(tmp), InputLimits(max_pages=limit))
            else:
                self.assertEqual(prepare_inputs(files, 1, Path(tmp), InputLimits(max_pages=limit))[1], n)
        box = {"score": .56, "coordinate": [[1, 2], [8, 2], [8, 9], [1, 9]]}
        raw = {"layout_det_res": {"boxes": [box]}}
        page = SimpleNamespace(markdown={"markdown_texts": "Hello world"}, json={"res": raw})
        model = SimpleNamespace(predict=lambda paths, **kw: iter([page] * len(paths)))
        with patch.object(gateway, "_worker_pipeline", model):
            reply = gateway._worker_predict({"files": files, "logId": "id", "compactPrunedResult": compact})
        self.assertEqual(reply["logId"], "id")
        result = reply["result"]
        self.assertEqual(result["modelIdentity"]["pipeline"], "v1.8")
        self.assertEqual([p["pageIndex"] for p in result["layoutParsingResults"]], list(range(n)))
        info = result["layoutParsingResults"][0]["prunedResult"]
        self.assertEqual(info["lowConfCount"] if compact else info, 1 if compact else raw)

    @given(st.integers(1, 10), st.integers(-1, 1), st.integers(-1, 1))
    def test_benchmark_counts_only_complete_responses(self, n, extra, declared):
        pages = [{"pageIndex": i, "qualityFlags": ["LOW_TEXT_PAGE"],
                  "retryInfo": {"attempts": [{}]}} for i in range(n + extra)]

        class Response:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def json(self):
                return {"errorCode": 0, "result": {"pageCount": n + declared, "layoutParsingResults": pages}}

        client = SimpleNamespace(post=lambda *a, **kw: Response())
        result = asyncio.run(bench_test.run_stage(client, "local", [({}, n)], 1))
        good = n if not (extra or declared) else 0
        for key in ("actual_pages", "quality_retry_attempts", "flagged_pages"):
            self.assertEqual(result[key], good)

    def test_v18_deployment_contract(self):
        config = yaml.safe_load((ROOT / "deploy/compose.yml").read_text())["services"]
        env = config["gateway"]["environment"]
        cmd = config["vlm"]["command"]
        self.assertEqual(cmd[cmd.index("--backend") + 1] + "-server", gateway.VLM_BACKEND)
        self.assertEqual(cmd[1], "PaddleOCR-VL-" + gateway.PIPELINE_VERSION[1:] + "-0.9B")
        self.assertEqual(config["gateway"]["depends_on"]["vlm"]["condition"], "service_healthy")
        self.assertEqual(cmd[1], gateway.VLM_MODEL_NAME)
        self.assertEqual(config["gateway"]["image"], "ghcr.io/chosenecho/paddleocr-vl-deploy:${OCR_TAG:-1.8}")
        self.assertTrue(config["gateway"]["ports"][0].startswith("127.0.0.1:"))
        for service in config.values():
            cache = service["environment"]["PADDLE_PDX_CACHE_HOME"]
            self.assertTrue(any(cache.startswith(v.split(":")[1]) for v in service["volumes"]))
        with patch.dict(sys.modules, {"paddleocr": SimpleNamespace(PaddleOCRVL=dict)}), \
                patch.object(gateway, "_worker_pipeline", None):
            gateway._worker_init(dict(vlm_server_url=env["VLM_SERVER_URL"], vl_rec_max_concurrency=16,
                                      use_doc_orientation=False, use_doc_unwarping=False,
                                      use_chart_recognition=False, use_seal_recognition=False))
            self.assertEqual(gateway._worker_pipeline["pipeline_version"], "v1.8")
            self.assertFalse(gateway._worker_pipeline["use_doc_unwarping"])
