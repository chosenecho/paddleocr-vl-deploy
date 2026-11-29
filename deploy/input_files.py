"""Bounded input materialization and page preflight, independent of GPU libraries."""
from __future__ import annotations

import base64
import binascii
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence


class InputLimitError(ValueError):
    """An input exceeds a configured byte, page or pixel limit."""


@dataclass(frozen=True)
class InputLimits:
    max_bytes: int = 64 * 1024 * 1024
    max_files: int = 16
    max_pages: int = 20
    max_image_pixels: int = 40_000_000
    download_timeout_sec: float = 30.0

    def __post_init__(self):
        if min(self.max_bytes, self.max_files, self.max_pages, self.max_image_pixels) <= 0:
            raise ValueError("Input limits must be positive")
        if self.download_timeout_sec <= 0:
            raise ValueError("Download timeout must be positive")


def _download(url: str, destination: Path, remaining: int, timeout: float) -> None:
    started = time.monotonic()
    request = urllib.request.Request(url, headers={"User-Agent": "paddleocr-vl-deploy/2"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            length = response.headers.get("Content-Length")
            if length is not None and int(length) > remaining:
                raise InputLimitError("Downloaded input exceeds byte limit")
            # urllib's read(n) can wait for n bytes while a peer trickles data
            # forever. CPython HTTPResponse.read1 does one buffered socket read;
            # reset that socket to the remaining deadline before each operation.
            sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
            if sock is None or not hasattr(response, "read1"):
                raise ValueError("URL transport does not support bounded streaming")
            written = 0
            with destination.open("wb") as output:
                while True:
                    remaining_time = timeout - (time.monotonic() - started)
                    if remaining_time <= 0:
                        raise ValueError("Input download exceeded time limit")
                    if response.isclosed():
                        break
                    sock.settimeout(remaining_time)
                    chunk = response.read1(min(64 * 1024, remaining - written + 1))
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > remaining:
                        raise InputLimitError("Downloaded input exceeds byte limit")
                    output.write(chunk)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ValueError(f"Input download failed: {type(exc).__name__}") from exc


def _materialize(value: str, tmp_dir: Path, remaining: int, timeout: float) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("Input must be a non-empty path, URL or Base64 string")
    if value.startswith(("http://", "https://")):
        destination = tmp_dir / f"download_{uuid.uuid4().hex}"
        _download(value, destination, remaining, timeout)
        return destination
    if len(value) < 1024 and not value.startswith("data:"):
        try:
            candidate = Path(value)
            if candidate.is_file():
                if candidate.stat().st_size > remaining:
                    raise InputLimitError("Local input exceeds byte limit")
                return candidate
        except OSError:
            pass
    encoded = value
    if value.startswith("data:"):
        if ";base64," not in value[:150]:
            raise ValueError("Only Base64 data URLs are supported")
        encoded = value.split(",", 1)[1]
    if len(encoded) > ((remaining + 2) // 3) * 4:
        raise InputLimitError("Base64 input exceeds byte limit")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Input is not an existing path, HTTP URL or valid Base64") from exc
    if not data:
        raise ValueError("Empty input")
    if len(data) > remaining:
        raise InputLimitError("Decoded input exceeds byte limit")
    destination = tmp_dir / f"input_{uuid.uuid4().hex}"
    destination.write_bytes(data)
    return destination


def _inspect(path: Path, file_type: Optional[int], remaining_pages: int, max_pixels: int) -> tuple[int, str]:
    with path.open("rb") as stream:
        head = stream.read(8)
    if head.startswith(b"%PDF"):
        if file_type == 1:
            raise ValueError("fileType=1 does not match PDF input")
        try:
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            count = len(reader.pages)
        except Exception as exc:
            raise ValueError(f"Invalid or encrypted PDF: {type(exc).__name__}") from exc
        extension = ".pdf"
    else:
        if file_type == 0:
            raise ValueError("fileType=0 does not match image input")
        try:
            from PIL import Image
            with Image.open(path) as image:
                count = getattr(image, "n_frames", 1)
                if count > remaining_pages:
                    raise InputLimitError("Input exceeds page limit")
                for index in range(count):
                    image.seek(index)
                    if image.width * image.height > max_pixels:
                        raise InputLimitError("Image exceeds pixel limit")
                extension = {"PNG": ".png", "TIFF": ".tiff", "WEBP": ".webp", "BMP": ".bmp", "GIF": ".gif"}.get(image.format, ".jpg")
        except InputLimitError:
            raise
        except Exception as exc:
            raise ValueError(f"Invalid image: {type(exc).__name__}") from exc
    if count <= 0:
        raise ValueError("Input contains no pages")
    if count > remaining_pages:
        raise InputLimitError("Input exceeds page limit")
    return count, extension


def prepare_inputs(values: Sequence[str], file_type: Optional[int], tmp_dir: Path,
                   limits: InputLimits) -> tuple[list[str], int]:
    """Return validated paths and expected page records, with aggregate limits."""
    if not values or len(values) > limits.max_files:
        raise InputLimitError("Input file count is outside the configured limit")
    if file_type not in (None, 0, 1):
        raise ValueError("fileType must be 0 (PDF) or 1 (image)")
    used_bytes = 0
    pages = 0
    paths = []
    for value in values:
        path = _materialize(value, tmp_dir, limits.max_bytes - used_bytes, limits.download_timeout_sec)
        used_bytes += path.stat().st_size
        if used_bytes > limits.max_bytes:
            raise InputLimitError("Aggregate input exceeds byte limit")
        count, extension = _inspect(path, file_type, limits.max_pages - pages, limits.max_image_pixels)
        # Materialized inputs need a real suffix for PaddleX's input dispatch.
        if path.parent == tmp_dir and not path.suffix:
            renamed = path.with_suffix(extension)
            path.rename(renamed)
            path = renamed
        paths.append(str(path))
        pages += count
    return paths, pages
