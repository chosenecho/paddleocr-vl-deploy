"""Bounded async admission and lifecycle for a single spawn process pool."""
from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
import inspect
import json
import logging
import multiprocessing as mp
import os
import queue
from typing import Callable


class PoolUnavailable(RuntimeError):
    """Pool is starting, draining, closed, or broken."""


class QueueFull(PoolUnavailable):
    """All execution slots and waiting places are occupied."""


class QueueTimeout(PoolUnavailable):
    """The request expired before submission to the executor."""


_startup_release = None


def _initialize_and_report(initializer, initargs, reports, release):
    global _startup_release
    _startup_release = release
    try:
        if initializer is not None:
            initializer(*initargs)
    except BaseException as exc:
        reports.put((os.getpid(), False, repr(exc)))
        raise
    reports.put((os.getpid(), True, None))


def _hold_startup_slot():
    _startup_release.wait()


@dataclass(eq=False)
class _Request:
    fn: Callable
    args: tuple
    kwargs: dict
    result: asyncio.Future
    enqueued: float
    timer: asyncio.TimerHandle | None = None
    started: float | None = None

    def log(self, event, **details):
        if not self.args or not isinstance(self.args[0], dict):
            return
        now = asyncio.get_running_loop().time()
        start = self.started if self.started is not None else now
        logging.getLogger("ocr.pool").info(json.dumps({
            "event": event, "logId": self.args[0].get("logId"), "queueSec": start - self.enqueued,
            "executionSec": now - start, **details,
        }))


