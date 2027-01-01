"""Single task writer. Publish each immutable page before advancing progress."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
from . import service as s
from .quality import PageResult

FORMAT = 14


def digest(data):
    return hashlib.sha256(data).hexdigest()


def asset_name(name):
    prefix = "review-" if name.startswith("review/") else ""
    return prefix + Path(name).name


def save(row, n, result):
    text, images, issues = result[:3]
    root = s.directory(row["id"])
    suffix = f"{n}-{row['attempt']}"
    dest = root / suffix
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp) / "page"
        folder.mkdir()
        for name, data in images.items():
            (folder / asset_name(name)).write_bytes(data)
        data = json.dumps(
            dict(
                version=FORMAT,
                page=n,
                text=text,
                images={k: digest(v) for k, v in images.items()},
                issues=issues,
                evidence=getattr(result, "evidence", {}),
            )
        ).encode()
        (folder / "page.json").write_bytes(data)
        with s.db() as c:
            c.execute("begin immediate")
            if not c.execute(
                "update tasks set done=(select count(*) from checkpoint where task=? and page<>?)+1,updated=? where id=? and attempt=? and state='running'",
                (row["id"], n, time.time(), row["id"], row["attempt"]),
            ).rowcount:
                raise InterruptedError
            # A Windows indexer can briefly hold a newly written checkpoint.
            for attempt in range(5):
                try:
                    os.replace(folder, dest)
                    break
                except PermissionError as exc:
                    if getattr(exc, "winerror", None) not in (5, 32) or attempt == 4:
                        raise
                    time.sleep(0.02 * 2**attempt)
            c.execute(
                "insert or replace into checkpoint values(?,?,?,?)",
                (row["id"], n, suffix, digest(data)),
            )


def load(row, n):
    with s.db() as c:
        entry = c.execute(
            "select * from checkpoint where task=? and page=?", (row["id"], n)
        ).fetchone()
    if entry is None:
        return None
    return read_page(s.directory(row["id"]) / entry["folder"], n, entry["digest"])


def read_page(folder, n, expected_digest):
    try:
        data = (folder / "page.json").read_bytes()
        if digest(data) != expected_digest:
            return None
        record = json.loads(data)
        if (
            not isinstance(record, dict)
            or record.get("version") != FORMAT
            or record.get("page") != n
        ):
            return None
        hashes = record["images"]
        images = {}
        for name, expected in hashes.items():
            if not isinstance(name, str) or not name.startswith(
                (f"images/{n:06d}-", f"review/{n:06d}-")
            ):
                return None
            data = (folder / asset_name(name)).read_bytes()
            if digest(data) != expected:
                return None
            images[name] = data
        return PageResult(record["text"], images, record["issues"], record["evidence"])
    except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
        return None


class PageCache:
    """Mirror checked pages only. SQLite and the source stay on local disk."""

    def __init__(self, root, commit):
        from threading import Lock

        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.commit = commit
        self.lock = Lock()
        self.last_commit = None
        self.reused = 0

    def restore(self, n):
        folder = self.root / str(n)
        try:
            checksum = (folder / "sha256").read_text(encoding="ascii")
        except (FileNotFoundError, UnicodeError):
            return None
        result = read_page(folder, n, checksum)
        if result is not None and not {
            "text_incomplete",
            "coverage_short",
        }.intersection(result.issues):
            with self.lock:
                self.reused += 1
            return result
        return None

    def mirror(self, row, n):
        with s.db() as c:
            entry = c.execute(
                "select folder,digest from checkpoint where task=? and page=?",
                (row["id"], n),
            ).fetchone()
        with self.lock:
            dest = self.root / str(n)
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(s.directory(row["id"]) / entry["folder"], dest)
            # A partial copy has no completion marker and will be recomputed.
            (dest / "sha256").write_text(entry["digest"], encoding="ascii")
            if self.last_commit is None or time.monotonic() - self.last_commit >= 30:
                self.commit()
                self.last_commit = time.monotonic()


def lock_result(file, *, exclusive=False):
    # Linux locks disappear on process death. Windows open handles deny unlink.
    if os.name == "posix":
        import fcntl

        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(file, mode | fcntl.LOCK_NB)


def clean(id):
    with s.db() as c:
        c.execute("begin immediate")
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
                if p.name == "result.zip" and os.name == "posix":
                    with p.open("rb") as f:
                        lock_result(f, exclusive=True)
                        p.unlink()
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
            (now, now - s.RESULT_HOURS * 3600, now - 24 * 3600),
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
        try:
            if p.stat().st_mtime <= now - 3600:
                p.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
