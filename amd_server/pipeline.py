"""One device owner. CPU pages wait on futures, never on device tensors."""

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, ProcessPoolExecutor
from contextlib import contextmanager
from threading import Event, Lock
from dataclasses import dataclass
import json
import multiprocessing
import os
from threading import Thread
from queue import Queue, Empty
import shutil
import time
from pathlib import Path

from . import journal, service
from .book import process_page
from .quality import PageError
from .document import pages

MiB = 1024**2
clock = time.perf_counter
log_lock = Lock()


def event(kind, **values):
    with log_lock:
        print(json.dumps(dict(event=kind, at=round(clock(), 4), **values)), flush=True)


def watch_parent():
    parent = multiprocessing.parent_process()

    def monitor():
        parent.join()
        os._exit(0)

    Thread(target=monitor, daemon=True).start()


def prepare(source, number):
    import cv2

    cv2.setNumThreads(1)
    start = clock()
    page = next(pages(source, only=number))
    return page, start, clock()


@dataclass
class Request:
    row: object
    number: int
    image: object
    limit: int
    retry: bool
    since: float
    result: Future

    @property
    def pixels(self):
        return self.image.width * self.image.height


@contextmanager
def shutdown_guard(queue):
    queue.stopping = Event()
    try:
        yield
    finally:
        queue.stopping.set()


class Reader:
    def __init__(self, queue, row, n):
        self.queue, self.row, self.n = queue, row, n
        self.retry = False

    def read(self, image, limit):
        reply = Future()
        self.queue.put(
            Request(self.row, self.n, image, limit, self.retry, clock(), reply)
        )
        while True:
            try:
                answer = reply.result(timeout=0.25)
                break
            except TimeoutError:
                if reply.done():
                    answer = reply.result()
                    break
                if self.queue.stopping.is_set():
                    raise InterruptedError
        self.retry = bool(answer["flags"])
        return answer


def page_job(cpu, queue, row, n, root, cache=None):
    if journal.load(row, n) is not None:
        event("reuse", task=row["id"], page=n)
        return
    try:
        if cache is not None:
            saved = cache.restore(n)
            if saved is not None:
                journal.save(row, n, saved)
                event("restore", task=row["id"], page=n)
                return
        page, start, end = cpu.submit(prepare, root / row["source"], n).result()
    finally:
        queue.prepared.put((row["id"], n))
    event("prepare", task=row["id"], page=n, start=start, end=end)
    result = process_page(Reader(queue, row, n), page, allow_partial=row["pages"] > 1)
    start = clock()
    journal.save(row, n, result)
    if cache is not None and not {"text_incomplete", "coverage_short"}.intersection(
        result.issues
    ):
        cache.mirror(row, n)
    event("save", task=row["id"], page=n, start=start, end=clock())


def package(row):
    from .worker import finish

    def records():
        for n in range(1, row["pages"] + 1):
            result = journal.load(row, n)
            if result is None:
                raise PageError(n, "lost_checkpoint")
            yield n, result

    finish(row, records())


def resident():
    try:
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    except ImportError:
        return None


def available():
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


