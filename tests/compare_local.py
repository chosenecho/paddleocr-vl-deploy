"""Real HTTP, real spawn workers, synthetic OCR. Run from deployment checkout."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def exercise(args, mode):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = dict(os.environ, PYTHONUTF8="1")
    server = subprocess.Popen([sys.executable, "tests/local_gateway.py", str(port)], env=env, cwd=ROOT)
    try:
        for _ in range(100):
            if server.poll() is not None:
                raise RuntimeError("Fixture exited")
            try:
                with urllib.request.urlopen(url + "/fixture/health", timeout=1) as response:
                    if json.load(response).get("fixture"):
                        break
            except OSError:
                time.sleep(.25)
        else:
            raise TimeoutError("Fixture not ready")
        out = args.out / mode
        with (args.out / (mode + ".log")).open("w") as log:
            subprocess.run([str(args.python), "tools/bench_books.py", "--url", url, "--out", str(out),
                            "--routing", mode, "--rounds", str(args.rounds)], cwd=args.scan, env=env,
                           stdout=log, stderr=subprocess.STDOUT, check=True, timeout=600)
        report = json.loads((out / "summary.json").read_text("utf8"))
        print(mode, report["median_pages_hour"], flush=True)
        return report
    finally:
        if server.poll() is None:
            try:
                with urllib.request.urlopen(url + "/fixture/stop", data=b"", timeout=5):
                    server.wait(15)
            except (OSError, subprocess.TimeoutExpired):
                server.terminate()
                server.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--scan", type=Path, default=ROOT.parent / "paddleocr-vl-scan")
    parser.add_argument("--python", type=Path)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    args.python = (args.python or args.scan / ".venv" /
                   ("Scripts/python.exe" if os.name == "nt" else "bin/python")).resolve()
    runs = [exercise(args, mode) for mode in ("full", "shadow", "hybrid")]
    reference = runs[0]["runs"][0]["documents"]
    for report in runs:
        if not report["simulated"] or any(r["documents"] != reference or r["pages"] != r["eligible"]
                                          for r in report["runs"]):
            raise ValueError("Fixture output changed")
    print("All documents identical across all fixtures and rounds.")
