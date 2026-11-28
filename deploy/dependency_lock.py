#!/usr/bin/env python3
"""Export/verify a real GPU-tested pip environment; never synthesize versions.

In EACH resolved target GPU environment, run (supply a REAL inference command):
  <env>/bin/python dependency_lock.py export --kind fd --output requirements-fd.lock.txt \
    --model-revision MODEL_HASH --smoke-command-json '["/absolute/env/bin/python","/absolute/smoke.py"]'
Use --kind client for gateway/client. Keep lock and .metadata.json together.
Installer verifies lock hash, pip check, installed versions, CUDA and real smoke.
A CPU-only development host must not export deployment locks.
"""
import argparse
import hashlib
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pinned_requirements(text):
    result = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([^\s;]+)", line)
        if not match:
            raise ValueError(f"Export requires portable exact version pins; unsupported entry: {line.split('@')[0]}")
        name, version = match.groups()
        result[name] = version
    if not result:
        raise ValueError("Empty dependency lock")
    return result


def check_manifest(lock, kind):
    data = Path(lock).read_bytes()
    meta = json.loads(Path(str(lock) + ".metadata.json").read_text(encoding="utf-8"))
    if meta.get("schema_version") != 1 or meta.get("kind") != kind:
        raise ValueError("Lock metadata schema/kind mismatch")
    if meta.get("sha256") != digest(data) or meta.get("gpu_inference_verified") is not True:
        raise ValueError("Lock is missing a matching GPU validation record")
    if not meta.get("model_revision") or not meta.get("smoke_command"):
        raise ValueError("Lock metadata lacks model revision/inference evidence")
    pinned_requirements(data.decode("utf-8"))
    return meta


def validate(kind, smoke_json):
    argv = json.loads(smoke_json)
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
        raise ValueError("Smoke command must be a nonempty JSON argv array")
    # The smoke script uses the SAME environment being exported/verified.
    # Keep the entry path: different venv python symlinks share one binary.
    if os.path.normcase(os.path.abspath(argv[0])) != os.path.normcase(os.path.abspath(sys.executable)):
        raise ValueError("Smoke argv[0] must be this environment's Python executable")
    if len(argv) < 2:
        raise ValueError("Smoke command must run a real inference script")
    subprocess.run([sys.executable, "-m", "pip", "check"], check=True)
    paddle = importlib.import_module("paddle")
    if not paddle.device.is_compiled_with_cuda() or paddle.device.cuda.device_count() < 1:
        raise RuntimeError("Target GPU with CUDA-enabled Paddle is required")
    modules = ["paddleocr", "fastdeploy"] if kind == "fd" else ["paddleocr", "fastapi", "uvicorn", "httpx", "aiohttp", "pypdf", "pypdfium2", "PIL"]
    versions = {"paddle": paddle.__version__}
    for name in modules:
        module = importlib.import_module(name)
        versions[name] = str(getattr(module, "__version__", "unknown"))
    subprocess.run(argv, check=True, timeout=1800)
    gpu = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"],
                         check=True, capture_output=True, text=True).stdout.strip()
    return {"python": platform.python_version(), "platform": platform.platform(),
            "cuda": str(paddle.version.cuda()), "gpu": gpu, "versions": versions,
            "smoke_command": argv, "gpu_inference_verified": True}


def check_environment(python, expected_version, env):
    python = Path(python)
    expected_prefix = python.parent.parent if python.parent.name.lower() in ("bin", "scripts") else python.parent
    query = ("import sys,json,pathlib,platform; print(json.dumps({"
             "'prefix':sys.prefix,'base_prefix':sys.base_prefix,"
             "'conda':(pathlib.Path(sys.prefix)/'conda-meta').is_dir(),"
             "'python':platform.python_version()}))")
    details = json.loads(subprocess.run([str(python), "-c", query], check=True,
                                        capture_output=True, text=True, env=env).stdout)
    if Path(details["prefix"]).resolve() != expected_prefix.resolve():
        raise ValueError("Python sys.prefix differs from the configured deployment environment")
    if details["prefix"] == details["base_prefix"] and not details["conda"]:
        raise ValueError("Target Python must belong to a venv or Conda environment")
    if details["python"] != expected_version:
        raise ValueError(f"Target Python must match tested version {expected_version}")
    return details


