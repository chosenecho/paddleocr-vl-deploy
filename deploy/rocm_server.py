"""Small ROCm/Transformers gateway with the same contract as the pool gateway.

It is intended for AMD development and acceptance machines. The NVIDIA
PaddleOCR pipeline remains the production backend.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from input_files import InputLimitError, InputLimits, prepare_inputs
from PIL import Image
from pydantic import BaseModel, model_validator

MODEL_PATH = os.environ.get("ROCM_MODEL_PATH", "/models/PaddleOCR-VL-1.8")
MODEL_NAME = "PaddleOCR-VL-1.8-0.9B"
MAX_PAGES = int(os.environ.get("OCR_MAX_PAGES", "20"))
MAX_BYTES = int(os.environ.get("OCR_MAX_REQUEST_BYTES", str(64 * 1024 * 1024)))
MAX_PIXELS = int(os.environ.get("OCR_MAX_IMAGE_PIXELS", "40000000"))
MAX_TOKENS = int(os.environ.get("OCR_MAX_NEW_TOKENS", "4096"))
DEFAULT_TOKENS = min(MAX_TOKENS, 1024)
LOCK = threading.Lock()
POLICY = hashlib.sha256(
    json.dumps(["rocm-transformers", 150, "sdpa", DEFAULT_TOKENS, "OCR:"]).encode()
).hexdigest()[:16]
IDENTITY = dict(
    pipeline="v1.8", model=MODEL_NAME, backend="rocm-transformers", policy=POLICY
)
app = FastAPI(title="PaddleOCR-VL ROCm gateway")
model = None
processor = None


class RequestBody(BaseModel):
    file: str | None = None
    files: list[str] | None = None
    fileType: int | None = None
    maxNewTokens: int | None = None
    returnMarkdownImages: bool = False
    returnPrunedResult: bool = True
    compactPrunedResult: bool = False
    prettifyMarkdown: bool = True
    showFormulaNumber: bool = False
    logId: str | None = None

    @model_validator(mode="after")
    def valid(self):
        if (self.file is None) == (self.files is None) or not (self.file or self.files):
            raise ValueError("Provide exactly one of file or files")
        if self.fileType not in (None, 0, 1):
            raise ValueError("fileType must be 0 or 1")
        if self.files and len(self.files) > MAX_PAGES:
            raise ValueError("Too many files")
        if self.maxNewTokens is not None and not 1 <= self.maxNewTokens <= MAX_TOKENS:
            raise ValueError(f"maxNewTokens must be between 1 and {MAX_TOKENS}")
        return self


def _images(path):
    with open(path, "rb") as stream:
        pdf = stream.read(4) == b"%PDF"
    if pdf:
        import pymupdf as fitz

        with fitz.open(path) as doc:
            if doc.needs_pass or not 1 <= len(doc) <= MAX_PAGES:
                raise ValueError("Invalid or encrypted PDF")
            for page in doc:
                rect = (page.rect * fitz.Matrix(150 / 72, 150 / 72)).irect
                if rect.width * rect.height > MAX_PIXELS:
                    raise InputLimitError("PDF page exceeds pixel limit")
                pix = page.get_pixmap(dpi=150, alpha=False)
                yield Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    else:
        from PIL import ImageSequence

        with Image.open(path) as image:
            for frame in ImageSequence.Iterator(image):
                yield frame.convert("RGB")


def _predict(image: Image.Image, max_tokens: int | None) -> str:
    import torch

    prompt = "OCR:"
    inputs = processor.apply_chat_template(
        [
            {
                "role": "user",
                "content": [
                    {"type": "image", "image": image},
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        add_generation_prompt=True,
        tokenize=True,
        return_dict=True,
        return_tensors="pt",
    ).to("cuda")
    with torch.inference_mode():
        output = model.generate(
            **inputs, max_new_tokens=max_tokens or DEFAULT_TOKENS, do_sample=False
        )
    return processor.decode(
        output[0][inputs["input_ids"].shape[-1] :], skip_special_tokens=True
    ).strip()


@app.on_event("startup")
def load_model():
    global model, processor
    import torch
    from transformers import AutoModelForImageTextToText, AutoProcessor

    processor = AutoProcessor.from_pretrained(MODEL_PATH, local_files_only=True)
    if not torch.version.hip or not torch.cuda.is_available():
        raise RuntimeError("ROCm PyTorch device is unavailable")
    model = (
        AutoModelForImageTextToText.from_pretrained(
            MODEL_PATH,
            dtype=torch.bfloat16,
            attn_implementation="sdpa",
            local_files_only=True,
        )
        .to("cuda")
        .eval()
    )


@app.get("/live")
def live():
    return {"status": "alive"}


@app.get("/health")
def health():
    import torch

    if model is None:
        raise HTTPException(503, "model is loading")
    return {
        "status": "ok",
        "pipeline_version": "v1.8",
        "modelIdentity": IDENTITY,
        "vlm_backend": IDENTITY["backend"],
        "hip": torch.version.hip,
        "model": MODEL_NAME,
        "device": torch.cuda.get_device_name(),
    }


@app.post("/layout-parsing")
def parse(body: RequestBody):
    pages = []
    started = time.perf_counter()
    values = body.files or [body.file]
    if any(v.startswith(("http://", "https://")) for v in values):
        raise HTTPException(400, "Only Base64 and local files supported")
    with LOCK, tempfile.TemporaryDirectory() as tmp:
        try:
            paths, count = prepare_inputs(
                values,
                body.fileType,
                Path(tmp),
                InputLimits(
                    max_bytes=MAX_BYTES,
                    max_pages=MAX_PAGES,
                    max_files=MAX_PAGES,
                    max_image_pixels=MAX_PIXELS,
                ),
            )
            for path in paths:
                for image in _images(path):
                    if len(pages) >= count:
                        raise ValueError("Page count mismatch")
                    begin = time.perf_counter()
                    try:
                        text = _predict(image, body.maxNewTokens)
                    except Exception as exc:
                        raise HTTPException(500, "ROCm inference failed") from exc
                    pages.append(
                        dict(
                            pageIndex=len(pages),
                            markdown=dict(text=text, images={}),
                            elapsedSec=round(time.perf_counter() - begin, 3),
                        )
                    )
            if len(pages) != count:
                raise ValueError("Page count mismatch")
        except InputLimitError as exc:
            raise HTTPException(413, str(exc)) from exc
        except (ValueError, OSError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc
    elapsed = round(time.perf_counter() - started, 3)
    return dict(
        logId=body.logId or uuid.uuid4().hex,
        errorCode=0,
        errorMsg="Success",
        result=dict(
            layoutParsingResults=pages,
            pageCount=len(pages),
            elapsedSec=elapsed,
            modelIdentity=IDENTITY,
        ),
    )


@app.get("/v1/models")
def models():
    return {"data": [{"id": MODEL_NAME, "object": "model", "owned_by": "PaddlePaddle"}]}
