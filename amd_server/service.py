"""One local API process and one independent device worker."""

import hashlib
import asyncio
import contextlib
import os
import shutil
import sqlite3
import time
import uuid
from contextlib import contextmanager, asynccontextmanager
from pathlib import Path

import pymupdf
from PIL import Image
from fastapi import FastAPI, Header, HTTPException, Request, Depends
from fastapi.responses import StreamingResponse
from . import journal

ROOT = Path(os.environ.get("OCR_ROOT", "ocr-data")).resolve()
MAX_BYTES = 512 * 1024**2
RESERVE = 1024**3


@contextmanager
def db():
    con = sqlite3.connect(ROOT / "tasks.sqlite", timeout=15)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


def init():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with db() as c:
        c.execute("pragma journal_mode=WAL")
        c.execute("""create table if not exists checkpoint(
          task text,page integer,folder text,digest text,primary key(task,page))""")
        c.execute("""create table if not exists tasks(
          id text primary key, owner text, submission text, digest text, source text,
          state text, updated real, pages integer, done integer default 0,
          attempt integer default 0, error text, size integer, checksum text,
          unique(owner,submission))""")


def actor(authorization: str = Header("")):
    if not authorization.startswith("Bearer ") or len(authorization) < 39:
        raise HTTPException(401, "Use a private random token of at least 32 characters")
    return hashlib.sha256(authorization.encode()).hexdigest()


def task(c, id, who):
    row = c.execute("select * from tasks where id=? and owner=?", (id, who)).fetchone()
    if not row:
        raise HTTPException(404, "Unknown task")
    return row


def inspect(path, name):
    try:
        if name.endswith(".pdf"):
            with path.open("rb") as stream:
                if b"%PDF-" not in stream.read(1024):
                    raise ValueError
            with pymupdf.open(path, filetype="pdf") as doc:
                if doc.needs_pass or not doc.is_pdf or not len(doc):
                    raise ValueError
                return len(doc)
        with Image.open(path) as im:
            if im.width * im.height > 40_000_000 or getattr(im, "n_frames", 1) != 1:
                raise ValueError
            im.verify()
            return 1
    except Exception as exc:
        raise HTTPException(422, "Invalid, encrypted or unsupported document") from exc


def directory(id):
    return ROOT / id


def upload(path, source, who, key, digest, count):
    with db() as c:
        c.execute("begin immediate")
        old = c.execute(
            "select * from tasks where owner=? and submission=?", (who, key)
        ).fetchone()
        if old:
            if old["digest"] != digest:
                raise HTTPException(409, "Submission key reused with different content")
            return old["id"]
        id = uuid.uuid4().hex
        dest = directory(id)
        dest.mkdir()
        os.replace(path, dest / source)
        c.execute(
            """insert into tasks(id,owner,submission,digest,source,state,updated,pages)
                     values(?,?,?,?,?,'queued',?,?)""",
            (id, who, key, digest, source, time.time(), count),
        )
    return id


@asynccontextmanager
async def lifespan(app):
    init()

    async def janitor():
        while True:
            with contextlib.suppress(OSError, sqlite3.Error):
                await asyncio.to_thread(journal.sweep)
            await asyncio.sleep(30)

    job = asyncio.create_task(janitor())
    try:
        yield
    finally:
        job.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await job


app = FastAPI(lifespan=lifespan)


@app.get("/tasks/policy")
def policy():
    return dict(maxBytes=MAX_BYTES, uploadIdleHours=1, failedHours=24, resultHours=72)


@app.post("/tasks", status_code=202)
async def submit(
    request: Request,
    who: str = Depends(actor),
    idempotency_key: str = Header(min_length=1, max_length=128),
):
    kind = request.headers.get("content-type", "")
    if kind not in ("application/pdf", "image/png", "image/jpeg"):
        raise HTTPException(415, "Expected PDF, PNG or JPEG")
    name = "source.pdf" if kind == "application/pdf" else "source.img"
    temp = ROOT / (uuid.uuid4().hex + ".upload")
    digest = hashlib.sha256()
    try:
        with temp.open("xb") as f:
            async for chunk in request.stream():
                if f.tell() + len(chunk) > MAX_BYTES:
                    raise HTTPException(413, "File too large")
                if shutil.disk_usage(ROOT).free < RESERVE + len(chunk):
                    raise HTTPException(507, "Insufficient space")
                f.write(chunk)
                digest.update(chunk)
            f.flush()
            os.fsync(f.fileno())
        count = inspect(temp, name)
        return dict(
            id=upload(temp, name, who, idempotency_key, digest.hexdigest(), count)
        )
    finally:
        temp.unlink(missing_ok=True)


@app.get("/tasks/{id}")
def status(id: str, who: str = Depends(actor)):
    with db() as c:
        row = task(c, id, who)
        return {
            "expires": row["updated"] + 72 * 3600 if row["state"] == "ready" else None,
            **{
                k: row[k]
                for k in ("id", "state", "pages", "done", "size", "checksum", "error")
            },
        }


@app.get("/tasks/{id}/result")
def download(id: str, who: str = Depends(actor)):
    with db() as c:
        row = task(c, id, who)
        if row["state"] != "ready" or time.time() >= row["updated"] + 72 * 3600:
            raise HTTPException(409, "Not ready")
        try:
            file = (directory(id) / "result.zip").open("rb")
        except FileNotFoundError:
            raise HTTPException(409, "Result unavailable")

        def stream():
            with file:
                yield from iter(lambda: file.read(1024 * 1024), b"")

        return StreamingResponse(
            stream(),
            media_type="application/zip",
            headers={"Content-Length": str(row["size"])},
        )


@app.delete("/tasks/{id}")
def cancel(id: str, who: str = Depends(actor)):
    with db() as c:
        c.execute("begin immediate")
        row = task(c, id, who)
        if row["state"] not in ("delivered", "cancelled", "expired"):
            c.execute(
                "update tasks set state='cancelled',updated=? where id=?",
                (time.time(), id),
            )
    with contextlib.suppress(OSError):
        journal.clean(id)
    return dict(ok=True)


@app.post("/tasks/{id}/retry")
def retry(id: str, who: str = Depends(actor)):
    with db() as c:
        task(c, id, who)
        if not c.execute(
            "update tasks set state='queued',error=null,updated=? where id=? and state='failed'",
            (time.time(), id),
        ).rowcount:
            raise HTTPException(409, "Task not failed")
    return dict(ok=True)


@app.post("/tasks/{id}/ack")
def ack(id: str, checksum: str, who: str = Depends(actor)):
    with db() as c:
        c.execute("begin immediate")
        row = task(c, id, who)
        if row["state"] not in ("ready", "delivered") or row["checksum"] != checksum:
            raise HTTPException(409, "Wrong result")
        if row["state"] == "ready":
            c.execute(
                "update tasks set state='delivered',updated=? where id=?",
                (time.time(), id),
            )
    with contextlib.suppress(OSError):
        journal.clean(id)
    return dict(ok=True)
