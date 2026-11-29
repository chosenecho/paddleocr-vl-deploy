"""CPU-only lifecycle/admission tests; no PaddleOCR import or GPU required."""
import asyncio
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
import os
import json
import unittest

from deploy.worker_pool import WorkerPool, QueueFull, QueueTimeout, PoolUnavailable


def identity(value):
    return value


def startup_failure():
    raise RuntimeError('model initialization failed')


def crash_worker():
    os._exit(7)


class FakeExecutor:
    def __init__(self, *, max_workers, initializer, initargs, mp_context,
                 report=True, duplicate=False, failed=False):
        self.jobs = []
        self.shutdown_calls = []
        self._broken = False
        self.bootstrap_count = max_workers
        reports = initargs[2]
        if report:
            for i in range(max_workers):
                reports.put((100 if duplicate else 100 + i, not failed,
                             'model failed' if failed else None))

    def submit(self, fn, *args, **kwargs):
        future = Future()
        if self.bootstrap_count:
            self.bootstrap_count -= 1
            future.set_result(None)
        else:
            self.jobs.append((future, fn, args, kwargs))
        return future

    def shutdown(self, **kwargs):
        self.shutdown_calls.append(kwargs)

    def complete(self, index=0, value='done', error=None):
        future = self.jobs[index][0]
        if error:
            future.set_exception(error)
        else:
            future.set_result(value)


