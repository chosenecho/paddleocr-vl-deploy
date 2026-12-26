import unittest
import tempfile
import secrets
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
import pymupdf
from amd_server import service as s
from amd_server import journal
import time
from amd_server.worker import claim, execute
from amd_m2 import samples
from test_amd_book import Stub


class Tasks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(s, "ROOT", self.root))
        samples(self.root / "fixtures")
        self.data = (self.root / "fixtures/native.pdf").read_bytes()
        self.c = self.enterContext(TestClient(s.app))
        self.c.headers.update(
            {
                "Authorization": "Bearer " + secrets.token_hex(32),
                "Content-Type": "application/pdf",
                "Idempotency-Key": "key",
            }
        )

    def post(self):
        return self.c.post("/tasks", content=self.data).raise_for_status().json()["id"]

    def test_identity(self):
        id = self.post()
        self.assertEqual(id, self.post())
        self.assertEqual(
            self.c.post("/tasks", content=self.data + b"\n").status_code, 409
        )
        base = "/tasks/" + id
        self.assertEqual(self.c.get(base).json()["pages"], 1)
        with TestClient(s.app) as c:
            c.headers.update({"Authorization": "Bearer " + secrets.token_hex(32)})
            self.assertEqual(c.get(base).status_code, 404)
            self.assertEqual(c.get(base + "/result").status_code, 404)
            self.assertEqual(c.delete(base).status_code, 404)
        self.c.delete(base).raise_for_status()
        self.c.delete(base).raise_for_status()
        self.assertIsNone(claim())

    def test_invalid(self):
        with pymupdf.open(stream=self.data, filetype="pdf") as doc:
            encrypted = doc.tobytes(
                encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="a", user_pw="b"
            )
        for bad in [encrypted, b"", b"bad"]:
            self.assertEqual(self.c.post("/tasks", content=bad).status_code, 422)
        with patch.object(s, "MAX_BYTES", 10):
            self.assertEqual(self.c.post("/tasks", content=self.data).status_code, 413)
        with patch.object(s, "RESERVE", 2**62):
            self.assertEqual(self.c.post("/tasks", content=self.data).status_code, 507)
        self.assertIsNone(claim())

    def test_deliver(self):
        base = "/tasks/" + self.post()
        execute(Stub(), claim())
        st = self.c.get(base).json()
        self.assertEqual(st["state"], "ready")
        self.assertEqual(len(self.c.get(base + "/result").content), st["size"])
        self.assertEqual(self.c.post(base + "/ack?checksum=no").status_code, 409)
        for _ in range(2):
            self.c.post(
                base + "/ack", params={"checksum": st["checksum"]}
            ).raise_for_status()
        self.assertEqual(self.c.get(base).json()["state"], "delivered")
        self.assertFalse(s.directory(base.split("/")[-1]).exists())

    def test_expiry(self):
        tid = self.post()
        root = s.directory(tid)
        execute(Stub(), claim())
        now = time.time()
        journal.sweep(now + 71 * 3600)
        self.assertTrue((root / "result.zip").exists())
        with (
            patch.object(journal.shutil, "rmtree", side_effect=OSError),
            patch.object(Path, "unlink", side_effect=OSError),
        ):
            journal.sweep(now + 73 * 3600)
        self.assertTrue(root.exists())
        journal.sweep(now + 74 * 3600)
        self.assertFalse(root.exists())

    def test_partial_checkpoint(self):
        tid = self.post()
        row = claim()
        journal.save(row, 1, ("text", {"images/000001-1.png": b"data"}, []))
        self.assertEqual(journal.load(row, 1)[0], "text")
        (s.directory(tid) / "1-1" / "000001-1.png").write_bytes(b"bad")
        self.assertIsNone(journal.load(row, 1))
        with s.db() as c:
            c.execute("update tasks set state='queued'")
        current = claim()
        with self.assertRaises(InterruptedError):
            journal.save(row, 1, ("late", {}, []))
        execute(Stub(), current)
        self.assertEqual(self.c.get("/tasks/" + tid).json()["state"], "ready")

    def test_failure_and_upload_timeout(self):
        tid = self.post()
        fragment = self.root / "partial.upload"
        fragment.write_bytes(b"partial")
        with s.db() as c:
            c.execute("update tasks set state='failed'")
        now = time.time()
        journal.sweep(now + 3601)
        self.assertFalse(fragment.exists())
        self.assertTrue(s.directory(tid).exists())
        journal.sweep(now + 86401)
        self.assertFalse(s.directory(tid).exists())

    def test_rebuild_after_publish_failure(self):
        tid = self.post()
        row = claim()
        engine = Stub()
        with patch("amd_server.book.verify", side_effect=OSError):
            with self.assertRaises(OSError):
                execute(engine, row)
        self.assertTrue((s.directory(tid) / "source.pdf").exists())
        calls = engine.calls
        execute(engine, row)
        self.assertEqual(engine.calls, calls)

    def test_download_crosses_expiry(self):
        tid = self.post()
        row = claim()
        execute(Stub(), row)
        response = s.download(tid, row["owner"])
        result = s.directory(tid) / "result.zip"
        now = time.time() + 73 * 3600
        journal.sweep(now)
        self.assertTrue(result.exists())
        self.assertEqual(self.c.get("/tasks/" + tid + "/result").status_code, 409)
        import asyncio

        async def drain():
            return b"".join([chunk async for chunk in response.body_iterator])

        self.assertEqual(asyncio.run(drain()), result.read_bytes())
        journal.sweep(now)
        self.assertFalse(result.exists())

    def test_publish_abort_and_stale_publisher(self):
        from amd_server import worker
        import os

        tid = self.post()
        old = claim()
        root = s.directory(tid)
        swap = os.replace

        def fail_after_swap(src, dest):
            swap(src, dest)
            if Path(dest).name == "result.zip":
                raise OSError("crash before commit")

        with patch.object(os, "replace", fail_after_swap), self.assertRaises(OSError):
            execute(Stub(), old)
        self.assertTrue((root / "source.pdf").exists())
        self.assertEqual(self.c.get("/tasks/" + tid + "/result").status_code, 409)
        with s.db() as c:
            c.execute("update tasks set state='queued'")
        new = claim()
        execute(Stub(), new)
        data = (root / "result.zip").read_bytes()
        with self.assertRaises(InterruptedError):
            worker.finish(old, [(1, ("stale", {}, []))])
        self.assertEqual(data, (root / "result.zip").read_bytes())

    def test_disk_full_cancel_and_cleanup_restart(self):
        tid = self.post()
        row = claim()
        with (
            patch.object(Path, "write_bytes", side_effect=OSError(28, "disk full")),
            self.assertRaises(OSError),
        ):
            execute(Stub(), row)
        self.assertTrue((s.directory(tid) / row["source"]).exists())
        with patch.object(Path, "unlink", side_effect=PermissionError):
            self.c.delete("/tasks/" + tid).raise_for_status()
        with self.assertRaises(InterruptedError):
            journal.save(row, 1, ("late", {}, []))
        s.init()
        journal.sweep()
        self.assertFalse(s.directory(tid).exists())

    def test_failed_local_save_and_lost_ack(self):
        from amd_server.receipt import receive

        tid = self.post()
        execute(Stub(), claim())
        base = "/tasks/" + tid
        st = self.c.get(base).json()
        out = self.root / "download.zip"
        with (
            patch("amd_server.receipt.os.fsync", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            receive(self.c, base, st, out)
        for bad in [dict(st, checksum="wrong"), dict(st, size=1)]:
            with self.assertRaises(ValueError):
                receive(self.c, base, bad, out)
        self.assertFalse(out.exists())
        post = self.c.post

        def lost(*args, **kwargs):
            post(*args, **kwargs).raise_for_status()
            raise TimeoutError

        with (
            patch.object(self.c, "post", side_effect=lost),
            self.assertRaises(TimeoutError),
        ):
            receive(self.c, base, st, out)
        self.assertTrue(out.exists())
        receive(self.c, base, st, out)
        self.assertFalse(s.directory(tid).exists())
