"""Dependency-free page quality policy with a single, shared retry budget.

The retry adapter receives Paddle prediction keyword overrides and returns the
same ``(markdown_text, markdown_images, pruned_result)`` tuple as extraction.
Optional recovery errors are recorded; the initial extraction is never retried
or swallowed here. This module imports neither the OCR runtime nor the gateway.
"""

import re
import json
import logging

from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger('ocr.quality')

Candidate = Tuple[str, Optional[Dict[str, str]], Any]
_RE_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_RE_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_RE_HTML_TAG = re.compile(r"<[^>]+>")
_RE_TABLE_SEP = re.compile(r"^[\|\s:\-]+$")
_RE_CHAR_FLOOD = re.compile(r"([\w\u4e00-\u9fff])\1{34,}")
_RE_HAS_CONTENT = re.compile(r"[\w\u4e00-\u9fff]")
_RE_OPEN_FENCE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_RE_CLOSE_FENCE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})[ \t]*$")


def count_effective_chars(md_text: str) -> int:
    """Retain the gateway's meaningful-character heuristic (including punctuation)."""
    if not md_text:
        return 0
    text = _RE_HTML_COMMENT.sub("", md_text)
    text = _RE_MD_IMAGE.sub("", text)
    text = _RE_HTML_TAG.sub("", text)
    return len(re.sub(r"\s+", "", text))


def close_unclosed_code_blocks(md_text: str) -> Tuple[str, bool]:
    """Close an unmatched CommonMark backtick or tilde fence."""
    if not md_text:
        return md_text, False
    fence_char, fence_len = "", 0
    for line in md_text.splitlines():
        if not fence_char:
            match = _RE_OPEN_FENCE.match(line)
            if match:
                marker, info = match.groups()
                if marker[0] == "`" and "`" in info:
                    continue
                fence_char, fence_len = marker[0], len(marker)
        else:
            match = _RE_CLOSE_FENCE.match(line)
            if match:
                marker = match.group(1)
                if marker[0] == fence_char and len(marker) >= fence_len:
                    fence_char, fence_len = "", 0
    if not fence_char:
        return md_text, False
    sep = "" if md_text.endswith("\n") else "\n"
    return md_text + sep + fence_char * fence_len, True


