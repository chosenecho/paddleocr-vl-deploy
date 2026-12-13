#!/usr/bin/env python3
"""Bounded multi-process PaddleOCR gateway with page-level quality recovery."""
from __future__ import annotations

import asyncio
import base64
import io
import hashlib
import json
import logging
import os
import signal
import tempfile
import time
import uuid
import warnings
from contextlib import asynccontextmanager
from concurrent.futures.process import BrokenProcessPool
from multiprocessing.util import Finalize
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from input_files import InputLimitError, InputLimits, prepare_inputs
from quality import QualityOptions, process_page_quality
from worker_pool import WorkerPool, QueueFull, QueueTimeout, PoolUnavailable

logger = logging.getLogger("ocr.gateway")
VLM_SERVER_URL = os.environ.get("VLM_SERVER_URL", "http://127.0.0.1:8118/v1")
PIPELINE_VERSION = "v1.8"
VLM_BACKEND = "vllm-server"
VLM_MODEL_NAME = "PaddleOCR-VL-1.8-0.9B"
VL_REC_MAX_CONCURRENCY = int(os.environ.get("VL_REC_MAX_CONCURRENCY", "16"))
OCR_WORKERS = int(os.environ.get("OCR_WORKERS", "1"))
USE_DOC_ORIENTATION = os.environ.get("USE_DOC_ORIENTATION", "false").lower() == "true"
USE_DOC_UNWARPING = os.environ.get("USE_DOC_UNWARPING", "false").lower() == "true"
USE_CHART_RECOGNITION = os.environ.get("USE_CHART_RECOGNITION", "false").lower() == "true"
USE_SEAL_RECOGNITION = os.environ.get("USE_SEAL_RECOGNITION", "false").lower() == "true"
AUTO_CLOSE_CODE_BLOCKS = os.environ.get("AUTO_CLOSE_CODE_BLOCKS", "true").lower() == "true"
AUTO_DETECT_LOW_TEXT = os.environ.get("AUTO_DETECT_LOW_TEXT", "true").lower() == "true"
AUTO_RETRY_LOW_TEXT = os.environ.get("AUTO_RETRY_LOW_TEXT", "true").lower() == "true"
LOW_TEXT_THRESHOLD = int(os.environ.get("LOW_TEXT_THRESHOLD", "30"))
AUTO_RETRY_REPETITION = os.environ.get("AUTO_RETRY_REPETITION", "true").lower() == "true"
RETRY_BUDGET = int(os.environ.get("OCR_RETRY_BUDGET_PER_PAGE", "2"))
INPUT_LIMITS = InputLimits(
    max_bytes=int(os.environ.get("OCR_MAX_REQUEST_BYTES", str(64 * 1024 * 1024))),
    max_files=int(os.environ.get("OCR_MAX_FILES", "16")),
    max_pages=int(os.environ.get("OCR_MAX_PAGES", "20")),
    max_image_pixels=int(os.environ.get("OCR_MAX_IMAGE_PIXELS", "40000000")),
    download_timeout_sec=float(os.environ.get("OCR_DOWNLOAD_TIMEOUT_SEC", "30")),
)
_worker_pipeline = None
_pool: Optional[WorkerPool] = None


def _model_identity():
    # Version the effective recognition policy, excluding throughput settings.
    policy = [USE_DOC_ORIENTATION, USE_DOC_UNWARPING, USE_CHART_RECOGNITION,
              USE_SEAL_RECOGNITION, AUTO_CLOSE_CODE_BLOCKS, AUTO_DETECT_LOW_TEXT,
              AUTO_RETRY_LOW_TEXT, LOW_TEXT_THRESHOLD, AUTO_RETRY_REPETITION, RETRY_BUDGET]
    return {
        "pipeline": PIPELINE_VERSION,
        "model": VLM_MODEL_NAME,
        "backend": VLM_BACKEND,
        "policy": hashlib.sha256(json.dumps(policy).encode()).hexdigest()[:16],
    }


