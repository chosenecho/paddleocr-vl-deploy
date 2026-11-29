"""Bounded async admission and lifecycle for a single spawn process pool.

Call all public methods on the same event loop. Caller cancellation only removes
waiting work; submitted work owns its slot until the concurrent future finishes.
There is deliberately no replacement pool after a failure.
"""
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
from typing import Any, Callable

logger = logging.getLogger('ocr.pool')


class PoolUnavailable(RuntimeError):
    """Pool is starting, draining, closed, or broken."""


class QueueFull(PoolUnavailable):
    """All execution slots and waiting places are occupied."""


class QueueTimeout(PoolUnavailable):
    """The request expired before submission to the executor."""


def _initialize(initializer, initargs, reports):
    try:
        if initializer is not None:
            initializer(*initargs)
    except BaseException as exc:
        reports.put((os.getpid(), False, repr(exc)))
        raise
    reports.put((os.getpid(), True, None))


_startup_release = None


def _initialize_and_report(initializer, initargs, reports, release):
    global _startup_release
    _startup_release = release
    _initialize(initializer, initargs, reports)


def _hold_startup_slot():
    _startup_release.wait()


@dataclass(eq=False)
class _Request:
    fn: Callable
    args: tuple
    kwargs: dict
    result: asyncio.Future
    enqueued: float
    started: float | None = None
    timer: asyncio.TimerHandle | None = None


