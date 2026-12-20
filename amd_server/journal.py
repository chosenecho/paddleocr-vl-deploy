"""Single task writer. Publish each immutable page before advancing progress."""

import hashlib
import json
import os
import shutil
import tempfile
import time
from . import service as s


def digest(data):
    return hashlib.sha256(data).hexdigest()


def save(row, n, result):
    text, images, issues = result
    root = s.directory(row["id"])
    suffix = f"{n}-{row['attempt']}"
    dest = root / suffix
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        from pathlib import Path

        folder = Path(tmp) / "page"
        folder.mkdir()
        for name, data in images.items():
            (folder / Path(name).name).write_bytes(data)
        data = json.dumps(
            [text, {k: digest(v) for k, v in images.items()}, issues]
        ).encode()
        (folder / "page.json").write_bytes(data)
        with s.db() as c:
            c.execute("begin immediate")
            if not c.execute(
                "update tasks set done=?,updated=? where id=? and attempt=? and state='running'",
                (n, time.time(), row["id"], row["attempt"]),
            ).rowcount:
                raise InterruptedError
            os.replace(folder, dest)
            c.execute(
                "insert or replace into checkpoint values(?,?,?,?)",
                (row["id"], n, suffix, digest(data)),
            )


def load(row, n):
    from pathlib import Path

    with s.db() as c:
        entry = c.execute(
            "select * from checkpoint where task=? and page=?", (row["id"], n)
        ).fetchone()
    if entry is None:
        return None
    folder = s.directory(row["id"]) / entry["folder"]
    try:
        data = (folder / "page.json").read_bytes()
        if digest(data) != entry["digest"]:
            return None
        text, hashes, issues = json.loads(data)
        images = {}
        for name, expected in hashes.items():
            data = (folder / Path(name).name).read_bytes()
            if digest(data) != expected:
                return None
            images[name] = data
        return text, images, issues
    except FileNotFoundError:
        return None


def clean(id):
    with s.db() as c:
        row = c.execute("select * from tasks where id=?", (id,)).fetchone()
        if not row or row["state"] not in (
            "ready",
            "delivered",
            "cancelled",
            "expired",
        ):
            return
        root = s.directory(id)
        if root.exists():
            if row["state"] == "ready" and not (root / "result.zip").is_file():
                return
            for p in root.iterdir():
                if p.name == "result.zip" and row["state"] == "ready":
                    continue
                if p.is_dir():
                    shutil.rmtree(p)
                else:
                    p.unlink(missing_ok=True)
            if row["state"] != "ready":
                root.rmdir()
        c.execute("delete from checkpoint where task=?", (id,))


def sweep(now=None):
    now = time.time() if now is None else now
    with s.db() as c:
        c.execute(
            """update tasks set state='expired',updated=? where
                    (state='ready' and updated<=?) or (state='failed' and updated<=?)""",
            (now, now - 72 * 3600, now - 24 * 3600),
        )
        rows = c.execute(
            "select id,updated,state from tasks where state in ('ready','delivered','cancelled','expired')"
        ).fetchall()
    for row in rows:
        try:
            clean(row["id"])
        except OSError:
            continue
        if row["state"] != "ready" and row["updated"] < now - 86400:
            with s.db() as c:
                c.execute(
                    "delete from tasks where id=? and state=?",
                    (row["id"], row["state"]),
                )
    for p in s.ROOT.glob("*.upload"):
        if p.stat().st_mtime <= now - 3600:
            p.unlink(missing_ok=True)
