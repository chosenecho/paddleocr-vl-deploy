from concurrent.futures import Future
from pathlib import Path
from threading import Event
import tempfile
import time
import unittest
from unittest.mock import patch
from PIL import Image

from amd_server import pipeline as p, service as s, journal, worker
from amd_pipeline import submit, Fake


def request(task, owner, age=0, retry=False):
    return p.Request(
        dict(id=task, owner=owner, attempt=1),
        1,
        Image.new("RGB", (200, 90)),
        1024,
        retry,
        p.clock() - age,
        Future(),
    )


class Scheduling(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(s, "ROOT", Path(root)))
        self.enterContext(patch.object(p, "event"))
        s.init()

    def test_oom_split_preserves_mapping(self):
        a, b = request("a", "a"), request("b", "b")
        a.image.putpixel((0, 0), (7, 8, 9))

        class Engine:
            def read_batch(self, images, limit):
                if len(images) > 1:
                    raise MemoryError
                return [dict(text=str(images[0].getpixel((0, 0))[0]), flags=[])]

        policy = p.Policy()
        self.assertFalse(p.infer(Engine(), [a, b], policy))
        self.assertEqual([x.result.result()["text"] for x in [a, b]], ["7", "0"])
        self.assertEqual(policy.batch, 1)
        for _ in range(4):
            policy.observe(1, 0.5, 8 * 1024 * p.MiB)
        self.assertGreater(policy.batch, 1)
        self.assertGreater(policy.window, 2)
        policy.observe(1, 0, 100 * p.MiB)
        self.assertEqual(policy.batch, 1)

    def test_owners_and_aged_retry(self):
        a = submit("1", "a", 2)
        submit("2", "a", 1)
        b = submit("3", "b", 1)
        self.assertEqual(worker.claim()["id"], a)
        self.assertEqual(worker.claim()["id"], b)
        policy = p.Policy()
        old = request("x", "a", 3, True)
        pending = [request("a", "a"), old, request("b", "b"), request("c", "a")]
        self.assertEqual(policy.choose(pending, None), [old])
        group = policy.choose(pending, None)
        self.assertEqual({x.row["owner"] for x in group}, {"a", "b"})

    def test_delayed_pack_and_write_failure(self):
        slow = submit("1", "a", 1)
        bad = submit("2", "a", 4)
        good = submit("3", "b", 9)
        delivered = Event()
        package = p.package
        save = journal.save

        def delayed(row):
            if row["id"] == slow and not delivered.wait(15):
                raise TimeoutError
            package(row)
            if row["id"] == good:
                delivered.set()

        def fail_one(row, n, result):
            if row["id"] == bad:
                raise OSError("write failure")
            if row["id"] == slow:
                time.sleep(0.08)
            save(row, n, result)

        with (
            patch.object(p, "package", delayed),
            patch.object(journal, "save", fail_one),
        ):
            p.run(Fake(), until_idle=True)
        with s.db() as db:
            states = dict(db.execute("select id,state from tasks"))
        self.assertEqual(states, {slow: "ready", bad: "failed", good: "ready"})
        self.assertTrue((s.directory(bad) / "source.pdf").exists())
        self.assertTrue(delivered.is_set())

    def test_cancel_during_batch(self):
        cancel = submit("1", "a", 7)
        other = submit("2", "b", 8)

        class Cancel(Fake):
            def read_batch(self, images, limit):
                s.cancel(cancel, "a")
                return super().read_batch(images, limit)

        p.run(Cancel(), until_idle=True)
        journal.sweep()
        self.assertFalse(s.directory(cancel).exists())
        self.assertEqual(s.status(other, "b")["state"], "ready")
        self.assertEqual(s.status(cancel, "a")["state"], "cancelled")

    def test_checkpoint_hole_only(self):
        key = submit("1", "a", 6)
        row = worker.claim()
        for n in (6, 2, 5, 4, 3, 1):
            journal.save(row, n, (str(n), {}, []))
        self.assertEqual(s.status(key, "a")["done"], 6)
        (s.directory(key) / "2-1" / "page.json").write_bytes(b"broken")
        with s.db() as db:
            db.execute("update tasks set state='queued'")
        with patch.object(journal, "save", wraps=journal.save) as save:
            p.run(Fake(), until_idle=True)
        self.assertEqual([call.args[1] for call in save.call_args_list], [2])
        self.assertEqual(s.status(key, "a")["state"], "ready")