class WorkerPoolTests(unittest.IsolatedAsyncioTestCase):
    async def make_pool(self, **kwargs):
        pool = WorkerPool(executor_factory=FakeExecutor, monitor_interval_sec=0.001,
                          startup_timeout_sec=1, **kwargs)
        await pool.start()
        self.addAsyncCleanup(pool.close, 0)
        return pool

    async def tick(self):
        for _ in range(4):
            await asyncio.sleep(0)

    async def test_request_logs_include_queue_execution_and_worker_identity(self):
        pool = await self.make_pool(max_workers=1)
        with self.assertLogs('ocr.pool', level='INFO') as captured:
            one = asyncio.create_task(pool.submit(identity, {'logId': 'first'}))
            two = asyncio.create_task(pool.submit(identity, {'logId': 'second'}))
            await self.tick()
            # Advance this request's admission timestamp deterministically; the
            # Windows event-loop clock can report identical times for fast jobs.
            pool._queue[0].enqueued -= 1
            pool._executor.complete(0, {'result': {'workerPid': 123}})
            await one
            await self.tick()
            pool._executor.complete(1, {'result': {'workerPid': 124}})
            await two
        events = [json.loads(record.getMessage()) for record in captured.records]
        complete = [e for e in events if e['event'] == 'pool_request_complete']
        self.assertEqual([e['logId'] for e in complete], ['first', 'second'])
        self.assertEqual([e['workerPid'] for e in complete], [123, 124])
        for event in complete:
            self.assertGreaterEqual(event['queueSec'], 0)
            self.assertGreaterEqual(event['executionSec'], 0)
        self.assertGreaterEqual(complete[1]['queueSec'], 1)

    async def test_bounded_queue_and_slots(self):
        pool = await self.make_pool(max_workers=1, max_queued_requests=1)
        one = asyncio.create_task(pool.submit(identity, 1))
        two = asyncio.create_task(pool.submit(identity, 2))
        await self.tick()
        self.assertEqual((pool.snapshot()['running'], pool.snapshot()['queued']), (1, 1))
        self.assertEqual(len(pool._executor.jobs), 1)
        with self.assertRaises(QueueFull):
            await pool.submit(identity, 3)
        self.assertTrue(pool.ready)  # Saturation is not a process failure.
        pool._executor.complete(0, 1)
        await self.tick()
        self.assertEqual(await one, 1)
        self.assertEqual(len(pool._executor.jobs), 2)
        pool._executor.complete(1, 2)
        self.assertEqual(await two, 2)
        await self.tick()
        self.assertEqual(pool.snapshot()['completed'], 2)

    async def test_queue_timeout_never_enters_executor(self):
        pool = await self.make_pool(queue_timeout_sec=0.01)
        one = asyncio.create_task(pool.submit(identity, 1))
        await self.tick()
        with self.assertRaises(QueueTimeout):
            await pool.submit(identity, 2)
        self.assertEqual(len(pool._executor.jobs), 1)
        self.assertEqual(pool.snapshot()['queued'], 0)
        pool._executor.complete()
        await one
        self.assertEqual(pool.snapshot()['queue_timeouts'], 1)

    async def test_waiter_cancellation_removes_queue(self):
        pool = await self.make_pool(max_queued_requests=1)
        one = asyncio.create_task(pool.submit(identity, 1))
        two = asyncio.create_task(pool.submit(identity, 2))
        await self.tick()
        two.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await two
        self.assertEqual(pool.snapshot()['queued'], 0)
        self.assertEqual(len(pool._executor.jobs), 1)
        pool._executor.complete()
        await one

    async def test_running_cancellation_retains_slot_until_actual_completion(self):
        pool = await self.make_pool(max_queued_requests=1)
        one = asyncio.create_task(pool.submit(identity, 1))
        await self.tick()
        one.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await one
        two = asyncio.create_task(pool.submit(identity, 2))
        await self.tick()
        self.assertEqual(pool.snapshot()['running'], 1)
        self.assertEqual(len(pool._executor.jobs), 1)
        self.assertFalse(pool._executor.jobs[0][0].cancelled())
        pool._executor.complete(0)
        await self.tick()
        self.assertEqual(len(pool._executor.jobs), 2)
        pool._executor.complete(1)
        await two

    async def test_broken_pool_revokes_ready_and_notifies_once(self):
        failures = []
        pool = await self.make_pool(on_broken=failures.append)
        one = asyncio.create_task(pool.submit(identity, 1))
        two = asyncio.create_task(pool.submit(identity, 2))
        await self.tick()
        pool._executor.complete(error=BrokenProcessPool('worker died'))
        for task in (one, two):
            with self.assertRaises(PoolUnavailable if task is two else BrokenProcessPool):
                await task
        self.assertFalse(pool.ready)
        with self.assertRaises(PoolUnavailable):
            await pool.submit(identity, 3)
        self.assertEqual(len(failures), 1)
        self.assertEqual(len(pool._executor.jobs), 1)

    async def test_idle_worker_death_is_monitored(self):
        failures = []
        detected = asyncio.Event()

        def on_broken(reason):
            failures.append(reason)
            detected.set()

        pool = await self.make_pool(on_broken=on_broken)
        pool._executor._broken = True
        await asyncio.wait_for(detected.wait(), 1)
        self.assertFalse(pool.ready)
        self.assertEqual(len(failures), 1)

    async def test_close_drains_existing_queue_and_rejects_new_work(self):
        pool = await self.make_pool()
        one = asyncio.create_task(pool.submit(identity, 1))
        two = asyncio.create_task(pool.submit(identity, 2))
        await self.tick()
        closing = asyncio.create_task(pool.close(1))
        await self.tick()
        self.assertFalse(pool.ready)
        with self.assertRaises(PoolUnavailable):
            await pool.submit(identity, 3)
        pool._executor.complete(0)
        await self.tick()
        pool._executor.complete(1)
        await asyncio.gather(one, two)
        self.assertTrue(await closing)
        self.assertEqual(pool.snapshot()['state'], 'closed')

    async def test_close_timeout_returns_without_blocking_or_releasing_running(self):
        pool = await self.make_pool()
        one = asyncio.create_task(pool.submit(identity, 1))
        two = asyncio.create_task(pool.submit(identity, 2))
        await self.tick()
        self.assertFalse(await pool.close(0.01))
        self.assertEqual(pool.snapshot()['running'], 1)
        with self.assertRaises(PoolUnavailable):
            await two
        self.assertEqual(pool._executor.shutdown_calls[0], dict(wait=False, cancel_futures=True))
        pool._executor.complete(0)
        await one

    async def test_start_requires_distinct_active_initializer_reports(self):
        for options in (dict(report=False), dict(duplicate=True)):
            pool = WorkerPool(max_workers=2, startup_timeout_sec=0.02,
                              monitor_interval_sec=0.001,
                              executor_factory=lambda **kw: FakeExecutor(**kw, **options))
            with self.assertRaisesRegex(PoolUnavailable, 'timed out'):
                await pool.start()
            self.assertFalse(pool.ready)
            self.assertEqual(pool.snapshot()['state'], 'broken')
            self.assertTrue(pool._executor.shutdown_calls)

    async def test_initializer_failure_is_reported(self):
        pool = WorkerPool(startup_timeout_sec=1, monitor_interval_sec=0.001,
                          executor_factory=lambda **kw: FakeExecutor(**kw, failed=True))
        with self.assertRaisesRegex(PoolUnavailable, 'model failed'):
            await pool.start()
        self.assertFalse(pool.ready)

    async def test_task_error_does_not_break_pool(self):
        pool = await self.make_pool()
        one = asyncio.create_task(pool.submit(identity, 1))
        await self.tick()
        pool._executor.complete(error=ValueError('bad input'))
        with self.assertRaises(ValueError):
            await one
        self.assertTrue(pool.ready)
        self.assertEqual(pool.snapshot()['failed'], 1)

    async def test_real_spawn_has_distinct_ready_workers_and_executes(self):
        pool = WorkerPool(max_workers=2, startup_timeout_sec=15, shutdown_grace_sec=2)
        try:
            await pool.start()
            self.assertEqual(len(pool.snapshot()['worker_pids']), 2)
            self.assertNotIn(os.getpid(), pool.snapshot()['worker_pids'])
            self.assertEqual(await pool.submit(identity, 'spawn result'), 'spawn result')
        finally:
            self.assertTrue(await pool.close())

    async def test_real_initializer_failure_withdraws_readiness(self):
        pool = WorkerPool(initializer=startup_failure, startup_timeout_sec=10)
        try:
            with self.assertRaises(PoolUnavailable):
                await pool.start()
            self.assertFalse(pool.ready)
            self.assertIsNotNone(pool.snapshot()['failure'])
        finally:
            await pool.close()

    async def test_real_worker_exit_marks_broken_without_replacement(self):
        failures = []
        pool = WorkerPool(startup_timeout_sec=10, on_broken=failures.append)
        try:
            await pool.start()
            original_pids = pool.snapshot()['worker_pids']
            with self.assertRaises((BrokenProcessPool, PoolUnavailable)):
                await pool.submit(crash_worker)
            self.assertFalse(pool.ready)
            with self.assertRaises(PoolUnavailable):
                await pool.submit(identity, 1)
            self.assertEqual(pool.snapshot()['worker_pids'], original_pids)
            self.assertEqual(len(failures), 1)
        finally:
            await pool.close()


if __name__ == '__main__':
    unittest.main()
