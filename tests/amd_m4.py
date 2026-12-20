import os
import sys
import subprocess
import time
import hashlib
import secrets
from pathlib import Path
import pymupdf
from amd_m3 import api, client, URL
from amd_server import worker, journal
from amd_server.book import verify

if len(sys.argv) > 1:
    save = journal.save

    def crash(row, n, result):
        save(row, n, result)
        if n == 300:
            os._exit(73)

    journal.save = crash
    worker.run()
    sys.exit(1)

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
        assert subprocess.call([python, __file__, "crash"]) == 73
        assert c.get(base).json()["done"] == 300
        server.terminate()
        server.wait()
        server = api()
        proc = subprocess.Popen([python, "-m", "amd_server.worker"])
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
        assert sorted(f.name for f in root.iterdir()) == ["result.zip"]
        out = Path("500.zip")
        out.write_bytes(c.get(base + "/result").raise_for_status().content)
        verify(out, 500)
        assert hashlib.sha256(out.read_bytes()).hexdigest() == status["checksum"]
        for _ in range(2):
            c.post(
                base + "/ack", params={"checksum": status["checksum"]}
            ).raise_for_status()
        assert not root.exists()
        print("M4_500_OK")
finally:
    for p in (server, proc):
        if p:
            p.terminate()
            p.wait()
