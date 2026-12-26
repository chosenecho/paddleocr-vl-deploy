"""Production supervisor. Only the child holding the shared lease loads ROCm."""

import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from . import service

GUARD = Path("/mnt/d/Compute/paddleocr.guard")
LOCK = Path("/run/compute-gpu.lock")
stopping = False


def blocked():
    if stopping or (service.ROOT / "pause").exists():
        return "paused"
    try:
        if abs(time.time() - GUARD.stat().st_mtime) > 15:
            return "guard_offline"
        if GUARD.read_text() != "free":
            return "game"
    except OSError:
        return "guard_offline"
    return ""


def heartbeat(state):
    path = service.ROOT / "worker.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(worker=state, heartbeat=time.time())))
    tmp.replace(path)


def waiting():
    with service.db() as c:
        return bool(
            c.execute("select 1 from tasks where state='queued' limit 1").fetchone()
        )


def queued_again():
    with service.db() as c:
        c.execute("update tasks set state='queued' where state='running'")


def stop(*_):
    global stopping
    stopping = True


def contested():
    try:
        inode = LOCK.stat().st_ino
        return any(
            "->" in line and f":{inode} " in line
            for line in Path("/proc/locks").read_text().splitlines()
        )
    except OSError:
        return False


def serve():
    service.init()
    signal.signal(signal.SIGTERM, stop)
    with (service.ROOT / "supervisor.lock").open("a") as unique:
        fcntl.flock(unique, fcntl.LOCK_EX | fcntl.LOCK_NB)
        queued_again()
        while not stopping:
            state = blocked()
            if state or not waiting():
                heartbeat(state or "idle")
                time.sleep(2)
                continue
            with LOCK.open("rb") as lease:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    heartbeat("waiting_gpu")
                    time.sleep(2)
                    continue
                if blocked():
                    continue
                heartbeat("loading")
                with subprocess.Popen(
                    [sys.executable, "-m", "amd_server.worker"],
                    pass_fds=(lease.fileno(),),
                ) as child:
                    draining = False
                    while child.poll() is None:
                        # Inference may block Python callbacks for a full page.
                        os.utime(service.ROOT / "worker.json")
                        if not draining and (stopping or blocked() or contested()):
                            draining = True
                            child.terminate()
                        time.sleep(1)
                queued_again()
                if child.returncode and not (
                    draining and child.returncode == -signal.SIGTERM
                ):
                    print("Worker exit", child.returncode, flush=True)
                    heartbeat("error")
                    raise SystemExit(1)


def session(engine):
    signal.signal(signal.SIGTERM, stop)
    global stopping
    last = 0

    def drain():
        nonlocal last
        global stopping
        now = time.monotonic()
        if now - last > 0.2:
            last = now
            if blocked():
                stopping = True
            heartbeat("draining" if stopping else "running")
        return stopping

    from . import pipeline

    while not blocked():
        pipeline.run(engine, until_idle=True, drain=drain)
        deadline = time.monotonic() + int(os.getenv("OCR_IDLE_SECONDS", "300"))
        while not blocked() and not waiting():
            heartbeat("warm")
            if time.monotonic() >= deadline:
                return
            # Relinquish promptly if another compute job is waiting.
            if contested():
                return
            time.sleep(1)


if __name__ == "__main__":
    serve()
