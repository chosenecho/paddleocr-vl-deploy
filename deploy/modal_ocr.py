"""Private, single-document Modal deployment for book-v1 smoke tests."""

from functools import lru_cache
from pathlib import Path

import modal

ROOT = Path(__file__).resolve().parents[1]
NAME = "paddleocr-vl-book-test"
app = modal.App(NAME)


def fetch_model():
    from huggingface_hub import snapshot_download

    snapshot_download(
        "PaddlePaddle/PaddleOCR-VL-1.8",
        revision="104b2c073daf3dd0fa96d2f1eca46c5002f0e6f5",
        local_dir="/model",
        allow_patterns=["*.json", "*.model", "*.jinja", "model.safetensors"],
    )


image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install("torch==2.9.1", "torchvision==0.24.1")
    .pip_install_from_requirements(str(ROOT / "amd_server/requirements.txt"))
    .run_function(fetch_model, timeout=1200)
    .env({"HF_HUB_OFFLINE": "1"})
    .add_local_dir(
        ROOT / "amd_server", "/root/amd_server", ignore=["**/__pycache__/**"]
    )
)


checkpoints = modal.Volume.from_name(NAME + "-checkpoints", create_if_missing=True)


@lru_cache(maxsize=1)
def resident_engine():
    from amd_server.engine import Engine

    return Engine("/model", backend="cuda")


@app.function(
    volumes={"/checkpoints": checkpoints},
    image=image,
    gpu="L4",
    cpu=4,
    memory=12288,
    timeout=7200,
    max_containers=1,
    scaledown_window=10,
)
def recognize(
    data: bytes,
    media: str,
    *,
    resume_key: str | None = None,
    retain: bool = False,
    retry_pages: tuple[int, ...] = (),
):
    """Reuse opt-in page checkpoints only for an identical input and key."""
    import hashlib
    import secrets
    import shutil
    import tempfile
    from time import monotonic

    from fastapi.testclient import TestClient

    from amd_server import journal, pipeline, service

    if (retain or retry_pages) and not resume_key:
        raise ValueError("A resume key is required for checkpoint controls")

    start = monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        # Modal runs one input at a time in this container.
        service.ROOT = Path(tmp)
        with TestClient(service.app) as client:
            client.headers["Authorization"] = "Bearer " + secrets.token_hex(32)
            response = client.post(
                "/tasks",
                content=data,
                headers={
                    "Content-Type": media,
                    "Idempotency-Key": secrets.token_hex(16),
                },
            )
            response.raise_for_status()
            task = response.json()["id"]
            path = "/tasks/" + task
            cache = None
            if resume_key:
                count = client.get(path).raise_for_status().json()["pages"]
                if any(type(n) is not int or not 1 <= n <= count for n in retry_pages):
                    raise ValueError("Invalid retry page number")
                # Never put a caller-supplied name in a filesystem path.
                key = hashlib.sha256(resume_key.encode()).hexdigest()
                source = hashlib.sha256(data).hexdigest()
                scope = hashlib.sha256(
                    f"{journal.FORMAT}:{media}:{source}:{key}".encode()
                ).hexdigest()
                checkpoints.reload()
                cache = journal.PageCache(
                    Path("/checkpoints") / scope, checkpoints.commit
                )
                for n in set(retry_pages):
                    folder = cache.root / str(n)
                    if folder.exists():
                        shutil.rmtree(folder)
                if retry_pages:
                    checkpoints.commit()
            engine = resident_engine()
            loaded = monotonic()
            try:
                pipeline.run(engine, until_idle=True, caches={task: cache})
            except Exception:
                resident_engine.cache_clear()
                engine.close()
                raise
            finally:
                if cache is not None:
                    checkpoints.commit()
            status = client.get(path).raise_for_status().json()
            if status["state"] != "ready":
                raise RuntimeError(status)
            archive = client.get(path + "/result").raise_for_status().content
            digest = hashlib.sha256(archive).hexdigest()
            if digest != status["checksum"]:
                raise ValueError("ZIP checksum mismatch")
            client.post(path + "/ack", params={"checksum": digest}).raise_for_status()
            info = dict(engine.info)
            if cache is not None:
                info["restoredPages"] = cache.reused
                if not retain:
                    shutil.rmtree(cache.root)
                    checkpoints.commit()
            return archive, status, info, loaded - start, monotonic() - loaded
