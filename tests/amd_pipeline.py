"""Synthetic book acceptance. Use --stub only to exercise orchestration."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from zipfile import ZipFile

import pymupdf
from amd_server import pipeline as p, service as s
from amd_server.book import verify
from amd_server.engine import Engine


class Fake:
    def read_batch(self, images, limit):
        time.sleep(0.045)
        return [
            dict(text="CPU test output", flags=[], tokens=4, size=image.size)
            for image in images
        ]


def submit(key, owner, count):
    path = s.ROOT / (key + ".upload")
    with pymupdf.open() as doc:
        for n in range(count):
            page = doc.new_page(width=260, height=100)
            page.insert_text(
                (18, 56), f"Page {int(key) * 100 + n + 1}", fontsize=16 + n % 4 * 3
            )
        data = doc.tobytes()
    path.write_bytes(data)
    return s.upload(
        path, "source.pdf", owner, key, hashlib.sha256(data).hexdigest(), count
    )


def overlap(a, b):
    return sum(
        any(x["start"] < y["end"] and y["start"] < x["end"] for y in b) for x in a
    )


def run(engine, stub, counts):
    events = []
    log = p.event

    def record(kind, **kw):
        log(kind, **kw)
        events.append(dict(kind=kind, **kw))

    start = time.monotonic()
    tasks = {
        submit(str(i), str(i % 2), count): (i, count)
        for i, count in enumerate(counts, 1)
    }
    with patch.object(p, "event", record):
        p.run(engine, until_idle=True)
    elapsed = time.monotonic() - start
    with s.db() as db:
        rows = db.execute("select * from tasks").fetchall()

    def get(kind):
        return [e for e in events if e["kind"] == kind]

    batches = get("gpu")
    schedule = get("schedule")
    sizes = [len(b["items"]) for b in batches]
    summary = dict(
        device="stub" if stub else "ROCm",
        states=[r["state"] for r in rows],
        seconds=round(elapsed, 3),
        pagesPerHour=round(
            sum(r["pages"] for r in rows if r["state"] == "ready") * 3600 / elapsed
        ),
        batches=len(batches),
        maxBatch=max(sizes, default=0),
        crossBook=sum(len({i["task"] for i in b["items"]}) > 1 for b in batches),
        mixedSize=sum(len({tuple(i["size"]) for i in b["items"]}) > 1 for b in batches),
        prepareOverlap=overlap(batches, get("prepare")),
        saveOverlap=overlap(batches, get("save")),
        peakWorkerRSS=max((e["peakWorkerRSS"] or 0 for e in schedule), default=0)
        or None,
        peakGPU=max(
            (i.get("peakBytes", 0) for b in batches for i in b["items"]), default=0
        )
        or None,
        errors=len(get("batch_error")),
        wait=sum(e["wait"] for e in schedule),
    )
    print("SUMMARY", json.dumps(summary), flush=True)
    for row in rows:
        key, count = tasks[row["id"]]
        assert row["state"] == "ready" and row["done"] == count, dict(row)
        target = s.directory(row["id"]) / "result.zip"
        verify(target, count)
        if not stub:
            with ZipFile(target) as z:
                sections = re.split(
                    r"<!-- page \d+ -->", z.read("document.md").decode()
                )[1:]
                for n, text in enumerate(sections, 1):
                    assert str(key * 100 + n) in text, (key, n)
    assert summary["maxBatch"] >= 2 and summary["mixedSize"] and not summary["errors"]
    if len(counts) > 1:
        assert summary["crossBook"]
    else:
        assert summary["prepareOverlap"] and summary["saveOverlap"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--stub", action="store_true")
    args = parser.parse_args()
    engine = Fake() if args.stub else Engine(os.environ["MODEL"])
    try:
        for counts in ([36], [12, 9, 6]):
            with TemporaryDirectory() as root:
                s.ROOT = Path(root)
                s.init()
                run(engine, args.stub, counts)
    finally:
        if not args.stub:
            engine.close()
