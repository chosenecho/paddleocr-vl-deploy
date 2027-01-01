"""Real book acceptance. Run in a private directory with a fresh OCR_ROOT."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from zipfile import ZipFile

import pymupdf
from amd_m3 import api, client, URL
from amd_server import journal, receipt, worker
from amd_server.book import verify


def child(mode):
    save = journal.save
    job = worker.pipeline.page_job

    def boundary(cpu, queue, row, n, root):
        if mode == "crash" and n > 1:
            # The first process must die before any other page can commit.
            queue.prepared.put((row["id"], n))
            return
        return job(cpu, queue, row, n, root)

    def checkpoint(row, n, result):
        if mode == "resume" and n == 1:
            os._exit(74)
        save(row, n, result)
        if mode == "crash":
            os._exit(73)

    worker.pipeline.page_job = boundary
    journal.save = checkpoint
    worker.run()


def main(source, destination, *, uninterrupted=False):
    root = Path(os.environ["OCR_ROOT"])
    if (root.exists() and any(root.iterdir())) or destination.exists():
        raise RuntimeError("Use an empty OCR_ROOT and a fresh output path")
    with pymupdf.open(source) as doc:
        count = len(doc)
        assert count >= 2
    start = time.monotonic()
    os.environ["M3_KEY"] = secrets.token_hex(32)
    server = api()
    proc = None
    try:
        submitted = time.monotonic()
        with client() as c, source.open("rb") as stream:
            response = c.post(
                URL,
                headers={"Content-Type": "application/pdf", "Idempotency-Key": "m7"},
                content=stream,
            )
            task = response.raise_for_status().json()["id"]
        base = URL + "/" + task
        for mode in ("normal",) if uninterrupted else ("crash", "resume"):
            proc = subprocess.Popen([sys.executable, __file__, mode])
            with client() as c:
                while time.monotonic() - start < 12 * 3600:
                    status = c.get(base).raise_for_status().json()
                    assert status["state"] != "failed", status
                    if mode == "crash" and proc.poll() is not None:
                        assert proc.returncode == 73
                        assert c.get(base).json()["done"] == 1
                        break
                    if status["state"] == "ready":
                        assert mode != "crash" and status["done"] == count
                        ready = time.monotonic()
                        break
                    assert mode == "crash" or proc.poll() is None
                    time.sleep(0.2)
                else:
                    raise TimeoutError
            if mode == "crash":
                server.terminate()
                server.wait()
                server = api()
                print("API restarted after checkpoint 1", flush=True)
        if not uninterrupted:
            with client() as c, c.stream("GET", base + "/result") as response:
                response.raise_for_status()
                assert next(response.iter_bytes(64))
        with client() as c:
            receipt.receive(c, base, status, destination)
            assert c.get(base).json()["state"] == "delivered"
            assert not (root / task).exists()
        print(
            "timing",
            dict(
                mode=mode,
                uploadToReady=ready - submitted,
                uploadToDelivered=time.monotonic() - submitted,
            ),
            flush=True,
        )
        verify(destination, count)
        with ZipFile(destination) as archive:
            records = json.loads(archive.read("pages.json"))
            assert all(row["regions"] for row in records)
            assert status["reviewPages"] == sum(
                row["reviewLevel"] in ("required", "check") for row in records
            )
        print("M7_OK", status, "seconds", round(time.monotonic() - start), flush=True)
    finally:
        for p in (server, proc):
            if p and p.poll() is None:
                p.terminate()
                p.wait()


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] in ("crash", "resume", "normal"):
        child(sys.argv[1])
    else:
        import argparse

        parser = argparse.ArgumentParser()
        parser.add_argument("source", type=Path)
        parser.add_argument("destination", type=Path)
        parser.add_argument("--uninterrupted", action="store_true")
        main(**vars(parser.parse_args()))
