"""Quality policy tests exercise the public seam without PaddleOCR or numpy."""

import unittest
import json

from deploy.quality import (
    QualityOptions,
    close_unclosed_code_blocks,
    count_effective_chars,
    detect_repetition_hallucination,
    has_visual_content,
    process_page_quality,
)


class FakeImage:
    shape = (100, 100)
    ndim = 2
    size = 10000

    def __init__(self, visual=True):
        self.visual = visual

    def __getitem__(self, key):
        return self

    def __lt__(self, other):
        return self

    def mean(self):
        return 0.2 if self.visual else 0.0

    def std(self):
        return 20 if self.visual else 0


class Retry:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, overrides):
        self.calls.append(overrides)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def candidate(text, images=None, pruned=None):
    return text, images, pruned


GOOD = "A useful result with varied words, digits 123 and enough text to pass."
LOOP = "a" * 100


class QualityHelpersTest(unittest.TestCase):
    def test_count_ignores_comments_tags_images_and_whitespace(self):
        self.assertEqual(count_effective_chars("<!-- x --> ![alt](x.png) <b>中文 12</b>\n"), 4)
        self.assertEqual(count_effective_chars(""), 0)

    def test_fence_matching(self):
        for text in ("```python\nx = 1", "~~~~\ncontent\n~~~"):
            closed, changed = close_unclosed_code_blocks(text)
            self.assertTrue(changed)
            self.assertEqual(close_unclosed_code_blocks(closed), (closed, False))
        for text in ("```\na\n```", "```bad`info\nx", "    ```\nx", ""):
            self.assertEqual(close_unclosed_code_blocks(text), (text, False))

    def test_repetition_patterns(self):
        self.assertEqual(detect_repetition_hallucination(LOOP), "char_flood")
        self.assertEqual(detect_repetition_hallucination(("repeated long line here\n") * 5),
                         "consecutive_line_loop")
        self.assertEqual(detect_repetition_hallucination("abcdef" * 10), "substring_loop")
        self.assertIsNone(detect_repetition_hallucination(GOOD))
        self.assertIsNone(detect_repetition_hallucination("| --- | :---: |\n" * 8))
        self.assertIsNone(detect_repetition_hallucination("![alt](" + LOOP + ")"))

    def test_image_heuristic(self):
        self.assertTrue(has_visual_content(FakeImage()))
        self.assertFalse(has_visual_content(FakeImage(False)))
        self.assertFalse(has_visual_content(None))
        self.assertFalse(has_visual_content(object()))

    def test_broken_image_is_conservatively_nonblank(self):
        class Broken:
            shape = (10, 10)
        self.assertTrue(has_visual_content(Broken()))