def install(env_file):
    from run_service import load_config
    import shutil
    config = load_config(env_file)
    source = Path(__file__).resolve().parent
    locks = [(kind, source / f"requirements-{kind}.lock.txt") for kind in ("fd", "client")]
    env = dict(config)
    # Neutralize user pip.conf without writing any global/user settings.
    env["PIP_CONFIG_FILE"] = os.devnull
    versions = {}
    # Preflight everything before copying files or changing any environments.
    for kind, lock in locks:
        meta = check_manifest(lock, kind)
        key = "FD_SMOKE_COMMAND_JSON" if kind == "fd" else "CL_SMOKE_COMMAND_JSON"
        if not config.get(key):
            raise ValueError(f"Set {key} to a real inference command in the target environment")
        versions[kind] = meta["python"]
        python = Path(config["FD_PYTHON" if kind == "fd" else "CL_PYTHON"])
        if python.exists():
            check_environment(python, meta["python"], env)
        elif meta["python"] != platform.python_version():
            raise ValueError(f"Creating a new venv requires tested Python {meta['python']}; current {platform.python_version()}")
    scripts = Path(config["OCR_SCRIPTS"])
    if scripts.resolve() != source:
        shutil.copytree(source, scripts, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    fd_config = Path(config["FD_CONFIG"])
    fd_config.parent.mkdir(parents=True, exist_ok=True)
    if not fd_config.exists():
        shutil.copy2(source / "fastdeploy_config.yml", fd_config)
    for key in ("TMPDIR", "PIP_CACHE_DIR"):
        Path(config[key]).mkdir(parents=True, exist_ok=True)
    for kind, lock in locks:
        python = Path(config["FD_PYTHON" if kind == "fd" else "CL_PYTHON"])
        if not python.exists():
            subprocess.run([sys.executable, "-m", "venv", str(python.parent.parent)], check=True, env=env)
        check_environment(python, versions[kind], env)
        subprocess.run([str(python), "-m", "pip", "install", "-r", str(lock)], check=True, env=env)
        smoke = config["FD_SMOKE_COMMAND_JSON" if kind == "fd" else "CL_SMOKE_COMMAND_JSON"]
        argv = [str(python), str(scripts / "dependency_lock.py"), "verify", "--kind", kind,
                "--output", str(lock), "--smoke-command-json", smoke]
        subprocess.run(argv, check=True, env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("export", "verify", "check-manifest", "install"))
    parser.add_argument("--env-file")
    parser.add_argument("--kind", choices=("fd", "client"))
    parser.add_argument("--output", help="Lock file path")
    parser.add_argument("--model-revision", default=os.environ.get("OCR_MODEL_REVISION"))
    parser.add_argument("--smoke-command-json")
    args = parser.parse_args()
    if args.action == "install":
        install(args.env_file)
        return
    if not args.kind or not args.output:
        parser.error("--kind and --output are required")
    lock = Path(args.output)
    if args.action == "check-manifest":
        check_manifest(lock, args.kind)
        return
    if not args.smoke_command_json:
        parser.error("--smoke-command-json is required for actual GPU inference")
    if args.action == "export" and not args.model_revision:
        parser.error("--model-revision must identify the actually tested model")
    if args.action == "verify":
        meta = check_manifest(lock, args.kind)
        for name, version in pinned_requirements(lock.read_text(encoding="utf-8")).items():
            if importlib.metadata.version(name) != version:
                raise ValueError(f"Installed version differs from lock: {name}")
        if platform.python_version() != meta["python"]:
            raise ValueError("Python version differs from the tested environment")
    evidence = validate(args.kind, args.smoke_command_json)
    evidence.update({"schema_version": 1, "kind": args.kind,
                     "model_revision": args.model_revision or meta["model_revision"],
                     "validated_at": datetime.now(timezone.utc).isoformat()})
    if args.action == "export":
        data = subprocess.run([sys.executable, "-m", "pip", "freeze", "--all"], check=True,
                              capture_output=True, text=True).stdout.encode("utf-8")
        pinned_requirements(data.decode("utf-8"))
        evidence["sha256"] = digest(data)
        lock.parent.mkdir(parents=True, exist_ok=True)
        # Metadata is written last; any interrupted/mixed pair fails hash validation.
        temporary = lock.with_name(lock.name + ".tmp")
        temporary.write_bytes(data)
        os.replace(temporary, lock)
        metadata = Path(str(lock) + ".metadata.json")
        temporary_meta = metadata.with_name(metadata.name + ".tmp")
        temporary_meta.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary_meta, metadata)
    else:
        # Verification evidence is separate from original validation provenance.
        Path(str(lock) + ".verified.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    print(f"{args.action} successful: {lock}")


if __name__ == "__main__":
    main()
