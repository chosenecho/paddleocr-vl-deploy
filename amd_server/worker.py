import hashlib
import tempfile
from pathlib import Path
import os
import time
from . import pipeline
from .book import publish, process_page
from .document import pages
from .engine import DeviceUnavailable, Engine
from .contract import Probe
from .service import init, db, directory
from . import service, journal


def claim():
    with db() as c:
        c.execute("begin immediate")
        return c.execute(
            """update tasks set state='running',attempt=attempt+1,updated=?
           where id=(select q.id from tasks q left join (
             select owner,count(*) as active from tasks where state='running' group by owner
           ) r on q.owner=r.owner where q.state='queued'
           order by coalesce(r.active,0),q.updated limit 1)
           returning *""",
            (time.time(),),
        ).fetchone()


def update(row, fields, params):
    with db() as c:
        cur = c.execute(
            "update tasks set "
            + fields
            + ",updated=? where id=? and state='running' and attempt=?",
            (*params, time.time(), row["id"], row["attempt"]),
        )
        return cur.rowcount == 1


def execute(engine, row):
    root = directory(row["id"])

    def records():
        for page in pages(root / row["source"]):
            result = journal.load(row, page.number)
            if result is None:
                print("compute", row["attempt"], page.number, flush=True)
                result = process_page(engine, page, allow_partial=row["pages"] > 1)
                journal.save(row, page.number, result)
            yield page.number, result

    finish(row, records())


def finish(row, records):
    root = directory(row["id"])
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        candidate = Path(tmp) / "checked.zip"
        reviews = publish(
            records, row["pages"], candidate, source={"sha256": row["digest"]}
        )
        with candidate.open("rb+") as f:
            checksum = hashlib.file_digest(f, "sha256").hexdigest()
            os.fsync(f.fileno())
        with db() as c:
            c.execute("begin immediate")
            if not c.execute(
                """update tasks set state='ready',done=pages,reviewPages=?,checksum=?,size=?,updated=?
                where id=? and state='running' and attempt=?""",
                (
                    reviews,
                    checksum,
                    candidate.stat().st_size,
                    time.time(),
                    row["id"],
                    row["attempt"],
                ),
            ).rowcount:
                raise InterruptedError
            os.replace(candidate, root / "result.zip")
    try:
        journal.clean(row["id"])
    except OSError:
        pass  # Durable ready state is also the janitor's retry record.


def record_probe(device=None, error=None):
    """Only publish a completed warmup or a sanitized failure for this release."""
    probe = Probe(
        version=Path.cwd().resolve().name,
        checkedAt=time.time(),
        device=device,
        error=error,
    )
    tmp = service.ROOT / "probe.tmp"
    tmp.write_text(probe.model_dump_json(), encoding="utf8")
    tmp.replace(service.ROOT / "probe.json")


def load_engine(directory):
    try:
        engine = Engine(directory)
    except Exception as exc:
        code = "model_load_failed"
        if isinstance(exc, DeviceUnavailable):
            code = "rocm_unavailable"
        elif isinstance(exc, FileNotFoundError):
            code = "model_files_missing"
        elif isinstance(exc, ImportError):
            code = "runtime_dependency_missing"
        elif isinstance(exc, MemoryError) or "out of memory" in str(exc).lower():
            code = "out_of_memory"
        record_probe(error=code)
        raise
    record_probe(device=engine.info)
    return engine


def run():

    init()
    lock = (service.ROOT / "worker.lock").open("a")
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with db() as c:
        c.execute("update tasks set state='queued' where state='running'")
    if os.getenv("OCR_MANAGED"):
        from . import scheduler
        import signal

        signal.signal(signal.SIGTERM, scheduler.stop)
        if scheduler.blocked():
            return
    engine = load_engine(os.environ["MODEL"])
    print("device ready", engine.info, flush=True)
    try:
        if os.getenv("OCR_MANAGED"):
            from .scheduler import session

            session(engine)
        else:
            pipeline.run(engine)
    finally:
        engine.close()


if __name__ == "__main__":
    run()
