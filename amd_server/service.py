"""One local API process and one independent device worker."""

import hashlib
import json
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
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from . import contract, journal

ROOT = Path(os.environ.get("OCR_ROOT", "ocr-data")).resolve()
MAX_BYTES = 512 * 1024**2
RESERVE = int(os.getenv("OCR_RESERVE_GIB", "1")) * 1024**3
RESULT_HOURS = int(os.getenv("OCR_RESULT_HOURS", "72"))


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
    if os.getenv("OCR_MANAGED") and not os.getenv("OCR_AUTH_FILE"):
        raise RuntimeError("Managed service requires an authorization file")
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with db() as c:
        c.execute("pragma journal_mode=WAL")
        c.execute("begin immediate")
        c.execute("""create table if not exists checkpoint(
          task text,page integer,folder text,digest text,primary key(task,page))""")
        c.execute("""create table if not exists tasks(
          id text primary key, owner text, submission text, digest text, source text,
          state text, updated real, pages integer, done integer default 0,
          attempt integer default 0, error text, size integer, checksum text,
          unique(owner,submission))""")
        columns = {r["name"] for r in c.execute("pragma table_info(tasks)")}
        for field in ("failedPage", "reviewPages"):
            if field not in columns:
                c.execute(f"alter table tasks add column {field} integer")


def actor(
    credentials: HTTPAuthorizationCredentials | None = Depends(
        HTTPBearer(auto_error=False)
    ),
):
    if not credentials or len(credentials.credentials) < 32:
        raise HTTPException(401, "Use a private random token of at least 32 characters")
    authorization = "Bearer " + credentials.credentials
    digest = hashlib.sha256(authorization.encode()).hexdigest()
    if os.getenv("OCR_AUTH_FILE"):
        owners = json.loads(Path(os.environ["OCR_AUTH_FILE"]).read_text())
        if not owners.get(digest):
            raise HTTPException(401, "Unknown credential")
        return owners[digest]
    return digest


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


app = FastAPI(
    lifespan=lifespan,
    title="PaddleOCR-VL Document Service",
    version="book-v1",
    description="[调用指南](/guide) · Submit raw documents, poll by task ID, download and verify the ZIP before acknowledgement.",
)


@app.get("/guide", response_class=PlainTextResponse)
def guide():
    return (Path(__file__).resolve().parents[1] / "docs" / "BOOK_API.md").read_text(
        encoding="utf8"
    )


@app.get("/health", response_model=contract.Health)
def health():
    with db() as c:
        c.execute("select id from tasks limit 1")
    return {"api": "ok"}


@app.get(
    "/capabilities", response_model=contract.Capabilities, responses=contract.errors()
)
def capabilities(who: str = Depends(actor)):
    return dict(
        protocol="book-v1",
        model="PaddleOCR-VL-1.8",
        inputTypes=list(contract.MEDIA),
        resultType="application/zip",
        backend="rocm-transformers",
        version=Path.cwd().resolve().name,
        **policy(),
    )


@app.get("/status", response_model=contract.Runtime, responses=contract.errors())
def runtime(who: str = Depends(actor)):
    try:
        with (ROOT / "worker.json").open() as stream:
            state = json.load(stream)["worker"]
            if not isinstance(state, str):
                raise ValueError("Invalid worker state")
            info = {"worker": state, "heartbeat": os.fstat(stream.fileno()).st_mtime}
        if time.time() - info["heartbeat"] > 90:
            info["worker"] = "offline"
    except (OSError, ValueError, KeyError, TypeError):
        info = {"worker": "offline"}
    with db() as c:
        info["queued"] = c.execute(
            "select count(*) from tasks where owner=? and state='queued'", (who,)
        ).fetchone()[0]
    try:
        probe = contract.Probe.model_validate_json((ROOT / "probe.json").read_bytes())
        if probe.version != Path.cwd().resolve().name:
            probe = None
    except (OSError, ValueError):
        probe = None
    loaded = (
        info["worker"] in ("warm", "running", "draining")
        and probe is not None
        and probe.device is not None
    )
    return dict(
        info, paused=(ROOT / "pause").exists(), modelLoaded=loaded, lastProbe=probe
    )