def _worker_init(config: Dict[str, Any]):
    global _worker_pipeline
    logging.basicConfig(level=logging.INFO)
    warnings.filterwarnings("ignore")
    from paddleocr import PaddleOCRVL
    kwargs = {
        "pipeline_version": PIPELINE_VERSION,
        "vl_rec_backend": VLM_BACKEND,
        "vl_rec_api_model_name": VLM_MODEL_NAME,
        "vl_rec_server_url": config["vlm_server_url"],
        "vl_rec_max_concurrency": config["vl_rec_max_concurrency"],
        "use_queues": True,
        "use_doc_orientation_classify": config["use_doc_orientation"],
        "use_doc_unwarping": config["use_doc_unwarping"],
        "use_chart_recognition": config["use_chart_recognition"],
        "use_seal_recognition": config["use_seal_recognition"],
    }
    _worker_pipeline = PaddleOCRVL(**kwargs)
    # Spawn workers exit via multiprocessing, which runs its own finalizers.
    close = getattr(_worker_pipeline, "close", None)
    if callable(close):
        Finalize(None, close, exitpriority=10)


def _get_page_image(res: Any) -> Any:
    if hasattr(res, "get"):
        prep = res.get("doc_preprocessor_res")
        if prep is not None and hasattr(prep, "get"):
            image = prep.get("output_img")
            if image is not None and hasattr(image, "shape"):
                return image
    return None


def _compact_pruned_result(pruned: Any) -> Any:
    if not isinstance(pruned, dict):
        return pruned
    layout = pruned.get("layout_det_res")
    boxes = layout.get("boxes") if isinstance(layout, dict) else None
    if not isinstance(boxes, list):
        boxes = pruned.get("parsing_res_list") or []
    scores = [float(box["score"]) for box in boxes
              if isinstance(box, dict) and isinstance(box.get("score"), (int, float))]
    preproc = pruned.get("doc_preprocessor_res")
    angle = preproc.get("angle") if isinstance(preproc, dict) else pruned.get("angle")
    return {
        "blockCount": len(boxes),
        "avgLayoutScore": round(sum(scores) / len(scores), 4) if scores else None,
        "minLayoutScore": round(min(scores), 4) if scores else None,
        "lowConfCount": sum(1 for s in scores if s < 0.6),
        "detectedAngle": int(angle) if isinstance(angle, (int, float)) else None,
    }


def _extract_page_raw(
    res: Any,
    return_md_images: bool,
    return_pruned: bool,
    prettify_markdown: bool,
    show_formula_number: bool,
    compact_pruned: bool = False,
) -> Tuple[str, Optional[Dict[str, str]], Any]:
    md_text = ""
    md_images: Optional[Dict[str, str]] = None

    md_obj = None
    if hasattr(res, "_to_markdown"):
        try:
            md_obj = res._to_markdown(
                pretty=prettify_markdown,
                show_formula_number=show_formula_number,
            )
        except Exception:
            md_obj = getattr(res, "markdown", None)
    else:
        md_obj = getattr(res, "markdown", None)

    if isinstance(md_obj, dict):
        md_text = md_obj.get("markdown_texts", "") or md_obj.get("text", "")
        if return_md_images:
            imgs = md_obj.get("markdown_images") or md_obj.get("images") or {}
            md_images = {}
            for k, v in imgs.items():
                if isinstance(v, str):
                    md_images[k] = v
                else:
                    buf = io.BytesIO()
                    v.save(buf, format="PNG")
                    md_images[k] = base64.b64encode(buf.getvalue()).decode("ascii")

    pruned = None
    if return_pruned:
        json_obj = getattr(res, "json", None)
        if isinstance(json_obj, dict):
            pruned = json_obj.get("res", json_obj)
            if compact_pruned:
                pruned = _compact_pruned_result(pruned)

    return md_text, md_images, pruned


_API_TO_PREDICT_KWARGS = [
    ("useDocOrientationClassify", "use_doc_orientation_classify"),
    ("useDocUnwarping", "use_doc_unwarping"),
    ("useLayoutDetection", "use_layout_detection"),
    ("useChartRecognition", "use_chart_recognition"),
    ("useSealRecognition", "use_seal_recognition"),
    ("useOcrForImageBlock", "use_ocr_for_image_block"),
    ("layoutThreshold", "layout_threshold"),
    ("layoutNms", "layout_nms"),
    ("layoutUnclipRatio", "layout_unclip_ratio"),
    ("layoutMergeBboxesMode", "layout_merge_bboxes_mode"),
    ("layoutShapeMode", "layout_shape_mode"),
    ("promptLabel", "prompt_label"),
    ("formatBlockContent", "format_block_content"),
    ("repetitionPenalty", "repetition_penalty"),
    ("temperature", "temperature"),
    ("topP", "top_p"),
    ("minPixels", "min_pixels"),
    ("maxPixels", "max_pixels"),
    ("maxNewTokens", "max_new_tokens"),
    ("mergeLayoutBlocks", "merge_layout_blocks"),
    ("markdownIgnoreLabels", "markdown_ignore_labels"),
    ("vlmExtraArgs", "vlm_extra_args"),
]