class WorkerPool:
    """Hide admission, worker readiness, cancellation, metrics and async drain.

    executor_factory accepts ProcessPoolExecutor keyword arguments. The injected
    factory is also given the reporting initializer and its arguments, allowing
    CPU-only adapters to report distinct ready PIDs without loading GPU models.
    A worker_health_check(executor) -> str | None may override process checking.
    on_broken(reason) runs once on the event loop; it may return an awaitable.
    """

    def __init__(self, config=None, max_workers=1, initializer=None, initargs=None,
                 *, max_queued_requests=None, queue_timeout_sec=30.0,
                 startup_timeout_sec=300.0, shutdown_grace_sec=120.0,
                 on_broken=None, executor_factory=ProcessPoolExecutor,
                 worker_health_check=None, monitor_interval_sec=0.05):
        if max_workers < 1:
            raise ValueError('max_workers must be positive')
        if max_queued_requests is None:
            max_queued_requests = 2 * max_workers
        if max_queued_requests < 0:
            raise ValueError('max_queued_requests must be nonnegative')
        if min(queue_timeout_sec, startup_timeout_sec, shutdown_grace_sec) < 0:
            raise ValueError('timeouts must be nonnegative')
        self.max_workers = max_workers
        self.max_queued_requests = max_queued_requests
        self.queue_timeout_sec = queue_timeout_sec
        self.startup_timeout_sec = startup_timeout_sec
        self.shutdown_grace_sec = shutdown_grace_sec
        self._initializer = initializer
        self._initargs = tuple(initargs if initargs is not None else (() if config is None else (config,)))
        self._factory = executor_factory
        self._health_check = worker_health_check
        self._on_broken = on_broken
        self._interval = monitor_interval_sec
        self._state = 'new'
        self._failure = None
        self._executor = None
        self._reports = None
        self._release = None
        self._monitor = None
        self._loop = None
        self._queue = deque()
        self._running = {}
        self._pids = set()
        self._idle = asyncio.Event()
        self._idle.set()
        self._counts = dict(completed=0, failed=0, rejected=0, queue_full=0,
                            queue_timeouts=0, cancelled=0)
        self._timing = dict(queue_count=0, queue_total_sec=0.0, queue_max_sec=0.0,
                            execution_count=0, execution_total_sec=0.0, execution_max_sec=0.0)

    @property
    def ready(self):
        return self._state == 'ready'

    async def start(self):
        if self._state != 'new':
            raise PoolUnavailable('pool can only be started once')
        self._loop = asyncio.get_running_loop()
        self._state = 'starting'
        ctx = mp.get_context('spawn')
        self._reports = ctx.Queue()
        self._release = ctx.Event()
        try:
            self._executor = self._factory(
                max_workers=self.max_workers, mp_context=ctx,
                initializer=_initialize_and_report,
                initargs=(self._initializer, self._initargs, self._reports, self._release))
            # Each holding task triggers one lazily spawned process. Readiness is
            # proved exclusively by distinct initializer reports below.
            bootstrap = [self._executor.submit(_hold_startup_slot)
                         for _ in range(self.max_workers)]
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
                    raise PoolUnavailable('worker initialization timed out')
                await asyncio.sleep(self._interval)
            self._release.set()
            remaining = max(0.0, deadline - self._loop.time())
            await asyncio.wait_for(asyncio.gather(*(asyncio.wrap_future(f) for f in bootstrap)), remaining)
            self._state = 'ready'
            self._monitor = asyncio.create_task(self._watch_workers())
        except BaseException as exc:
            self._break(str(exc) or type(exc).__name__)
            self._release.set()
            self._shutdown_executor()
            self._close_reports()
            if isinstance(exc, (PoolUnavailable, asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            raise PoolUnavailable(self._failure) from exc

    def _read_reports(self):
        while self._reports is not None:
            try:
                pid, ok, error = self._reports.get_nowait()
            except queue.Empty:
                return
            if not ok:
                self._break('worker %s initialization failed: %s' % (pid, error))
            else:
                self._pids.add(pid)

    def _worker_failure(self):
        if self._health_check is not None:
            return self._health_check(self._executor)
        # ProcessPoolExecutor has no public process-liveness interface. Keep the
        # implementation-specific inspection localized here.
        if getattr(self._executor, '_broken', False):
            return 'process pool is broken'
        for proc in tuple((getattr(self._executor, '_processes', None) or {}).values()):
            if proc.exitcode is not None:
                return 'worker %s exited (%s)' % (proc.pid, proc.exitcode)
        return None

    async def _watch_workers(self):
        while self._state in ('ready', 'draining'):
            await asyncio.sleep(self._interval)
            self._read_reports()
            failure = self._worker_failure()
            if failure:
                self._break(failure)
                return

    def _break(self, reason):
        if self._failure is not None:
            return
        self._failure = reason
        self._state = 'broken'
        while self._queue:
            req = self._queue.popleft()
            if req.timer:
                req.timer.cancel()
            if not req.result.done():
                req.result.set_exception(PoolUnavailable(reason))
        # Callers should receive failure promptly, but running slots still stay
        # occupied until their actual concurrent futures complete.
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
                self._loop.call_exception_handler({'message': 'on_broken callback failed', 'exception': exc})

    def _log_request(self, req, event, **details):
        # OCR payloads carry correlation without consuming submit kwargs, which
        # belong to the submitted callable. Other pool users need no metadata.
        payload = req.args[0] if req.args and isinstance(req.args[0], dict) else {}
        now = asyncio.get_running_loop().time()
        logger.info(json.dumps({"event": event, "logId": payload.get("logId"),
                                "queueSec": (req.started if req.started is not None else now) - req.enqueued,
                                "executionSec": now - req.started if req.started is not None else 0,
                                **details}))

    async def submit(self, fn, *args, **kwargs):
        req = _Request(fn, args, kwargs, asyncio.get_running_loop().create_future(), asyncio.get_running_loop().time())
        if not self.ready:
            self._log_request(req, 'pool_request_rejected', reason='unavailable')
            self._counts['rejected'] += 1
            raise PoolUnavailable(self._failure or 'pool is ' + self._state)
        if len(self._running) >= self.max_workers and len(self._queue) >= self.max_queued_requests:
            self._counts['rejected'] += 1
            self._counts['queue_full'] += 1
            self._log_request(req, 'pool_request_rejected', reason='queue_full')
            raise QueueFull('worker waiting queue is full')
        self._idle.clear()
        if len(self._running) < self.max_workers:
            self._dispatch(req)
        else:
            self._queue.append(req)
            req.timer = self._loop.call_later(self.queue_timeout_sec, self._expire, req)
        try:
            return await asyncio.shield(req.result)
        except asyncio.CancelledError:
            self._log_request(req, 'pool_request_cancelled', running=req.started is not None)
            self._counts['cancelled'] += 1
            if req in self._queue:
                self._queue.remove(req)
                if req.timer:
                    req.timer.cancel()
            # Consume a finished exception if cancellation raced completion.
            if req.result.done() and not req.result.cancelled():
                req.result.exception()
            req.result.cancel()
            self._update_idle()
            raise

    def _expire(self, req):
        if req not in self._queue:
            return
        self._queue.remove(req)
        self._counts['queue_timeouts'] += 1
        self._counts['rejected'] += 1
        self._log_request(req, 'pool_request_rejected', reason='queue_timeout')
        req.result.set_exception(QueueTimeout('worker queue wait timed out'))
        self._update_idle()

    def _record_time(self, prefix, seconds):
        self._timing[prefix + '_count'] += 1
        self._timing[prefix + '_total_sec'] += seconds
        self._timing[prefix + '_max_sec'] = max(self._timing[prefix + '_max_sec'], seconds)

    def _dispatch(self, req):
        if req.timer:
            req.timer.cancel()
        req.started = self._loop.time()
        self._record_time('queue', req.started - req.enqueued)
        try:
            future = self._executor.submit(req.fn, *req.args, **req.kwargs)
        except Exception as exc:
            self._counts['failed'] += 1
            req.result.set_exception(PoolUnavailable(str(exc)))
            self._break('executor submission failed: ' + str(exc))
            return
        self._running[future] = req
        future.add_done_callback(lambda f: self._loop.call_soon_threadsafe(self._finished, f))

    def _finished(self, future):
        req = self._running.pop(future)
        self._record_time('execution', self._loop.time() - req.started)
        try:
            result = future.result()
        except BaseException as exc:
            self._log_request(req, 'pool_request_failed', errorType=type(exc).__name__)
            self._counts['failed'] += 1
            if isinstance(exc, BrokenProcessPool):
                self._break(str(exc))
            if not req.result.done():
                req.result.set_exception(exc)
        else:
            worker_pid = result.get('result', {}).get('workerPid') if isinstance(result, dict) and isinstance(result.get('result'), dict) else None
            self._log_request(req, 'pool_request_complete', workerPid=worker_pid)
            self._counts['completed'] += 1
            if not req.result.done():
                req.result.set_result(result)
        while self._queue and len(self._running) < self.max_workers and self._state in ('ready', 'draining'):
            waiting = self._queue.popleft()
            if self._loop.time() - waiting.enqueued >= self.queue_timeout_sec:
                self._counts['queue_timeouts'] += 1
                self._counts['rejected'] += 1
                waiting.timer.cancel()
                self._log_request(waiting, 'pool_request_rejected', reason='queue_timeout')
                waiting.result.set_exception(QueueTimeout('worker queue wait timed out'))
            else:
                self._dispatch(waiting)
        self._update_idle()

    def _update_idle(self):
        if not self._queue and not self._running:
            self._idle.set()

    def snapshot(self):
        return dict(state=self._state, ready=self.ready, failure=self._failure,
                    max_workers=self.max_workers, max_queued_requests=self.max_queued_requests,
                    queued=len(self._queue), running=len(self._running),
                    saturated=(len(self._running) >= self.max_workers and len(self._queue) >= self.max_queued_requests),
                    worker_pids=sorted(self._pids), **self._counts, **self._timing)

    def _shutdown_executor(self):
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _close_reports(self):
        if self._reports is not None:
            self._reports.close()
            self._reports.cancel_join_thread()
            self._reports = None

    async def close(self, grace_sec=None):
        """Close admission and drain; False asks the process manager to terminate.

        No blocking executor.shutdown(wait=True) runs on the event loop. On grace
        expiry, submitted work remains counted; this does not claim to stop GPU
        execution. The owner must exit its entire process group.
        """
        if self._state == 'closed':
            return not self._running
        if self._state != 'broken':
            self._state = 'draining'
        drained = True
        try:
            await asyncio.wait_for(self._idle.wait(), self.shutdown_grace_sec if grace_sec is None else grace_sec)
        except asyncio.TimeoutError:
            drained = False
            while self._queue:
                req = self._queue.popleft()
                req.timer.cancel()
                if not req.result.done():
                    req.result.set_exception(PoolUnavailable('pool shutdown grace expired'))
        finally:
            self._state = 'closed'
            if self._monitor is not None:
                self._monitor.cancel()
                await asyncio.gather(self._monitor, return_exceptions=True)
            self._shutdown_executor()
            self._close_reports()
        return drained
