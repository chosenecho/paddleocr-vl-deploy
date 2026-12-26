"""Reference receipt for an authenticated HTTP client."""

import hashlib
import os
import tempfile
from pathlib import Path


def receive(client, base, status, destination):
    path = Path(destination)

    def check(file):
        if (
            os.fstat(file.fileno()).st_size != status["size"]
            or hashlib.file_digest(file, "sha256").hexdigest() != status["checksum"]
        ):
            raise ValueError("Local result does not match published archive")

    if not path.exists():
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            part = Path(tmp) / "result"
            with (
                client.stream("GET", base + "/result") as response,
                part.open("xb") as file,
            ):
                response.raise_for_status()
                for chunk in response.iter_bytes():
                    file.write(chunk)
                file.flush()
                os.fsync(file.fileno())
            with part.open("rb") as file:
                check(file)
            os.link(part, path)
    # A lost acknowledgement can be retried even after server-side deletion.
    with path.open("rb") as file:
        check(file)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    client.post(
        base + "/ack", params={"checksum": status["checksum"]}
    ).raise_for_status()