def _predict_single_page_retry(
    page_img: Any,
    base_kwargs: Dict[str, Any],
    overrides: Dict[str, Any],
    return_md_images: bool,
    return_pruned: bool,
    prettify_markdown: bool,
    show_formula_number: bool,
    compact_pruned: bool = False,
) -> Optional[Tuple[str, Optional[Dict[str, str]], Any]]:
    retry_kwargs = dict(base_kwargs)
    retry_kwargs.update(overrides)
    retry_outputs = list(_worker_pipeline.predict(page_img, **retry_kwargs))
    if len(retry_outputs) != 1:
        return None
    return _extract_page_raw(
        retry_outputs[0],
        return_md_images=return_md_images,
        return_pruned=return_pruned,
        prettify_markdown=prettify_markdown,
        show_formula_number=show_formula_number,
        compact_pruned=compact_pruned,
    )


def _request_option(req, key, default):
    return default if req.get(key) is None else req[key]


def _worker_predict(req_dict: Dict[str, Any]) -> Dict[str, Any]:
    req_dict = dict(req_dict)
    req_dict["logId"] = req_dict.get("logId") or uuid.uuid4().hex
    context = {"logId": req_dict["logId"], "workerPid": os.getpid()}
    logger.info(json.dumps({"event": "ocr_started", **context}))
    try:
        return _worker_predict_impl(req_dict)
    except Exception as exc:
        logger.error(json.dumps({"event": "ocr_failed", **context, "errorType": type(exc).__name__}))
        raise


def _worker_predict_impl(req_dict: Dict[str, Any]) -> Dict[str, Any]:
    t0 = time.perf_counter()
    log_id = req_dict["logId"]
    return_md_images = bool(req_dict.get("returnMarkdownImages", False))
    return_pruned = bool(req_dict.get("returnPrunedResult", True))
    compact_pruned = bool(req_dict.get("compactPrunedResult", False))
    pretty = _request_option(req_dict, "prettifyMarkdown", True)
    formula = bool(req_dict.get("showFormulaNumber", False))
    options = QualityOptions(
        auto_close_code_blocks=_request_option(req_dict, "autoCloseCodeBlocks", AUTO_CLOSE_CODE_BLOCKS),
        auto_detect_low_text=_request_option(req_dict, "autoDetectLowText", AUTO_DETECT_LOW_TEXT),
        auto_retry_low_text=_request_option(req_dict, "autoRetryLowText", AUTO_RETRY_LOW_TEXT),
        low_text_threshold=_request_option(req_dict, "lowTextThreshold", LOW_TEXT_THRESHOLD),
        auto_retry_repetition=req_dict.get("autoRetryRepetition"),
        default_auto_retry_repetition=AUTO_RETRY_REPETITION,
        repetition_penalty=req_dict.get("repetitionPenalty"),
        retry_budget=RETRY_BUDGET,
    )
    predict_kwargs = {}
    for api_key, kw in _API_TO_PREDICT_KWARGS:
        value = req_dict.get(api_key)
        if value is not None:
            predict_kwargs[kw] = tuple(value) if api_key == "layoutUnclipRatio" and isinstance(value, list) else value
    with tempfile.TemporaryDirectory(prefix="ocr_req_") as td:
        values = req_dict.get("files") or [req_dict["file"]]
        paths, expected = prepare_inputs(values, req_dict.get("fileType"), Path(td), INPUT_LIMITS)
        inputs = paths if req_dict.get("files") else paths[0]
        pages = []
        for index, result in enumerate(_worker_pipeline.predict(inputs, **predict_kwargs)):
            if index >= expected:
                raise RuntimeError("Pipeline returned more pages than expected")
            initial = _extract_page_raw(
                result, return_md_images, return_pruned, pretty, formula, compact_pruned=compact_pruned
            )
            page_image = _get_page_image(result)

            def retry(overrides):
                return _predict_single_page_retry(
                    page_image, predict_kwargs, overrides,
                    return_md_images, return_pruned, pretty, formula, compact_pruned=compact_pruned,
                )

            page = process_page_quality(initial, retry if page_image is not None else None,
                                        page_image=page_image, predict_kwargs=predict_kwargs, options=options,
                                        log_context={"logId": log_id, "pageIndex": index, "workerPid": os.getpid()})
            page["pageIndex"] = index
            pages.append(page)
        if len(pages) != expected:
            raise RuntimeError(f"Pipeline returned {len(pages)} page records; expected {expected}")
    elapsed = round(time.perf_counter() - t0, 3)
    return {"logId": log_id, "errorCode": 0, "errorMsg": "Success", "result": {
        "layoutParsingResults": pages, "pageCount": len(pages), "elapsedSec": elapsed,
        "workerPid": os.getpid(), "modelIdentity": _model_identity()}}


