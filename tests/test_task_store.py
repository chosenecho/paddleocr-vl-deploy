from contextlib import closing
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from deploy.task_store import OutputLock, TaskStore, fingerprint


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "input"
        self.source.mkdir()
        self.path = self.source / "a.png"
        self.path.write_bytes(b"first")
        self.store = TaskStore(self.root / "progress.db")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_input_and_configuration_version_identity(self):
        rid = self.store.run(self.source, {"chunk_pages": 10, "save_images": False})
        did = self.store.add_document(rid, self.source, self.path, 1, 1, 10)
        self.assertEqual(rid, self.store.run(self.source, {"save_images": False, "chunk_pages": 10}))
        self.assertNotEqual(rid, self.store.run(self.source, {"chunk_pages": 5, "save_images": False}))
        self.assertNotEqual(rid, self.store.run(self.source, {"chunk_pages": 10, "save_images": True}))
        self.path.write_bytes(b"second")
        did2 = self.store.add_document(rid, self.source, self.path, 1, 1, 10)
        self.assertNotEqual(did, did2)
        self.assertEqual(len(self.store.tasks(rid)), 2)
        self.assertEqual(len(fingerprint(self.path)["sha256"]), 64)

    def test_extension_and_root_identity(self):
        rid = self.store.run(self.source, {})
        one = self.store.add_document(rid, self.source, self.path, 1, 1, 10)
        pdf = self.source / "a.pdf"
        pdf.write_bytes(self.path.read_bytes())
        two = self.store.add_document(rid, self.source, pdf, 1, 0, 10)
        self.assertNotEqual(one, two)

    def test_recovery_is_run_scoped(self):
        one, two = self.store.run(self.source, {"v": 1}), self.store.run(self.source, {"v": 2})
        for rid in (one, two):
            self.store.add_document(rid, self.source, self.path, 1, 1, 1)
            self.store.update_task(self.store.tasks(rid)[0]["task_id"], "running")
        self.store.recover_running(one)
        self.assertEqual(self.store.tasks(one)[0]["status"], "pending")
        self.assertEqual(self.store.tasks(two)[0]["status"], "running")

    def test_second_process_lock_and_release(self):
        script = "from deploy.task_store import OutputLock; import sys; lock=OutputLock(sys.argv[1]); lock.__enter__(); lock.__exit__()"
        with OutputLock(self.root):
            result = subprocess.run([sys.executable, "-c", script, str(self.root)], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Output directory locked", result.stderr)
        result = subprocess.run([sys.executable, "-c", script, str(self.root)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_backup_and_unverified_archive(self):
        legacy = self.root / "old.db"
        with closing(sqlite3.connect(legacy)) as conn:
            conn.execute("CREATE TABLE tasks(task_id TEXT PRIMARY KEY, status TEXT)")
            conn.execute("INSERT INTO tasks VALUES ('old','done')")
            conn.commit()
        migrated = TaskStore(legacy)
        try:
            self.assertEqual(migrated.conn.execute("SELECT status FROM legacy_tasks").fetchone()[0], "legacy_unverified")
            self.assertEqual(migrated.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
            backup = next(self.root.glob("old.db.legacy-*.bak"))
            with closing(sqlite3.connect(backup)) as conn:
                self.assertEqual(conn.execute("SELECT status FROM tasks").fetchone()[0], "done")
        finally:
            migrated.close()


if __name__ == "__main__":
    unittest.main()
