import hashlib
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
import httpx
from amd_m2 import samples
from amd_server.book import verify

URL = "http://127.0.0.1:18961/tasks"


def client():
    return httpx.Client(
        headers={"Authorization": "Bearer " + os.environ["M3_KEY"]},
        trust_env=False,
        timeout=30,
    )


def send():
    with client() as c:
        for file in ["book.pdf", "image.png"]:
            headers = {
                "Content-Type": "application/pdf"
                if file.endswith("pdf")
                else "image/png",
                "Idempotency-Key": file,
            }
            data = (Path("examples") / file).read_bytes()
            a = c.post(URL, content=data, headers=headers).raise_for_status().json()
            assert (
                a
                == c.post(URL, content=data, headers=headers).raise_for_status().json()
            )
            Path(file + ".id").write_text(a["id"])


def wait():
    with client() as c:
        for file, count in [("book.pdf", 25), ("image.png", 1)]:
            base = URL + "/" + Path(file + ".id").read_text()
            for _ in range(1200):
                status = c.get(base).raise_for_status().json()
                if status["state"] == "ready":
                    break
                assert status["state"] != "failed", status
                time.sleep(1)
            else:
                raise TimeoutError
            data = c.get(base + "/result").raise_for_status().content
            target = Path(file + ".zip")
            target.write_bytes(data)
            assert hashlib.sha256(target.read_bytes()).hexdigest() == status["checksum"]
            verify(target, count)
            c.post(
                base + "/ack", params={"checksum": status["checksum"]}
            ).raise_for_status()
            print(file, status["done"], "delivered", flush=True)


def api():
    p = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "amd_server.service:app",
            "--port",
            "18961",
            "--no-access-log",
        ]
    )
    for _ in range(100):
        assert p.poll() is None
        try:
            with client() as c:
                c.get(URL + "/policy").raise_for_status()
            return p
        except httpx.ConnectError:
            time.sleep(0.1)
    p.terminate()
    raise TimeoutError


if __name__ == "__main__":
    if len(sys.argv) > 1:
        {"send": send, "wait": wait}[sys.argv[1]]()
    else:
        os.environ["M3_KEY"] = secrets.token_hex(32)
        samples(Path("examples"))
        process = api()
        try:
            subprocess.run([sys.executable, __file__, "send"], check=True)
        finally:
            process.terminate()
            process.wait()
        print("Submitter exited. Restarting API.", flush=True)
        process = api()
        worker = subprocess.Popen([sys.executable, "-m", "amd_server.worker"])
        try:
            subprocess.run([sys.executable, __file__, "wait"], check=True)
            print("M3_OK")
        finally:
            for p in (worker, process):
                p.terminate()
                p.wait()
