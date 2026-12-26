"""Exercise device batching under controlled failures without exhausting shared VRAM."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from zipfile import ZipFile
import re

from PIL import Image, ImageDraw
from amd_server import pipeline, journal, service
from amd_server.engine import Engine
from amd_pipeline import submit


def check_padding(engine):
    samples = []
    for width, height, label in [
        (290, 96, "Code 731"),
        (880, 216, "Total 485 units 992"),
    ]:
        image = Image.new("RGB", (width, height), "white")
        ImageDraw.Draw(image).text((15, 18), label, fill="black", font_size=42)
        samples.append(image)
    results = engine.read_batch(samples)
    assert len(results) == 2 and all(not item["flags"] for item in results)
    assert (
        "731" in results[0]["text"]
        and "485" in results[1]["text"]
        and "992" in results[1]["text"]
    )
    assert "731" not in results[1]["text"]
    assert results[0]["tokens"] != results[1]["tokens"]
    print("PADDING_OK", [(r["tokens"], r["size"]) for r in results], flush=True)


def check_pressure(engine):
    slow = submit("1", "first", 3)
    good = submit("2", "second", 8)
    cancelled = submit("3", "third", 6)
    fail = submit("4", "first", 2)
    save = journal.save
    batch = engine.read_batch
    injected = False

    def write(row, n, result):
        if row["id"] == slow:
            time.sleep(0.2)
        if row["id"] == fail:
            raise OSError(28, "simulated full disk")
        save(row, n, result)

    def device(images, limit):
        nonlocal injected
        if len(images) > 1 and not injected:
            injected = True
            service.cancel(cancelled, "third")
            raise engine.torch.cuda.OutOfMemoryError("injected out of memory")
        return batch(images, limit)

    with (
        patch.object(journal, "save", write),
        patch.object(engine, "read_batch", device),
    ):
        pipeline.run(engine, until_idle=True)
    assert injected
    journal.sweep()
    with service.db() as db:
        states = dict(db.execute("select id,state from tasks"))
    print("FAULT_STATES", states, flush=True)
    assert states == {
        slow: "ready",
        good: "ready",
        fail: "failed",
        cancelled: "cancelled",
    }
    assert not service.directory(cancelled).exists()
    assert (service.directory(fail) / "source.pdf").exists()
    for task, start in [(slow, 100), (good, 200)]:
        with ZipFile(service.directory(task) / "result.zip") as z:
            body = z.read("document.md").decode()
            parts = re.split(r"<!-- page \d+ -->", body)[1:]
            assert len(parts) == (3 if task == slow else 8)
            for n, text in enumerate(parts, 1):
                assert str(start + n) in text, (task, n)
    print("PRESSURE_OK", flush=True)


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        service.ROOT = Path(tmp)
        service.init()
        engine = Engine(os.environ["MODEL"])
        try:
            check_padding(engine)
            check_pressure(engine)
        finally:
            engine.close()
