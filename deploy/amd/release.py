"""Build a reproducible source bundle and optionally install it on pc-gpu."""

from pathlib import Path
import gzip
import io
import subprocess
import hashlib
import tarfile
import argparse
import re
import json
import os

ROOT = Path(__file__).resolve().parents[2]


def package(target):
    include = [
        *ROOT.glob("amd_server/*.py"),
        ROOT / "pyproject.toml",
        ROOT / "uv.lock",
        ROOT / ".python-version",
        ROOT / "docs/BOOK_API.md",
        ROOT / "docs/BOOK_ARTIFACT.md",
        ROOT / "schemas/manifest.v1.schema.json",
        ROOT / "schemas/pages.v1.schema.json",
        *(
            ROOT / "deploy/amd" / name
            for name in (
                "doctor.sh",
                "guard.ps1",
                "install.sh",
                "release.py",
                "requirements.lock",
                "seed.py",
                "switch.sh",
            )
        ),
    ]
    with (
        target.open("wb") as f,
        gzip.GzipFile(filename="", fileobj=f, mode="wb", mtime=0) as gz,
        tarfile.open(mode="w", fileobj=gz) as tar,
    ):
        for file in sorted(include):
            if file.is_symlink() or not file.resolve().is_relative_to(ROOT):
                raise ValueError(f"Unexpected release file: {file.name}")
            name = file.relative_to(ROOT).as_posix()
            data = file.read_bytes().replace(b"\r\n", b"\n")
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            entry.mode = 0o644
            tar.addfile(entry, io.BytesIO(data))
    return hashlib.sha256(target.read_bytes()).hexdigest()


def identity():
    # Existing installations keep their own credentials, including on upgrade.
    key = os.getenv("OCR_TOKEN")
    if not key:
        return ""
    if len(key) < 32 or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError(
            "Expected a private printable ASCII token of at least 32 characters"
        )
    return json.dumps({hashlib.sha256(("Bearer " + key).encode()).hexdigest(): "home"})


def remote(cmd, **kwargs):
    return subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "pc-gpu",
            'wsl -d Ubuntu -u root -- bash -lc "' + cmd + '"',
        ],
        check=True,
        **kwargs,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("version")
    parser.add_argument("--install", action="store_true")
    args = parser.parse_args()
    v = args.version
    if not re.fullmatch("[a-zA-Z0-9_-]{1,50}", v):
        parser.error("Invalid version")
    target = ROOT / "output/m8" / (v + "-server.tgz")
    target.parent.mkdir(exist_ok=True, parents=True)
    sha = package(target)
    print(target, sha, flush=True)
    if not args.install:
        return
    owners = identity()
    subprocess.run(
        [
            "scp",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            str(target),
            "pc-gpu:D:/Compute/" + target.name,
        ],
        check=True,
    )
    stage = "/opt/paddleocr-server/stage/" + v
    remote(
        f"set -e;umask 077;install -d -m 700 /opt/paddleocr-server/stage;mkdir {stage};cd {stage};cp /mnt/d/Compute/{target.name} input.tgz;echo '{sha}  input.tgz' | sha256sum -c -;tar -xzf input.tgz;cat >owner.json;umask 022;bash deploy/amd/install.sh {v}",
        input=owners.encode(),
    )


if __name__ == "__main__":
    main()
