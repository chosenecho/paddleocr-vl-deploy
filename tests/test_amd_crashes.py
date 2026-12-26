"""Hard exits at distinct filesystem/SQLite publication boundaries."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from amd_server import book, journal, service as s, worker
from amd_pipeline import submit


def die(where):
    def stop(*args, **kwargs):
        os._exit(83)

    row = worker.claim()
    journal.save(row, 1, ("kept", {}, []))
    if where == "pack":
        book.verify = stop
    elif where in ("before_replace", "after_replace"):
        replace = os.replace

        def swap(src, dst):
            if Path(dst).name == "result.zip":
                if where == "after_replace":
                    replace(src, dst)
                stop()
            replace(src, dst)

        os.replace = swap
    elif where == "ready":
        journal.clean = stop
    elif where == "cleanup":
        unlink = Path.unlink

        def remove(path, *args, **kwargs):
            unlink(path, *args, **kwargs)
            if path.name == "source.pdf":
                stop()

        Path.unlink = remove
    worker.finish(row, [(1, journal.load(row, 1))])
    raise AssertionError("Fault not injected")


class Faults(unittest.TestCase):
    def test_crash_boundaries(self):
        for stage in ("pack", "before_replace", "after_replace", "ready", "cleanup"):
            with (
                self.subTest(stage=stage),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(s, "ROOT", Path(tmp)),
            ):
                s.init()
                tid = submit("1", "caller", 1)
                root = s.directory(tid)
                code = subprocess.call(
                    [sys.executable, __file__, stage],
                    env=dict(
                        os.environ,
                        OCR_ROOT=tmp,
                        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
                    ),
                )
                self.assertEqual(code, 83)
                s.init()
                state = s.status(tid, "caller")["state"]
                print(stage, state, sorted(x.name for x in root.iterdir()))
                if stage in ("ready", "cleanup"):
                    self.assertEqual(state, "ready")
                    journal.sweep()
                else:
                    self.assertEqual(state, "running")
                    self.assertTrue((root / "source.pdf").is_file())
                    with s.db() as db:
                        db.execute("update tasks set state='queued'")
                    row = worker.claim()
                    self.assertEqual(journal.load(row, 1)[0], "kept")
                    worker.finish(row, [(1, journal.load(row, 1))])
                self.assertEqual([x.name for x in root.iterdir()], ["result.zip"])
                book.verify(root / "result.zip", 1)


if __name__ == "__main__":
    die(sys.argv[1])