def _has_period_loop(s: str, min_period: int = 3, max_period: int = 80,
                     min_repeats: int = 6) -> bool:
    n = len(s)
    if n < min_period * min_repeats:
        return False
    for period in range(min_period, min(max_period, n // min_repeats) + 1):
        previous, run = None, 0
        for index in range(0, n - period + 1, period):
            block = s[index:index + period]
            if block == previous:
                run += 1
                if run >= min_repeats - 1 and _RE_HAS_CONTENT.search(block):
                    if block * min_repeats in s[max(0, index - period * min_repeats):index + period * 2]:
                        return True
            else:
                previous, run = block, 1
    return False


def detect_repetition_hallucination(md_text: str) -> Optional[str]:
    """Detect the existing character, line and substring repetition patterns."""
    if not md_text or len(md_text) < 36:
        return None
    clean = _RE_HTML_TAG.sub(" ", _RE_MD_IMAGE.sub(" ", md_text))
    if _RE_CHAR_FLOOD.search(clean):
        return "char_flood"
    lines = [line.strip() for line in clean.splitlines() if line.strip()]
    previous, run, total = None, 0, 0
    counts = Counter()
    for line in lines:
        total += len(line)
        if _RE_TABLE_SEP.match(line):
            previous, run = None, 0
            continue
        if len(line) >= 10:
            if line == previous:
                run += 1
                if run >= 5:
                    return "consecutive_line_loop"
            else:
                previous, run = line, 1
        else:
            previous, run = None, 0
        if len(line) >= 20:
            counts[line] += 1
    if total and counts:
        top_line, top_count = counts.most_common(1)[0]
        if top_count >= 8 and len(top_line) * top_count / total >= 0.35:
            return "line_dominance_loop"
    for line in lines:
        if len(line) >= 36 and not _RE_TABLE_SEP.match(line) and _has_period_loop(line):
            return "substring_loop"
    tail = re.sub(r"\s+", " ", clean[-2000:]).strip()
    if len(tail) >= 36 and _has_period_loop(tail):
        return "tail_substring_loop"
    return None


def has_visual_content(img: Any) -> bool:
    """Duck-typed image heuristic; preserve the existing numpy-compatible contract."""
    if img is None or not hasattr(img, "shape"):
        return False
    try:
        sub = img[::4, ::4]
        if sub.size == 0:
            return False
        gray = sub.mean(axis=2) if sub.ndim == 3 else sub
        return float((gray < 245).mean()) >= 0.005 and float(gray.std()) >= 5.0
    except Exception:
        return True


@dataclass(frozen=True)
class QualityOptions:
    auto_close_code_blocks: bool = True
    auto_detect_low_text: bool = True
    auto_retry_low_text: bool = True
    low_text_threshold: int = 30
    auto_retry_repetition: Optional[bool] = None
    default_auto_retry_repetition: bool = True
    repetition_penalty: Optional[float] = None
    retry_budget: int = 2

    def __post_init__(self):
        if self.retry_budget < 0 or self.low_text_threshold < 0:
            raise ValueError("retry_budget and low_text_threshold must be nonnegative")


def _assessment(candidate: Candidate, threshold: int) -> Dict[str, Any]:
    text, images, _ = candidate
    effective = count_effective_chars(text)
    return {"effectiveChars": effective, "chars": len(text),
            "hallucination": detect_repetition_hallucination(text),
            "lowText": effective < threshold, "hasImages": bool(images)}


def process_page_quality(
    initial: Candidate,
    retry: Optional[Callable[[Dict[str, Any]], Optional[Candidate]]] = None,
    *,
    page_image: Any = None,
    predict_kwargs: Optional[Dict[str, Any]] = None,
    options: Optional[QualityOptions] = None,
    log_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return gateway page fields plus diagnostic ``qualityDetails``.

    Every callback invocation consumes one extra-inference slot, including empty
    outputs and exceptions. Repetition recovery has priority; if it produces a
    clean but short candidate, remaining slots can recover layout. An explicit
    caller repetition penalty disables automatic repetition retries unless
    ``auto_retry_repetition`` explicitly enables them. Missing images never
    establish that a page is blank. Blank classification is a heuristic, not an
    independent OCR guarantee. Input candidate payloads are passed through intact.
    """
    opts = options or QualityOptions()
    kwargs = dict(predict_kwargs or {})
    threshold = opts.low_text_threshold
    original = _assessment(initial, threshold)
    selected, state = initial, original
    selected_attempt, selection_reason = 0, "initial_result"
    attempts = []
    visual = has_visual_content(page_image)
    known_image = page_image is not None and hasattr(page_image, "shape")
    base_rp = opts.repetition_penalty
    if base_rp is None:
        base_rp = kwargs.get("repetition_penalty")
    auto_rep = opts.auto_retry_repetition
    if auto_rep is None:
        auto_rep = opts.default_auto_retry_repetition and base_rp is None
    rep_base = float(base_rp or 1.0)
    plans = {
        "repetition": [
            {"repetition_penalty": round(max(rep_base + 0.15, 1.15), 2),
             "temperature": 0.1, "top_p": 0.9},
            {"repetition_penalty": round(max(rep_base + 0.30, 1.30), 2),
             "temperature": 0.25, "top_p": 0.9},
        ],
        "lowText": [
            {"layout_threshold": 0.25, "use_ocr_for_image_block": True,
             "repetition_penalty": max(float(base_rp or 1.0), 1.05)},
            {"use_layout_detection": False, "repetition_penalty": max(float(base_rp or 1.0), 1.15),
             "temperature": 0.1, "top_p": 0.9},
        ],
    }
    used = {"repetition": 0, "lowText": 0}
    low_seen = opts.auto_detect_low_text and original["lowText"]
    while retry is not None and page_image is not None and len(attempts) < opts.retry_budget:
        if state["hallucination"] and auto_rep and used["repetition"] < 2:
            kind = "repetition"
        elif (opts.auto_detect_low_text and opts.auto_retry_low_text and state["lowText"]
              and kwargs.get("use_layout_detection") is not False and visual and used["lowText"] < 2):
            kind = "lowText"
            low_seen = True
        else:
            break
        overrides = plans[kind][used[kind]]
        used[kind] += 1
        record = {"attempt": len(attempts) + 1, "reason": kind,
                  "params": dict(overrides), "overrides": dict(overrides), "selected": False}
        attempts.append(record)
        try:
            candidate = retry(dict(overrides))
            if candidate is None:
                record.update(status="empty", error="No candidate returned")
                continue
            if (not isinstance(candidate, tuple) or len(candidate) != 3
                    or not isinstance(candidate[0], str)):
                raise ValueError("retry must return a (text, images, pruned) tuple or None")
            candidate_state = _assessment(candidate, threshold)
            record.update(candidate_state, status="ok")
        except Exception as exc:
            record.update(status="error", error=f"{type(exc).__name__}: {exc}")
            continue
        # Never replace existing useful content with an empty extraction.
        nonempty = candidate_state["effectiveChars"] > 0 or candidate_state["hasImages"]
        better, reason = False, "candidate_not_better"
        if nonempty:
            if state["hallucination"]:
                if candidate_state["hallucination"] is None:
                    better, reason = True, "repetition_resolved"
                elif candidate[0] and len(candidate[0]) < len(selected[0]):
                    better, reason = True, "shorter_repetition_result"
            elif candidate_state["hallucination"] is None:
                gain = candidate_state["effectiveChars"] - state["effectiveChars"]
                if gain > 0 and (not candidate_state["lowText"] or gain >= 10):
                    better, reason = True, "more_effective_text"
        record["selectionReason"] = reason
        if better:
            selected, state = candidate, candidate_state
            selected_attempt, selection_reason = record["attempt"], reason
            low_seen = low_seen or (opts.auto_detect_low_text and state["lowText"])
    text, images, pruned = selected
    closed = False
    if opts.auto_close_code_blocks:
        text, closed = close_unclosed_code_blocks(text)
    final = _assessment((text, images, pruned), threshold)
    blank = (known_image and not visual and final["effectiveChars"] == 0
             and not final["hasImages"])
    flags = []
    if final["hallucination"]:
        flags.append("REPETITION_HALLUCINATION")
    elif original["hallucination"] and selected_attempt:
        flags.append("REPETITION_HALLUCINATION_RETRIED")
    if blank:
        flags.append("BLANK_PAGE")
    elif opts.auto_detect_low_text and final["lowText"]:
        flags.append("LOW_TEXT_PAGE")
    elif opts.auto_detect_low_text and low_seen and selected_attempt:
        flags.append("LOW_TEXT_PAGE_RECOVERED")
    if closed:
        flags.append("CODE_BLOCK_AUTO_CLOSED")
    for attempt in attempts:
        attempt["selected"] = attempt["attempt"] == selected_attempt
    context = {key: value for key, value in (log_context or {}).items()
               if key in ('logId', 'workerPid', 'pageIndex')}
    for attempt in attempts:
        logger.info(json.dumps({**context, **attempt, 'event': 'quality_retry'}))
    if attempts:
        logger.info(json.dumps({**context, 'event': 'quality_selection',
                                'selectedAttempt': selected_attempt,
                                'selectionReason': selection_reason,
                                'original': original, 'final': final, 'qualityFlags': flags}))
    retry_info = None
    if attempts:
        retry_info = {
            "reason": ("repetition_hallucination:" + original["hallucination"]
                       if original["hallucination"] else "low_text_page"),
            "resolved": final["hallucination"] is None,
            "recovered": not final["lowText"] and final["hallucination"] is None,
            "effectiveChars": final["effectiveChars"], "attempts": attempts,
            "budget": opts.retry_budget, "used": len(attempts),
            "selectedAttempt": selected_attempt, "selectionReason": selection_reason,
        }
    return {"markdown": {"text": text, "images": images}, "prunedResult": pruned,
            "effectiveChars": final["effectiveChars"], "qualityFlags": flags,
            "retryInfo": retry_info,
            "qualityDetails": {"original": original, "final": final,
                               "blank": blank, "visualContent": visual if known_image else None,
                               "selectedAttempt": selected_attempt,
                               "selectionReason": selection_reason}}
