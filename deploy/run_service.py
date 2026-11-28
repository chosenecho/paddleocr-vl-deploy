#!/usr/bin/env python3
"""Deployment-only configuration and foreground/systemd lifecycle (stdlib).

Copy the ENTIRE deploy directory to BASE/scripts. Foreground commands:
  python3 run_service.py --env-file /etc/ocr/demo.env run fastdeploy
  python3 run_service.py --env-file /etc/ocr/demo.env run gateway
Install systemd/*.service in /etc/systemd/system; create /etc/ocr/demo.env
from ocr.env.example, then use start_services.sh demo. Env files are literal
KEY=value (optional quotes), never shell scripts; process environment wins.
"""
import argparse
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request


def load_config(env_file=None, environ=None):
    env = dict(os.environ if environ is None else environ)
    values = {}
    if env_file:
        for number, line in enumerate(Path(env_file).read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, separator, value = line.partition("=")
            if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise ValueError(f"{env_file}:{number}: expected KEY=value")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[key] = value
    values.update(env)
    base = Path(values.get("BASE", str(Path(__file__).resolve().parent.parent))).expanduser().resolve()
    defaults = {
        "BASE": str(base), "OCR_SCRIPTS": str(base / "scripts"),
        "FD_PYTHON": str(base / "envs/fd_server/bin/python"),
        "CL_PYTHON": str(base / "envs/ocr_client/bin/python"),
        "FD_CONFIG": str(base / "config/fastdeploy_config.yml"),
        "VLM_PORT": "8118", "OCR_API_PORT": "8080", "OCR_API_HOST": "0.0.0.0",
        "OCR_WORKERS": "6", "VL_REC_MAX_CONCURRENCY": "64", "PIPELINE_VERSION": "v1.6",
        "VLM_BACKEND": "fastdeploy-server", "FD_MODEL": "PaddleOCR-VL-1.6-0.9B",
        "OCR_START_TIMEOUT_SEC": "600", "OCR_SHUTDOWN_GRACE_SEC": "120",
        "OCR_HTTP_SHUTDOWN_GRACE_SEC": "10",
        "PADDLE_PDX_CACHE_HOME": str(base / "cache/paddlex"),
        "HF_HOME": str(base / "cache/hf"), "MODELSCOPE_CACHE": str(base / "cache/modelscope"),
        "TMPDIR": str(base / "cache/tmp"), "PIP_CACHE_DIR": str(base / "cache/pip"),
        "OMP_NUM_THREADS": "2", "MKL_NUM_THREADS": "2", "OPENBLAS_NUM_THREADS": "2",
    }
    result = {**defaults, **values, "BASE": str(base)}
    for key in ("VLM_PORT", "OCR_API_PORT", "OCR_WORKERS", "VL_REC_MAX_CONCURRENCY", "OCR_START_TIMEOUT_SEC", "OCR_SHUTDOWN_GRACE_SEC"):
        value = int(result[key])
        if value < 1 or (key.endswith("PORT") and value > 65535):
            raise ValueError(f"Invalid {key}: {value}")
    if int(result["OCR_HTTP_SHUTDOWN_GRACE_SEC"]) < 0:
        raise ValueError("OCR_HTTP_SHUTDOWN_GRACE_SEC must be nonnegative")
    if result["VLM_PORT"] == result["OCR_API_PORT"]:
        raise ValueError("FastDeploy and gateway must use different ports")
    result.setdefault("VLM_SERVER_URL", f"http://127.0.0.1:{result['VLM_PORT']}/v1")
    result.setdefault("FD_HEALTH_URL", f"http://127.0.0.1:{result['VLM_PORT']}/health")
    result.setdefault("OCR_READY_URL", f"http://127.0.0.1:{result['OCR_API_PORT']}/ready")
    return result


def command(config, kind):
    if kind == "fastdeploy":
        cli = Path(config["FD_PYTHON"]).with_name("paddleocr")
        return [str(cli), "genai_server", "--model_name", config["FD_MODEL"],
                "--host", "127.0.0.1", "--port", config["VLM_PORT"],
                "--backend", "fastdeploy", "--backend_config", config["FD_CONFIG"]]
    return [config["CL_PYTHON"], "-m", "uvicorn", "server_pool:app", "--host",
            config["OCR_API_HOST"], "--port", config["OCR_API_PORT"], "--workers", "1",
            "--timeout-graceful-shutdown", config["OCR_HTTP_SHUTDOWN_GRACE_SEC"]]


def check_port(host, port):
    with socket.socket() as sock:
        try:
            sock.bind((host, int(port)))
        except OSError as exc:
            raise RuntimeError(f"Port {host}:{port} unavailable; existing processes were left running") from exc


def wait_ready(url, timeout, alive=lambda: True):
    deadline = time.monotonic() + timeout
    # Readiness probes must stay local/direct even when HTTP_PROXY is configured.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        if not alive():
            raise RuntimeError(f"Service exited before ready: {url}")
        try:
            with opener.open(url, timeout=min(2, max(.01, deadline - time.monotonic()))) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(min(.5, max(0, deadline - time.monotonic())))
    raise TimeoutError(f"Readiness deadline exceeded: {url}")


def foreground(config, kind):
    check_port("127.0.0.1" if kind == "fastdeploy" else config["OCR_API_HOST"],
               config["VLM_PORT" if kind == "fastdeploy" else "OCR_API_PORT"])
    if kind == "gateway":
        wait_ready(config["FD_HEALTH_URL"], int(config["OCR_START_TIMEOUT_SEC"]))
    for key in ("PADDLE_PDX_CACHE_HOME", "HF_HOME", "MODELSCOPE_CACHE", "TMPDIR", "PIP_CACHE_DIR"):
        Path(config[key]).mkdir(parents=True, exist_ok=True)
    env = dict(config)
    bin_dir = str(Path(config["FD_PYTHON" if kind == "fastdeploy" else "CL_PYTHON"]).parent)
    env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
    if kind == "fastdeploy":
        env["OMP_NUM_THREADS"] = "1"
    os.chdir(config["OCR_SCRIPTS"])
    argv = command(config, kind)
    os.execvpe(argv[0], argv, env)


def systemd(action, instance):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", instance):
        raise ValueError("Instance must contain only letters, digits, underscore or hyphen")
    env_file = f"/etc/ocr/{instance}.env"
    if not Path("/run/systemd/system").is_dir():
        raise RuntimeError(f"systemd is not running. Run in separate foreground terminals/container processes:\n"
                           f"python3 {Path(__file__).resolve()} --env-file {env_file} run fastdeploy\n"
                           f"python3 {Path(__file__).resolve()} --env-file {env_file} run gateway")
    # Management probes must match the unit's file, not caller shell overrides.
    config = load_config(env_file, environ={})
    units = [f"ocr-fastdeploy@{instance}.service", f"ocr-gateway@{instance}.service"]
    def ctl(*args, check=True, capture=False):
        return subprocess.run(["systemctl", *args], check=check,
                              **({"capture_output": True, "text": True} if capture else {}))
    def state(unit):
        return ctl("show", "--property=ActiveState", "--value", unit, capture=True).stdout.strip()
    if action == "stop":
        for unit in reversed(units):
            ctl("stop", unit)
        return
    started = []
    try:
        for unit, url in zip(units, (config["FD_HEALTH_URL"], config["OCR_READY_URL"])):
            initial = state(unit)
            if initial in ("inactive", "failed"):
                # Record before start: a failing ExecStart may still own children.
                started.append(unit)
                ctl("start", unit)
            elif initial not in ("active", "activating", "reloading"):
                raise RuntimeError(f"Unit {unit} is {initial}; wait for its existing operation to finish")
            wait_ready(url, int(config["OCR_START_TIMEOUT_SEC"]),
                       lambda: state(unit) in ("active", "activating", "reloading"))
    except BaseException:
        for unit in reversed(started):
            ctl("stop", unit, check=False)
        raise
    print(f"Ready: {', '.join(units)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("run", "command"):
        sub.add_parser(name).add_argument("kind", choices=("fastdeploy", "gateway"))
    sub.add_parser("print-config")
    for name in ("start", "stop"):
        sub.add_parser(name).add_argument("instance", nargs="?", default="default")
    args = parser.parse_args()
    try:
        if args.action in ("start", "stop"):
            systemd(args.action, args.instance)
            return
        config = load_config(args.env_file)
        if args.action == "run":
            foreground(config, args.kind)
        elif args.action == "command":
            print(json.dumps(command(config, args.kind)))
        else:
            # Avoid dumping arbitrary inherited environment (credentials).
            print(json.dumps({k: config[k] for k in ("BASE", "OCR_SCRIPTS", "FD_PYTHON", "CL_PYTHON", "VLM_PORT", "OCR_API_PORT", "FD_HEALTH_URL", "OCR_READY_URL")}, indent=2))
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
