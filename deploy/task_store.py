"""Versioned batch identities and durable progress; no inference dependencies."""
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

SCHEMA_VERSION = 1
CONFIG_VERSION = 1


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def identity(*parts):
    return hashlib.sha256(canonical(parts).encode("utf-8")).hexdigest()


def fingerprint(path):
    path = Path(path)
    before = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise SourceChanged(str(path))
    return {"sha256": digest.hexdigest(), "size": after.st_size, "mtime_ns": after.st_mtime_ns}


class SourceChanged(RuntimeError):
    pass


class OutputLock:
    """OS-owned advisory lock, acquired before any database mutation or scan."""
    def __init__(self, output):
        self.path = Path(output) / ".runner.lock"
        self.stream = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open("a+b", buffering=0)
        self.stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.stream.seek(1)
            owner = self.stream.read().decode("utf-8", "replace")
            self.stream.close()
            self.stream = None
            raise RuntimeError(f"Output directory locked: {owner}") from exc
        if self.path.stat().st_size == 0:
            self.stream.write(b" ")
        self.stream.seek(1)
        self.stream.truncate()
        self.stream.write(canonical({"pid": os.getpid(), "started": time.time()}).encode())
        self.stream.flush()
        return self

    def __exit__(self, *exc):
        if self.stream:
            self.stream.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
            finally:
                self.stream.close()
                self.stream = None


class TaskStore:
    """Caller holds OutputLock throughout this object's lifetime."""
    def __init__(self, path):
        path = Path(path)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        tables = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "tasks" in tables and "schema_version" not in tables:
            backup = path.with_name(path.name + f".legacy-{time.time_ns()}.bak")
            with closing(sqlite3.connect(str(backup))) as dest:
                self.conn.backup(dest)
            with self.conn:
                self.conn.execute("ALTER TABLE tasks RENAME TO legacy_tasks")
                self.conn.execute("UPDATE legacy_tasks SET status='legacy_unverified'")
        if "schema_version" in tables:
            version = self.conn.execute("SELECT version FROM schema_version").fetchone()
            if not version or version[0] != SCHEMA_VERSION:
                self.conn.close()
                raise RuntimeError("Unsupported progress database schema")
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS schema_version(version INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY, input_root TEXT NOT NULL,
          config_digest TEXT NOT NULL, config_json TEXT NOT NULL, created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS documents(run_id TEXT NOT NULL, document_id TEXT NOT NULL,
          src_path TEXT NOT NULL, rel_path TEXT NOT NULL, fingerprint_json TEXT NOT NULL,
          expected_pages INTEGER NOT NULL, is_current INTEGER NOT NULL DEFAULT 1,
          status TEXT NOT NULL DEFAULT 'pending', manifest_path TEXT,
          error_msg TEXT, PRIMARY KEY(run_id, document_id));
        CREATE TABLE IF NOT EXISTS tasks(task_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
          document_id TEXT NOT NULL, src_path TEXT NOT NULL, rel_path TEXT NOT NULL,
          file_type INTEGER NOT NULL, chunk_idx INTEGER NOT NULL, start_page INTEGER NOT NULL,
          end_page INTEGER NOT NULL, num_pages INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
          retries INTEGER NOT NULL DEFAULT 0, error_class TEXT, error_msg TEXT, elapsed_sec REAL,
          manifest_path TEXT, updated_at REAL);
        CREATE INDEX IF NOT EXISTS idx_tasks_run ON tasks(run_id, status);
        """)
        with self.conn:
            if not self.conn.execute("SELECT 1 FROM schema_version").fetchone():
                self.conn.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))

    def close(self):
        self.conn.close()

    def run(self, root, config):
        root = str(Path(root).resolve())
        config = {"config_version": CONFIG_VERSION, **config}
        rid = identity(root, config)
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO runs VALUES (?,?,?,?,?)",
                              (rid, root, identity(config), canonical(config), time.time()))
        return rid

    def add_document(self, rid, root, path, pages, file_type, chunk_pages, fp=None):
        path = Path(path).resolve()
        rel = path.relative_to(Path(root).resolve()).as_posix()
        fp = fp or fingerprint(path)
        did = identity(str(Path(root).resolve()), rel, fp["sha256"])
        with self.conn:
            self.conn.execute("UPDATE documents SET is_current=0 WHERE run_id=? AND rel_path=? AND document_id!=?", (rid, rel, did))
            self.conn.execute("INSERT OR IGNORE INTO documents(run_id,document_id,src_path,rel_path,fingerprint_json,expected_pages) VALUES(?,?,?,?,?,?)",
                              (rid, did, str(path), rel, canonical(fp), pages))
            self.conn.execute("UPDATE documents SET is_current=1, fingerprint_json=?, status=CASE WHEN status='source_changed' THEN 'pending' ELSE status END WHERE run_id=? AND document_id=?", (canonical(fp), rid, did))
            self.conn.execute("UPDATE tasks SET status='pending',retries=0,error_class=NULL,error_msg=NULL WHERE run_id=? AND document_id=? AND error_class='source_changed'", (rid, did))
            # Image containers (including multipage TIFF) are sent intact.
            stride = chunk_pages if file_type == 0 else max(pages, 1)
            for idx, start in enumerate(range(0, pages, stride)):
                end = min(start + stride, pages)
                tid = identity(rid, did, start, end)
                self.conn.execute("INSERT OR IGNORE INTO tasks(task_id,run_id,document_id,src_path,rel_path,file_type,chunk_idx,start_page,end_page,num_pages,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                  (tid, rid, did, str(path), rel, file_type, idx, start, end, end-start, time.time()))
        return did

    def tasks(self, rid, did=None):
        sql, params = "SELECT * FROM tasks WHERE run_id=?", [rid]
        if did is not None:
            sql += " AND document_id=?"
            params.append(did)
        return [dict(r) for r in self.conn.execute(sql + " ORDER BY rel_path,chunk_idx", params)]

    def documents(self, rid):
        return [dict(r) for r in self.conn.execute("SELECT * FROM documents WHERE run_id=? AND is_current=1 ORDER BY rel_path", (rid,))]

    def update_task(self, tid, status, **fields):
        allowed = {"retries", "error_class", "error_msg", "elapsed_sec", "manifest_path"}
        if fields.keys() - allowed:
            raise ValueError("Unknown task fields")
        fields.update(status=status, updated_at=time.time())
        with self.conn:
            self.conn.execute("UPDATE tasks SET " + ",".join(f"{key}=?" for key in fields) + " WHERE task_id=?", [*fields.values(), tid])

    def update_document(self, rid, did, status, manifest=None, error=None):
        with self.conn:
            self.conn.execute("UPDATE documents SET status=?,manifest_path=?,error_msg=? WHERE run_id=? AND document_id=?", (status, manifest, error, rid, did))

    def recover_running(self, rid):
        with self.conn:
            self.conn.execute("UPDATE tasks SET status='pending' WHERE run_id=? AND status='running'", (rid,))
            self.conn.execute("UPDATE documents SET status='pending' WHERE run_id=? AND status='finalizing'", (rid,))