@app.post(
    "/control/{action}",
    response_model=contract.Runtime,
    responses=contract.errors(403, 404),
)
def control(action: str, who: str = Depends(actor)):
    if who != "home":
        raise HTTPException(403, "Operator only")
    if action == "pause":
        (ROOT / "pause").touch()
    elif action == "resume":
        (ROOT / "pause").unlink(missing_ok=True)
    else:
        raise HTTPException(404, "Unknown operation")
    return runtime(who)


@app.get("/tasks", response_model=list[contract.Summary], responses=contract.errors())
def listing(who: str = Depends(actor)):
    with db() as c:
        return [
            dict(r)
            for r in c.execute(
                "select id,submission,digest,state,done,pages,updated from tasks where owner=? order by updated desc",
                (who,),
            )
        ]


@app.get("/tasks/policy", response_model=contract.Policy)
def policy():
    return dict(
        maxBytes=MAX_BYTES, uploadIdleHours=1, failedHours=24, resultHours=RESULT_HOURS
    )


@app.post(
    "/tasks",
    status_code=202,
    response_model=contract.Accepted,
    openapi_extra=contract.UPLOAD,
    responses=contract.errors(409, 413, 415, 507),
)
async def submit(
    request: Request,
    who: str = Depends(actor),
    idempotency_key: str = Header(min_length=1, max_length=128),
):
    kind = request.headers.get("content-type", "")
    if kind not in contract.MEDIA:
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


@app.get("/tasks/{id}", response_model=contract.Task, responses=contract.errors(404))
def status(id: str, who: str = Depends(actor)):
    with db() as c:
        row = task(c, id, who)
        return {
            "expires": row["updated"] + RESULT_HOURS * 3600
            if row["state"] == "ready"
            else None,
            **{
                k: row[k]
                for k in (
                    "id",
                    "state",
                    "pages",
                    "done",
                    "size",
                    "checksum",
                    "error",
                    "failedPage",
                    "reviewPages",
                )
            },
        }


@app.get(
    "/tasks/{id}/result",
    response_class=StreamingResponse,
    responses={**contract.ARCHIVE, **contract.errors(404, 409)},
)
def download(id: str, who: str = Depends(actor)):
    with db() as c:
        c.execute("begin immediate")
        row = task(c, id, who)
        if (
            row["state"] != "ready"
            or time.time() >= row["updated"] + RESULT_HOURS * 3600
        ):
            raise HTTPException(409, "Not ready")
        try:
            file = (directory(id) / "result.zip").open("rb")
            journal.lock_result(file)
        except FileNotFoundError:
            raise HTTPException(409, "Result unavailable")

        def stream():
            with file:
                yield from iter(lambda: file.read(1024 * 1024), b"")

        class Download(StreamingResponse):
            async def __call__(self, scope, receive, send):
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    file.close()

        return Download(
            stream(),
            media_type="application/zip",
            headers={"Content-Length": str(row["size"])},
        )


@app.delete(
    "/tasks/{id}", response_model=contract.Confirmed, responses=contract.errors(404)
)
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


@app.post(
    "/tasks/{id}/retry",
    response_model=contract.Confirmed,
    responses=contract.errors(404, 409),
)
def retry(id: str, who: str = Depends(actor)):
    with db() as c:
        task(c, id, who)
        if not c.execute(
            "update tasks set state='queued',error=null,failedPage=null,updated=? where id=? and state='failed' and updated> ?",
            (time.time(), id, time.time() - 86400),
        ).rowcount:
            raise HTTPException(409, "Task not failed")
    return dict(ok=True)


@app.post(
    "/tasks/{id}/ack",
    response_model=contract.Confirmed,
    responses=contract.errors(404, 409),
)
def ack(id: str, checksum: str, who: str = Depends(actor)):
    with db() as c:
        c.execute("begin immediate")
        row = task(c, id, who)
        if row["state"] not in ("ready", "delivered") or row["checksum"] != checksum:
            raise HTTPException(409, "Wrong result")
        if row["state"] == "ready":
            if time.time() >= row["updated"] + RESULT_HOURS * 3600:
                raise HTTPException(409, "Expired")
            c.execute(
                "update tasks set state='delivered',updated=? where id=?",
                (time.time(), id),
            )
    with contextlib.suppress(OSError):
        journal.clean(id)
    return dict(ok=True)