class WorkerPool:
    """Manage a fixed-size spawn ProcessPoolExecutor with bounded async queue."""

    def __init__(
        self,
        config=None,
        max_workers: int = 1,
        initializer=None,
        initargs=None,
        *,
        max_queued_requests: int | None = None,
        queue_timeout_sec: float = 30.0,
        startup_timeout_sec: float = 300.0,
        shutdown_grace_sec: float = 120.0,
        on_broken=None,
        monitor_interval_sec: float = 0.05,
    ):
        if max_workers < 1:
            raise ValueError("max_workers must be positive")
        if max_queued_requests is None:
            max_queued_requests = 2 * max_workers
        if max_queued_requests < 0:
            raise ValueError("max_queued_requests must be nonnegative")
        if min(queue_timeout_sec, startup_timeout_sec, shutdown_grace_sec) < 0:
            raise ValueError("timeouts must be nonnegative")

        self.max_workers = max_workers
        self.max_queued_requests = max_queued_requests
        self.queue_timeout_sec = queue_timeout_sec
        self.startup_timeout_sec = startup_timeout_sec
        self.shutdown_grace_sec = shutdown_grace_sec
        self._initializer = initializer
        self._initargs = tuple(initargs if initargs is not None else (() if config is None else (config,)))
        self._on_broken = on_broken
        self._interval = monitor_interval_sec

        self._state = "new"
        self._failure: str | None = None
        self._executor: ProcessPoolExecutor | None = None
        self._reports = None
        self._release = None
        self._monitor: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: deque[_Request] = deque()
        self._running: dict = {}
        self._pids: set[int] = set()
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def ready(self) -> bool:
        return self._state == "ready"

    async def start(self) -> None:
        if self._state != "new":
            raise PoolUnavailable("pool can only be started once")
        self._loop = asyncio.get_running_loop()
        self._state = "starting"
        ctx = mp.get_context("spawn")
        self._reports = ctx.Queue()
        self._release = ctx.Event()
        try:
            self._executor = ProcessPoolExecutor(
                max_workers=self.max_workers,
                mp_context=ctx,
                initializer=_initialize_and_report,
                initargs=(self._initializer, self._initargs, self._reports, self._release),
            )
            bootstrap = [self._executor.submit(_hold_startup_slot) for _ in range(self.max_workers)]
            deadline = self._loop.time() + self.startup_timeout_sec
            while len(self._pids) < self.max_workers:
                self._read_reports()
                if self._failure:
                    raise PoolUnavailable(self._failure)
                failure = self._worker_failure()
                if failure:
                    raise PoolUnavailable(failure)
                if len(self._pids) >= self.max_workers:
                    break
                if self._loop.time() >= deadline:
                    raise PoolUnavailable("worker initialization timed out")
                await asyncio.sleep(self._interval)
            self._release.set()
            remaining = max(0.0, deadline - self._loop.time())
            await asyncio.wait_for(asyncio.gather(*(asyncio.wrap_future(f) for f in bootstrap)), remaining)
            self._state = "ready"
            self._monitor = asyncio.create_task(self._watch_workers())
        except BaseException as exc:
            self._break(str(exc) or type(exc).__name__)
            self._release.set()
            self._shutdown_executor()
            self._close_reports()
            if isinstance(exc, (PoolUnavailable, asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            raise PoolUnavailable(self._failure) from exc

    def _read_reports(self) -> None:
        while self._reports is not None:
            try:
                pid, ok, error = self._reports.get_nowait()
            except queue.Empty:
                return
            if not ok:
                self._break(f"worker {pid} initialization failed: {error}")
            else:
                self._pids.add(pid)

    def _worker_failure(self) -> str | None:
        if getattr(self._executor, "_broken", False):
            return "process pool is broken"
        for proc in tuple((getattr(self._executor, "_processes", None) or {}).values()):
            if proc.exitcode is not None:
                return f"worker {proc.pid} exited ({proc.exitcode})"
        return None

    async def _watch_workers(self) -> None:
        while self._state in ("ready", "draining"):
            await asyncio.sleep(self._interval)
            self._read_reports()
            failure = self._worker_failure()
            if failure:
                self._break(failure)
                return

    def _break(self, reason: str) -> None:
        if self._failure is not None:
            return
        self._failure = reason
        self._state = "broken"
        while self._queue:
            req = self._queue.popleft()
            if req.timer:
                req.timer.cancel()
            if not req.result.done():
                req.result.set_exception(PoolUnavailable(reason))
        for req in self._running.values():
            if not req.result.done():
                req.result.set_exception(PoolUnavailable(reason))
        self._update_idle()
        if self._on_broken is not None:
            try:
                result = self._on_broken(reason)
                if inspect.isawaitable(result):
                    asyncio.create_task(result)
            except Exception as exc:
                self._loop.call_exception_handler({"message": "on_broken callback failed", "exception": exc})

    async def submit(self, fn, *args, **kwargs):
        if not self.ready:
            raise PoolUnavailable(self._failure or f"pool is {self._state}")
        if len(self._running) >= self.max_workers and len(self._queue) >= self.max_queued_requests:
            raise QueueFull("worker waiting queue is full")
        loop = asyncio.get_running_loop()
        req = _Request(fn, args, kwargs, loop.create_future(), loop.time())
        self._idle.clear()
        if len(self._running) < self.max_workers:
            self._dispatch(req)
        else:
            self._queue.append(req)
            req.timer = self._loop.call_later(self.queue_timeout_sec, self._expire, req)
        try:
            return await asyncio.shield(req.result)
        except asyncio.CancelledError:
            req.log("pool_request_cancelled")
            if req in self._queue:
                self._queue.remove(req)
                if req.timer:
                    req.timer.cancel()
            if req.result.done() and not req.result.cancelled():
                req.result.exception()
            req.result.cancel()
            self._update_idle()
            raise

    def _expire(self, req: _Request) -> None:
        if req not in self._queue:
            return
        self._queue.remove(req)
        req.log("pool_request_rejected", reason="queue_timeout")
        req.result.set_exception(QueueTimeout("worker queue wait timed out"))
        self._update_idle()

    def _dispatch(self, req: _Request) -> None:
        if req.timer:
            req.timer.cancel()
        try:
            req.started = self._loop.time()
            future = self._executor.submit(req.fn, *req.args, **req.kwargs)
        except Exception as exc:
            req.result.set_exception(PoolUnavailable(str(exc)))
            self._break(f"executor submission failed: {exc}")
            return
        self._running[future] = req
        future.add_done_callback(lambda f: self._loop.call_soon_threadsafe(self._finished, f))

    def _finished(self, future) -> None:
        req = self._running.pop(future)
        try:
            result = future.result()
        except BaseException as exc:
            req.log("pool_request_failed", errorType=type(exc).__name__)
            if isinstance(exc, BrokenProcessPool):
                self._break(str(exc))
            if not req.result.done():
                req.result.set_exception(exc)
        else:
            data = result.get("result") if isinstance(result, dict) else None
            req.log("pool_request_complete", workerPid=data.get("workerPid") if isinstance(data, dict) else None)
            if not req.result.done():
                req.result.set_result(result)
        while self._queue and len(self._running) < self.max_workers and self._state in ("ready", "draining"):
            waiting = self._queue.popleft()
            if self._loop.time() - waiting.enqueued >= self.queue_timeout_sec:
                if waiting.timer:
                    waiting.timer.cancel()
                waiting.result.set_exception(QueueTimeout("worker queue wait timed out"))
            else:
                self._dispatch(waiting)
        self._update_idle()

    def _update_idle(self) -> None:
        if not self._queue and not self._running:
            self._idle.set()

    def snapshot(self) -> dict:
        return {
            "state": self._state,
            "ready": self.ready,
            "failure": self._failure,
            "max_workers": self.max_workers,
            "max_queued_requests": self.max_queued_requests,
            "queued": len(self._queue),
            "running": len(self._running),
            "worker_pids": sorted(self._pids),
        }

    def _shutdown_executor(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _close_reports(self) -> None:
        if self._reports is not None:
            self._reports.close()
            self._reports.cancel_join_thread()
            self._reports = None

    async def close(self, grace_sec: float | None = None) -> bool:
        if self._state == "closed":
            return not self._running
        if self._state != "broken":
            self._state = "draining"
        drained = True
        try:
            await asyncio.wait_for(self._idle.wait(), self.shutdown_grace_sec if grace_sec is None else grace_sec)
        except asyncio.TimeoutError:
            drained = False
            while self._queue:
                req = self._queue.popleft()
                if req.timer:
                    req.timer.cancel()
                if not req.result.done():
                    req.result.set_exception(PoolUnavailable("pool shutdown grace expired"))
        finally:
            self._state = "closed"
            if self._monitor is not None:
                self._monitor.cancel()
                await asyncio.gather(self._monitor, return_exceptions=True)
            # Uvicorn can re-raise SIGTERM immediately after lifespan shutdown.
            # Give the executor time to send its sentinels and reap GPU workers.
            workers = tuple((getattr(self._executor, "_processes", None) or {}).values())
            self._shutdown_executor()
            self._close_reports()
            if drained and workers:
                deadline = asyncio.get_running_loop().time() + 5
                while any(p.exitcode is None for p in workers):
                    if asyncio.get_running_loop().time() >= deadline:
                        for proc in workers:
                            if proc.exitcode is None:
                                proc.terminate()
                        drained = False
                        break
                    await asyncio.sleep(0.05)
        return drained