class Policy:
    def __init__(self):
        self.batch = 2
        self.window = 6
        self.bytes = 192 * MiB
        self.good = 0
        self.parallel = 3
        self.pixels = 4_000_000
        self.last_owner = self.last_task = None
        self.lengths = {}

    def shrink(self):
        self.parallel = max(1, self.parallel - 1)
        self.batch = max(1, self.batch // 2)
        self.window = max(2, self.window // 2)
        self.bytes = max(128 * MiB, self.bytes // 2)
        self.good = 0

    def observe(self, busy, waiting, free):
        if free is not None and free < 1024 * MiB:
            self.shrink()
            return
        self.good += 1
        if self.good >= 4:
            self.good = 0
            if waiting > busy * 0.1:
                self.parallel = min(3, self.parallel + 1)
                self.window = min(16, self.window + 2)
                self.bytes = min(384 * MiB, self.bytes + 32 * MiB)
            if free is None or free > 3072 * MiB:
                self.batch = min(6, self.batch + 1)
            self.window = max(self.window, self.batch + 2)

    def choose(self, pending, free):
        now = clock()

        def rank(r):
            # Bounded priority for new work. Old retries eventually go first.
            return (
                now - r.since < 2,
                r.retry if now - r.since < 2 else False,
                r.row["owner"] == self.last_owner,
                r.row["id"] == self.last_task,
                r.since,
            )

        first = min(pending, key=rank)
        group = [first]
        pending.remove(first)
        self.last_owner, self.last_task = first.row["owner"], first.row["id"]
        if first.retry:
            return group
        cap = min(self.pixels, free // 512) if free is not None else self.pixels

        def estimate(r):
            return self.lengths.get(r.row["id"], min(1024, 32 + r.pixels // 1500))

        for r in sorted(pending, key=rank):
            if len(group) >= self.batch:
                break
            if r.limit != first.limit or r.retry:
                continue
            if max(estimate(first), estimate(r)) > 4 * min(
                estimate(first), estimate(r)
            ):
                continue
            if max(r.pixels, first.pixels) > 4 * min(r.pixels, first.pixels):
                continue
            if max(x.pixels for x in group + [r]) * (len(group) + 1) > cap:
                continue
            pending.remove(r)
            group.append(r)
        return group


def infer(engine, group, policy):
    start = clock()
    try:
        outputs = engine.read_batch([r.image for r in group], group[0].limit)
        if len(outputs) != len(group):
            raise ValueError("Batch cardinality")
    except Exception as exc:
        oom = isinstance(exc, MemoryError) or "out of memory" in str(exc).lower()
        if oom:
            policy.shrink()
        event("batch_error", count=len(group), oom=oom, error=type(exc).__name__)
        if len(group) == 1:
            group[0].result.set_exception(exc.with_traceback(None))
            if oom and hasattr(engine, "torch"):
                engine.torch.cuda.empty_cache()
            return False
    else:
        end = clock()
        for r, value in zip(group, outputs, strict=True):
            key = r.row["id"]
            length = max(1, value.get("tokens", 1))
            policy.lengths[key] = (policy.lengths.get(key, length) * 3 + length) / 4
            r.result.set_result(value)
        event(
            "gpu",
            start=start,
            end=end,
            items=[
                dict(
                    task=r.row["id"],
                    page=r.number,
                    attempt=r.row["attempt"],
                    retry=r.retry,
                    **{k: v for k, v in out.items() if k != "text"},
                )
                for r, out in zip(group, outputs, strict=True)
            ],
        )
        return True
    # Leave the except block to release traceback references before retrying.
    if oom and hasattr(engine, "torch"):
        engine.torch.cuda.empty_cache()
    mid = len(group) // 2
    infer(engine, group[:mid], policy)
    infer(engine, group[mid:], policy)
    return False


@dataclass
class Book:
    row: object
    next_page: int = 1
    active: int = 0
    error: Exception | None = None


def run(engine, *, until_idle=False, drain=lambda: False, caches=None):
    from .worker import claim, update

    policy = Policy()
    queue = Queue()
    queue.prepared = Queue()
    pending = []
    books = deque()
    jobs = {}
    packs = {}
    used = 0
    preparing = set()
    last = clock()
    poll = 0
    cuda = engine.torch.cuda if hasattr(engine, "torch") else None

    def free():
        return cuda.mem_get_info()[0] if cuda else None

    def failed(book, exc):
        event("failure", task=book.row["id"], error=type(exc).__name__)
        update(
            book.row,
            "state='failed',error=?,failedPage=?",
            (
                exc.reason if isinstance(exc, PageError) else type(exc).__name__,
                getattr(exc, "page", None),
            ),
        )

    def refill():
        nonlocal used
        while not queue.prepared.empty():
            preparing.discard(queue.prepared.get())
        skipped = 0
        while (
            len(jobs) < (1 if os.getenv("OCR_MANAGED") else policy.window)
            and len(preparing) < policy.parallel
            and skipped < len(books)
            and disk >= service.RESERVE
        ):
            b = books[0]
            books.rotate(-1)
            row = b.row
            size = (120 if row["source"].endswith(".img") else 12) * MiB
            if b.error or b.next_page > row["pages"] or used + size > policy.bytes:
                skipped += 1
                continue
            root = service.directory(row["id"])
            cache = caches.get(row["id"]) if caches else None
            future = writers.submit(page_job, cpu, queue, row, b.next_page, root, cache)
            future.page_key = (row["id"], b.next_page)
            preparing.add(future.page_key)
            jobs[future] = (b, size)
            used += size
            b.active += 1
            b.next_page += 1
            skipped = 0

    with (
        ProcessPoolExecutor(
            3, initializer=watch_parent, mp_context=multiprocessing.get_context("spawn")
        ) as cpu,
        ThreadPoolExecutor(16) as writers,
        ThreadPoolExecutor(2) as packers,
        shutdown_guard(queue),
    ):
        while True:
            while not queue.prepared.empty():
                preparing.discard(queue.prepared.get())
            for f in list(jobs):
                if f.done():
                    book, size = jobs.pop(f)
                    book.active -= 1
                    used -= size
                    preparing.discard(f.page_key)
                    if f.exception():
                        if book.error is None:
                            error = f.exception()
                            book.error = (
                                error
                                if isinstance(error, PageError)
                                else PageError(f.page_key[1], type(error).__name__)
                            )
            for f in list(packs):
                if f.done():
                    book = packs.pop(f)
                    if f.exception():
                        failed(book, f.exception())
                    else:
                        event("ready", task=book.row["id"], pages=book.row["pages"])
            for book in list(books):
                if not book.active and (
                    book.error or book.next_page > book.row["pages"]
                ):
                    books.remove(book)
                    policy.lengths.pop(book.row["id"], None)
                    if book.error:
                        failed(book, book.error)
                    else:
                        packs[packers.submit(package, book.row)] = book
            if clock() >= poll or not books:
                poll = clock() + 0.25
                with service.db() as c:
                    live = {
                        (r["id"], r["attempt"])
                        for r in c.execute(
                            "select id,attempt from tasks where state='running'"
                        )
                    }
                for b in books:
                    if (b.row["id"], b.row["attempt"]) not in live:
                        b.error = InterruptedError()
                while (
                    not drain()
                    and len(books) < (1 if os.getenv("OCR_MANAGED") else 8)
                    and len(packs) < 8
                ):
                    row = claim()
                    if row is None:
                        break
                    books.append(Book(row))
            if not books and not packs:
                if until_idle:
                    return
                time.sleep(0.2)
                last = clock()
                continue
            mem = available()
            disk = shutil.disk_usage(service.ROOT).free
            if (mem is not None and mem < 1024 * MiB) or disk < service.RESERVE:
                policy.shrink()
            if drain():
                if not jobs and not packs:
                    return
            else:
                refill()
            try:
                if not pending:
                    pending.append(queue.get(timeout=0.025))
                while len(pending) < len(jobs):
                    pending.append(
                        queue.get(timeout=0.008 if len(pending) < policy.batch else 0)
                    )
            except Empty:
                pass
            if not pending:
                continue
            with service.db() as c:
                live = {
                    (r["id"], r["attempt"])
                    for r in c.execute(
                        "select id,attempt from tasks where state='running'"
                    )
                }
            valid = {
                b.row["id"]
                for b in books
                if not b.error and (b.row["id"], b.row["attempt"]) in live
            }
            for r in list(pending):
                if r.row["id"] not in valid:
                    pending.remove(r)
                    r.result.set_exception(InterruptedError())
            if not pending:
                continue
            group = policy.choose(pending, free())
            if drain():
                if not jobs and not packs:
                    return
            else:
                refill()
            start = clock()
            ok = infer(engine, group, policy)
            end = clock()
            if ok:
                policy.observe(end - start, start - last, free())
            event(
                "schedule",
                wait=start - last,
                busy=end - start,
                window=policy.window,
                batch=policy.batch,
                inflight=used,
                budget=policy.bytes,
                freeGPU=free(),
                availableRAM=mem,
                peakWorkerRSS=resident(),
                parallel=policy.parallel,
                waitReason="backlog"
                if pending
                else ("disk" if disk < service.RESERVE else "preparation_or_commit"),
                diskFree=disk,
                queued=len(pending),
            )
            last = end
