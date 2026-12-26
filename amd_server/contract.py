"""The book-v1 wire contract. Importing it must never initialize a GPU."""

from typing import Literal
from pydantic import BaseModel, Field

MEDIA = ("application/pdf", "image/jpeg", "image/png")
UPLOAD = {
    "requestBody": {
        "required": True,
        "content": {
            mime: {"schema": {"type": "string", "format": "binary"}} for mime in MEDIA
        },
    }
}
ARCHIVE = {
    200: {
        "description": "Complete result archive",
        "content": {
            "application/zip": {"schema": {"type": "string", "format": "binary"}}
        },
    }
}


class Health(BaseModel):
    api: Literal["ok"]


class Policy(BaseModel):
    maxBytes: int
    uploadIdleHours: int
    failedHours: int
    resultHours: int


class Capabilities(Policy):
    protocol: Literal["book-v1"]
    model: str
    version: str
    inputTypes: list[str]
    resultType: Literal["application/zip"]
    backend: str


class Device(BaseModel):
    gpu: str
    architecture: str | None
    hip: str
    torch: str
    device: str
    precision: str
    attention: str
    use_cache: bool
    totalBytes: int
    freeBytes: int = Field(
        description="Free device bytes after warmup, not a live counter"
    )


class Probe(BaseModel):
    version: str
    checkedAt: float
    device: Device | None
    error: str | None


class Runtime(BaseModel):
    worker: str
    heartbeat: float | None = None
    queued: int
    paused: bool
    modelLoaded: bool
    lastProbe: Probe | None


class Accepted(BaseModel):
    id: str


class Progress(Accepted):
    state: Literal[
        "queued", "running", "ready", "failed", "cancelled", "expired", "delivered"
    ]
    done: int
    pages: int


class Summary(Progress):
    submission: str
    digest: str = Field(description="Source file SHA-256")
    updated: float


class Task(Progress):
    expires: float | None = Field(description="Unix seconds, only while ready")
    size: int | None
    checksum: str | None = Field(description="Result ZIP SHA-256")
    error: str | None
    failedPage: int | None
    reviewPages: int | None


class Confirmed(BaseModel):
    ok: Literal[True]


class Error(BaseModel):
    detail: str | list[dict]


def errors(*codes):
    return {code: {"model": Error} for code in (401, 422, *codes)}
