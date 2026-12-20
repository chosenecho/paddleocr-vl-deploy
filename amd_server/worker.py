import hashlib
import os
import time
import traceback
from .book import publish, process_page
from .document import pages
from .engine import Engine
from .service import init, db, directory
from . import service, journal


def claim():
    with db() as c:
        c.execute("begin immediate")
        return c.execute(
            """update tasks set state='running',attempt=attempt+1,updated=?
           where id=(select id from tasks where state='queued' order by updated limit 1)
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
    target = root / "result.zip"

    def records():
        for page in pages(root / row["source"]):
            result = journal.load(row, page.number)
            if result is None:
                print("compute", row["attempt"], page.number, flush=True)
                result = process_page(engine, page)
                journal.save(row, page.number, result)
            yield page.number, result

    publish(records(), row["pages"], target)
    with target.open("rb") as f:
        checksum = hashlib.file_digest(f, "sha256").hexdigest()
    if update(
        row,
        "state='ready',done=pages,checksum=?,size=?",
        (checksum, target.stat().st_size),
    ):
        journal.clean(row["id"])


def run():
    import fcntl

    init()
    lock = (service.ROOT / "worker.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with db() as c:
        c.execute("update tasks set state='queued' where state='running'")
    engine = Engine(os.environ["MODEL"])
    print("device ready", engine.info, flush=True)
    try:
        while True:
            row = claim()
            if row is None:
                time.sleep(0.25)
                continue
            try:
                execute(engine, row)
            except Exception as exc:
                traceback.print_exc()
                update(row, "state='failed',error=?", (type(exc).__name__,))
    finally:
        engine.close()


if __name__ == "__main__":
    run()
