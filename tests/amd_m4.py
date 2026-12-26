import os
import sys
import subprocess
import time
import hashlib
import re
from zipfile import ZipFile
import secrets
from pathlib import Path
import pymupdf
from amd_m3 import api, client, URL
from amd_server import worker, journal
from amd_server.book import verify


def child():
    save = journal.save
    if sys.argv[1] == "crash":
        from threading import Event

        job = worker.pipeline.page_job

        def boundary(cpu, queue, row, n, root):
            if n > 300:
                Event().wait(1200)
                raise TimeoutError
            return job(cpu, queue, row, n, root)

        worker.pipeline.page_job = boundary

    def crash(row, n, result):
        if sys.argv[1] == "resume" and n <= 300:
            os._exit(74)
        save(row, n, result)
        if sys.argv[1] == "crash":
            with worker.db() as db:
                if db.execute("select count(*) from checkpoint").fetchone()[0] == 300:
                    os._exit(73)

    journal.save = crash
    if os.getenv("M4_STUB") == "1":
        from test_amd_book import Stub

        worker.Engine = lambda _: Stub()
        Stub.info = {"test": "CPU stub"}
        Stub.close = lambda self: None
        Stub.read_batch = lambda self, images, limit: [
            self.read(im, limit) for im in images
        ]
    if sys.argv[1] == "duplicate":
        worker.Engine = lambda _: os._exit(75)
        try:
            worker.run()
        except OSError:
            sys.exit(76)
        sys.exit(77)
    worker.run()
    sys.exit(1)


def check_numbers(out):
    with ZipFile(out) as archive:
        text = archive.read("document.md").decode()
    sections = re.split(r"<!-- page \d+ -->", text)[1:]
    assert len(sections) == 500
    for n, section in enumerate(sections, 1):
        assert re.findall(r"\d+", section) == [f"{n:03d}"], n


def main():
    if not os.environ.get("OCR_ROOT") or (
        Path(os.environ["OCR_ROOT"]).exists()
        and any(Path(os.environ["OCR_ROOT"]).iterdir())
    ):
        raise RuntimeError("Use an empty private OCR_ROOT")
    os.environ["M3_KEY"] = secrets.token_hex(32)
    server = api()
    proc = None
    try:
        with client() as c, pymupdf.open() as doc:
            for n in range(1, 501):
                p = doc.new_page(width=190, height=80)
                p.insert_text((24, 44), f"Page {n:03d}", fontsize=18)
            task = (
                c.post(
                    URL,
                    headers={
                        "Content-Type": "application/pdf",
                        "Idempotency-Key": "book500",
                    },
                    content=doc.tobytes(),
                )
                .raise_for_status()
                .json()["id"]
            )
            base = URL + "/" + task
            python = sys.executable
            proc = subprocess.Popen([python, __file__, "crash"])
            for _ in range(600):
                assert proc.poll() is None
                if c.get(base).json()["state"] == "running":
                    break
                time.sleep(0.2)
            assert subprocess.call([python, __file__, "duplicate"]) == 76
            assert proc.wait(timeout=14400) == 73
            assert c.get(base).json()["done"] == 300
            server.terminate()
            server.wait()
            server = api()
            with worker.db() as db:
                assert (
                    db.execute(
                        "select count(*) from checkpoint where task=?", (task,)
                    ).fetchone()[0]
                    == 300
                )
            proc = subprocess.Popen([python, __file__, "resume"])
            for _ in range(7200):
                status = c.get(base).raise_for_status().json()
                if status["state"] == "ready":
                    break
                assert status["state"] != "failed" and proc.poll() is None, status
                time.sleep(1)
            assert status["state"] == "ready" and status["done"] == 500
            with c.stream("GET", base + "/result") as r:
                assert next(r.iter_bytes(64))
            root = Path(os.environ["OCR_ROOT"]) / task
            for _ in range(300):
                if sorted(f.name for f in root.iterdir()) == ["result.zip"]:
                    break
                time.sleep(0.1)
            assert sorted(f.name for f in root.iterdir()) == ["result.zip"]
            print("checkpoint=300 reused=300 ready=500 files=result.zip", flush=True)
            out = Path("500.zip")
            out.write_bytes(c.get(base + "/result").raise_for_status().content)
            verify(out, 500)
            assert out.stat().st_size == status["size"]
            if os.getenv("M4_STUB") != "1":
                check_numbers(out)
            assert hashlib.sha256(out.read_bytes()).hexdigest() == status["checksum"]
            for _ in range(2):
                c.post(
                    base + "/ack", params={"checksum": status["checksum"]}
                ).raise_for_status()
            assert not root.exists()
            print("STUB" if os.getenv("M4_STUB") == "1" else "ROCM", "M4_500_OK")
    finally:
        for p in (server, proc):
            if p:
                p.terminate()
                p.wait()


if __name__ == "__main__":
    child() if len(sys.argv) > 1 else main()