def _pool_broken(reason):
    logger.error("Worker pool broken: %s; stopping instance for supervisor restart", reason)
    os.kill(os.getpid(), signal.SIGTERM)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pool
    cfg = {
        "vlm_server_url": VLM_SERVER_URL,
        "vl_rec_max_concurrency": VL_REC_MAX_CONCURRENCY,
        "use_doc_orientation": USE_DOC_ORIENTATION, "use_doc_unwarping": USE_DOC_UNWARPING,
        "use_chart_recognition": USE_CHART_RECOGNITION, "use_seal_recognition": USE_SEAL_RECOGNITION,
    }
    _pool = WorkerPool(max_workers=OCR_WORKERS, initializer=_worker_init, initargs=(cfg,),
                       max_queued_requests=int(os.environ.get("OCR_MAX_QUEUED_REQUESTS", str(2 * OCR_WORKERS))),
                       queue_timeout_sec=float(os.environ.get("OCR_QUEUE_TIMEOUT_SEC", "30")),
                       startup_timeout_sec=float(os.environ.get("OCR_STARTUP_TIMEOUT_SEC", "300")),
                       shutdown_grace_sec=float(os.environ.get("OCR_SHUTDOWN_GRACE_SEC", "120")),
                       on_broken=_pool_broken)
    try:
        await _pool.start()
        yield
    finally:
        await _pool.close()
        _pool = None


app = FastAPI(title="PaddleOCR-VL pool gateway", lifespan=lifespan)


class LayoutParsingRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    file: Optional[str] = Field(None, description="Single local path, HTTP(S) URL, or Base64 string")
    files: Optional[List[str]] = Field(None, description="Batch of local paths/URLs/Base64 strings")
    fileType: Optional[int] = Field(None, description="0=PDF, 1=Image; auto-detected if omitted")
    useDocOrientationClassify: Optional[bool] = None
    useDocUnwarping: Optional[bool] = None
    useLayoutDetection: Optional[bool] = None
    useChartRecognition: Optional[bool] = None
    useSealRecognition: Optional[bool] = None
    useOcrForImageBlock: Optional[bool] = None
    layoutThreshold: Optional[Union[float, Dict[str, Any]]] = None
    layoutNms: Optional[bool] = None
    layoutUnclipRatio: Optional[Union[float, List[float], Dict[str, Any]]] = None
    layoutMergeBboxesMode: Optional[Union[str, Dict[str, Any]]] = None
    layoutShapeMode: Optional[str] = None
    promptLabel: Optional[str] = None
    formatBlockContent: Optional[bool] = None
    repetitionPenalty: Optional[float] = Field(None, gt=0, description="VLM repetition_penalty (> 0), e.g. 1.15")
    temperature: Optional[float] = Field(None, ge=0, description="VLM sampling temperature (>= 0), e.g. 0.1")
    topP: Optional[float] = Field(None, ge=0, le=1, description="VLM top_p in [0, 1], e.g. 0.9")
    minPixels: Optional[int] = Field(None, gt=0)
    maxPixels: Optional[int] = Field(None, gt=0)
    maxNewTokens: Optional[int] = Field(None, gt=0)
    mergeLayoutBlocks: Optional[bool] = None
    markdownIgnoreLabels: Optional[List[str]] = None
    vlmExtraArgs: Optional[Dict[str, Any]] = None
    prettifyMarkdown: Optional[bool] = True
    showFormulaNumber: Optional[bool] = False
    returnMarkdownImages: Optional[bool] = False
    returnPrunedResult: Optional[bool] = True
    compactPrunedResult: Optional[bool] = False
    logId: Optional[str] = None

    # Quality guardrail overrides (defaults enabled via server env)
    autoCloseCodeBlocks: Optional[bool] = Field(
        None, description="Auto-close unclosed ``` / ~~~ code blocks (default: server AUTO_CLOSE_CODE_BLOCKS=true)"
    )
    autoDetectLowText: Optional[bool] = Field(
        None, description="Tag LOW_TEXT_PAGE when effectiveChars < lowTextThreshold (default: true)"
    )
    autoRetryLowText: Optional[bool] = Field(
        None, description="Auto-retry non-blank LOW_TEXT_PAGE with relaxed layout/full-page OCR (default: true)"
    )
    lowTextThreshold: Optional[int] = Field(
        None, ge=0, description="Effective char threshold for LOW_TEXT_PAGE (default: 30)"
    )
    autoRetryRepetition: Optional[bool] = Field(
        None,
        description="Auto-retry on repetition hallucination with escalating repetitionPenalty/temperature "
        "(default: true when repetitionPenalty is omitted)",
    )

    @model_validator(mode="after")
    def _check_inputs(self):
        if bool(self.file) == bool(self.files):
            raise ValueError("Provide exactly one of file or files")
        if self.fileType not in (None, 0, 1):
            raise ValueError("fileType must be 0 or 1")
        if self.files and (len(self.files) > INPUT_LIMITS.max_files or any(not item for item in self.files)):
            raise ValueError("files must contain non-empty inputs within OCR_MAX_FILES")
        if self.minPixels is not None and self.maxPixels is not None and self.minPixels > self.maxPixels:
            raise ValueError("minPixels must not exceed maxPixels")
        return self