class PageQualityTest(unittest.TestCase):
    def test_retry_logs_reason_failures_and_final_selection_without_text(self):
        retry = Retry(RuntimeError('temporary failure'), candidate(GOOD))
        with self.assertLogs('ocr.quality', level='INFO') as captured:
            page = self.run_page(LOOP, retry, log_context={'logId': 'task', 'workerPid': 123, 'pageIndex': 2})
        events = [json.loads(record.getMessage()) for record in captured.records]
        attempts = [e for e in events if e['event'] == 'quality_retry']
        self.assertEqual([e['status'] for e in attempts], ['error', 'ok'])
        self.assertEqual([e['reason'] for e in attempts], ['repetition', 'repetition'])
        self.assertEqual([e['selected'] for e in attempts], [False, True])
        self.assertEqual(events[-1]['selectedAttempt'], page['qualityDetails']['selectedAttempt'])
        self.assertEqual(events[-1]['selectionReason'], 'repetition_resolved')
        for event in events:
            self.assertEqual((event['logId'], event['workerPid'], event['pageIndex']), ('task', 123, 2))
            self.assertNotIn(GOOD, json.dumps(event))

    def run_page(self, text, retry=None, **kwargs):
        kwargs.setdefault("page_image", FakeImage())
        return process_page_quality(candidate(text), retry, **kwargs)

    def test_good_page_passes_through(self):
        images, pruned = {"x": "encoded"}, {"block": 1}
        retry = Retry()
        page = process_page_quality(candidate(GOOD, images, pruned), retry, page_image=FakeImage())
        self.assertEqual(page["qualityFlags"], [])
        self.assertIs(page["markdown"]["images"], images)
        self.assertIs(page["prunedResult"], pruned)
        self.assertIsNone(page["retryInfo"])
        self.assertEqual(retry.calls, [])

    def test_default_shared_budget_spans_both_recovery_types(self):
        retry = Retry(candidate("short"), candidate(GOOD), candidate("extra"))
        page = self.run_page(LOOP, retry)
        self.assertEqual(len(retry.calls), 2)
        self.assertIn("repetition_penalty", retry.calls[0])
        self.assertIn("layout_threshold", retry.calls[1])
        self.assertEqual(page["markdown"]["text"], GOOD)
        self.assertEqual(page["qualityFlags"], ["REPETITION_HALLUCINATION_RETRIED", "LOW_TEXT_PAGE_RECOVERED"])
        self.assertEqual([item["reason"] for item in page["retryInfo"]["attempts"]],
                         ["repetition", "lowText"])
        self.assertEqual(page["retryInfo"]["selectedAttempt"], 2)
        self.assertEqual(page["qualityDetails"]["original"]["hallucination"], "char_flood")

    def test_repetition_consumes_budget_before_low_text(self):
        retry = Retry(candidate("b" * 80), candidate("tiny"), candidate(GOOD))
        page = self.run_page(LOOP, retry)
        self.assertEqual(len(retry.calls), 2)
        self.assertEqual(page["markdown"]["text"], "tiny")
        self.assertEqual(page["qualityFlags"], ["REPETITION_HALLUCINATION_RETRIED", "LOW_TEXT_PAGE"])
        self.assertNotIn("layout_threshold", retry.calls[1])

    def test_failed_optional_retries_retain_initial_payload(self):
        images, pruned = {"original": "image"}, {"original": "result"}
        retry = Retry(RuntimeError("backend down"), None)
        page = process_page_quality(candidate("short", images, pruned), retry, page_image=FakeImage())
        self.assertEqual(page["markdown"]["text"], "short")
        self.assertIs(page["markdown"]["images"], images)
        self.assertIs(page["prunedResult"], pruned)
        self.assertEqual([a["status"] for a in page["retryInfo"]["attempts"]], ["error", "empty"])
        self.assertIn("RuntimeError: backend down", page["retryInfo"]["attempts"][0]["error"])
        self.assertEqual(page["retryInfo"]["used"], 2)
        self.assertEqual(page["retryInfo"]["selectedAttempt"], 0)

    def test_empty_candidate_never_erases_existing_result(self):
        retry = Retry(candidate(""), candidate(""))
        page = self.run_page(LOOP, retry)
        self.assertEqual(page["markdown"]["text"], LOOP)
        self.assertEqual(page["qualityFlags"], ["REPETITION_HALLUCINATION"])

    def test_low_text_rejects_long_hallucinating_candidate(self):
        retry = Retry(candidate(LOOP), candidate("123456789012345"))
        page = self.run_page("short", retry)
        self.assertEqual(page["markdown"]["text"], "123456789012345")
        self.assertEqual(page["qualityFlags"], ["LOW_TEXT_PAGE"])
        self.assertIsNone(page["qualityDetails"]["final"]["hallucination"])

    def test_small_low_text_gain_retains_original(self):
        page = self.run_page("short", Retry(candidate("shorter"), candidate("tiny")))
        self.assertEqual(page["markdown"]["text"], "short")

    def test_explicit_caller_penalty_preserves_default_no_repetition_retry(self):
        for kwargs in ({"options": QualityOptions(repetition_penalty=1.2)},
                       {"predict_kwargs": {"repetition_penalty": 1.2}}):
            retry = Retry()
            page = self.run_page(LOOP, retry, **kwargs)
            self.assertEqual(retry.calls, [])
            self.assertIn("REPETITION_HALLUCINATION", page["qualityFlags"])

    def test_explicit_auto_retry_overrides_caller_penalty(self):
        retry = Retry(candidate(GOOD))
        page = self.run_page(LOOP, retry,
                             options=QualityOptions(repetition_penalty=1.2, auto_retry_repetition=True))
        self.assertEqual(retry.calls[0]["repetition_penalty"], 1.35)
        self.assertEqual(page["markdown"]["text"], GOOD)

    def test_explicit_disabled_repetition_retry(self):
        retry = Retry()
        self.run_page(LOOP, retry, options=QualityOptions(auto_retry_repetition=False))
        self.assertEqual(retry.calls, [])

    def test_known_blank_page_has_separate_flag_and_no_retries(self):
        retry = Retry()
        page = self.run_page("", retry, page_image=FakeImage(False))
        self.assertEqual(page["qualityFlags"], ["BLANK_PAGE"])
        self.assertTrue(page["qualityDetails"]["blank"])
        self.assertEqual(retry.calls, [])

    def test_missing_image_remains_unknown_low_text(self):
        page = self.run_page("", Retry(), page_image=None)
        self.assertEqual(page["qualityFlags"], ["LOW_TEXT_PAGE"])
        self.assertIsNone(page["qualityDetails"]["visualContent"])

    def test_image_only_page_is_not_marked_blank(self):
        page = process_page_quality(candidate("", {"image": "data"}), page_image=FakeImage(False))
        self.assertEqual(page["qualityFlags"], ["LOW_TEXT_PAGE"])

    def test_layout_disabled_prevents_low_text_retry(self):
        retry = Retry()
        self.run_page("short", retry, predict_kwargs={"use_layout_detection": False})
        self.assertEqual(retry.calls, [])

    def test_disabled_low_detection(self):
        page = self.run_page("short", Retry(), options=QualityOptions(auto_detect_low_text=False))
        self.assertEqual(page["qualityFlags"], [])

    def test_fence_closure_recomputes_effective_chars_and_final_flags(self):
        text = "```\nx"
        page = self.run_page(text, options=QualityOptions(low_text_threshold=6))
        self.assertEqual(page["effectiveChars"], count_effective_chars(page["markdown"]["text"]))
        self.assertEqual(page["effectiveChars"], 7)
        self.assertEqual(page["qualityFlags"], ["CODE_BLOCK_AUTO_CLOSED"])
        self.assertFalse(page["qualityDetails"]["final"]["lowText"])

    def test_zero_budget_and_larger_budget(self):
        retry = Retry()
        self.run_page(LOOP, retry, options=QualityOptions(retry_budget=0))
        self.assertEqual(retry.calls, [])
        retry = Retry(candidate("b" * 80), candidate("tiny"), None, candidate(GOOD))
        page = self.run_page(LOOP, retry, options=QualityOptions(retry_budget=4))
        self.assertEqual(len(retry.calls), 4)
        self.assertEqual(page["markdown"]["text"], GOOD)

    def test_malformed_retry_is_recorded(self):
        page = self.run_page("short", Retry("bad shape", candidate(GOOD)))
        self.assertEqual(page["retryInfo"]["attempts"][0]["status"], "error")
        self.assertEqual(page["markdown"]["text"], GOOD)

    def test_only_final_candidate_is_marked_selected(self):
        page = self.run_page(LOOP, Retry(candidate("b" * 80), candidate(GOOD)))
        self.assertEqual([a["selected"] for a in page["retryInfo"]["attempts"]], [False, True])

    def test_invalid_options_fail_early(self):
        with self.assertRaises(ValueError):
            QualityOptions(retry_budget=-1)
        with self.assertRaises(ValueError):
            QualityOptions(low_text_threshold=-1)


if __name__ == "__main__":
    unittest.main()
