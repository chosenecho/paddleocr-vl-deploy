"""Core page-level quality guardrail tests."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))

from quality import (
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


GOOD = "A useful result with varied words, digits 123 and enough text to pass."
LOOP = "a" * 100


class QualityTests(unittest.TestCase):
    def test_effective_chars_and_code_fence_closure(self):
        self.assertEqual(count_effective_chars("<!-- x --> ![alt](x.png) <b>中文 12</b>\n"), 4)
        closed, changed = close_unclosed_code_blocks("```python\nx = 1")
        self.assertTrue(changed)
        self.assertTrue(closed.endswith("\n```"))
        self.assertEqual(close_unclosed_code_blocks("```\na\n```"), ("```\na\n```", False))

    def test_repetition_detection_and_table_non_false_positive(self):
        self.assertEqual(detect_repetition_hallucination(LOOP), "char_flood")
        self.assertEqual(detect_repetition_hallucination(("repeated long line here\n") * 5), "consecutive_line_loop")
        self.assertEqual(detect_repetition_hallucination("abcdef" * 10), "substring_loop")
        self.assertIsNone(detect_repetition_hallucination(GOOD))
        self.assertIsNone(detect_repetition_hallucination("| --- | :---: |\n" * 8))

    def test_retry_selection_and_blank_page_skip(self):
        # Blank page does not trigger retries
        blank_retry = Retry()
        blank_page = process_page_quality(("", None, None), blank_retry, page_image=FakeImage(False))
        self.assertEqual(blank_page["qualityFlags"], ["BLANK_PAGE"])
        self.assertEqual(blank_retry.calls, [])

        # Empty retry candidate never erases existing result
        empty_retry = Retry(("", None, None), ("", None, None))
        kept = process_page_quality((LOOP, None, None), empty_retry, page_image=FakeImage(True))
        self.assertEqual(kept["markdown"]["text"], LOOP)
        self.assertEqual(kept["qualityFlags"], ["REPETITION_HALLUCINATION"])

        # Repetition recovery -> valid text replaces hallucination
        good_retry = Retry(RuntimeError("transient"), (GOOD, None, None))
        recovered = process_page_quality((LOOP, None, None), good_retry, page_image=FakeImage(True))
        self.assertEqual(recovered["markdown"]["text"], GOOD)
        self.assertEqual(recovered["qualityFlags"], ["REPETITION_HALLUCINATION_RETRIED"])

        # Explicit caller repetitionPenalty disables auto repetition retry by default
        explicit_retry = Retry()
        process_page_quality((LOOP, None, None), explicit_retry, page_image=FakeImage(True),
                             options=QualityOptions(repetition_penalty=1.2))
        self.assertEqual(explicit_retry.calls, [])


if __name__ == "__main__":
    unittest.main()