@app.get("/live")
async def live():
    return {"status": "alive", "master_pid": os.getpid()}


@app.get("/status")
async def status():
    return _pool.snapshot() if _pool is not None else {"ready": False, "failure": "Pool not started"}


@app.get("/health")
@app.get("/ready")
async def health():
    root = VLM_SERVER_URL.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    vlm_ok = False
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
            response = await client.get(f"{root}/health")
            if response.status_code == 200:
                models = await client.get(f"{root}/v1/models")
                if models.status_code == 200:
                    payload = models.json()
                    items = payload.get("data") if isinstance(payload, dict) else None
                    vlm_ok = isinstance(items, list) and any(
                        isinstance(item, dict) and item.get("id") == VLM_MODEL_NAME for item in items
                    )
    except (httpx.HTTPError, ValueError):
        pass
    state = await status()
    if not vlm_ok or not state.get("ready"):
        raise HTTPException(503, detail={"status": "unhealthy", "vlm_ok": vlm_ok,
                                         "workers_ready": state.get("ready", False)})
    return {"status": "ok", "pipeline_version": PIPELINE_VERSION, "vlm_backend": VLM_BACKEND,
            "vlm_ok": vlm_ok, "gpu_workers": OCR_WORKERS, "master_pid": os.getpid(),
            "pool": state, "modelIdentity": _model_identity(),
            "features": {"sampling_params_exposed": ["repetitionPenalty", "temperature", "topP",
                         "maxNewTokens", "minPixels", "maxPixels", "vlmExtraArgs"],
                         "auto_retry_repetition": AUTO_RETRY_REPETITION,
                         "auto_detect_low_text": AUTO_DETECT_LOW_TEXT,
                         "auto_retry_low_text": AUTO_RETRY_LOW_TEXT,
                         "low_text_threshold": LOW_TEXT_THRESHOLD,
                         "auto_close_code_blocks": AUTO_CLOSE_CODE_BLOCKS,
                         "retry_budget_per_page": RETRY_BUDGET}}


@app.post("/layout-parsing")
async def layout_parsing(req: LayoutParsingRequest, request: Request):
    if _pool is None or not _pool.snapshot().get("ready"):
        raise HTTPException(503, detail="GPU worker pool not ready", headers={"Retry-After": "3"})
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > INPUT_LIMITS.max_bytes:
        raise HTTPException(413, detail="Request body exceeds OCR_MAX_REQUEST_BYTES")
    payload = req.model_dump(exclude_none=True)
    payload["logId"] = req.logId or uuid.uuid4().hex
    try:
        return await _pool.submit(_worker_predict, payload)
    except (QueueFull, QueueTimeout, PoolUnavailable, BrokenProcessPool) as exc:
        raise HTTPException(503, detail=str(exc), headers={"Retry-After": "3"}) from exc
    except InputLimitError as exc:
        raise HTTPException(413, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("OCR failed logId=%s", payload["logId"])
        raise HTTPException(500, detail=f"OCR execution failed; logId={payload['logId']}") from exc
