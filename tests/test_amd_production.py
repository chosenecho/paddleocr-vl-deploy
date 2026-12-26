import hashlib
import json
import os
import secrets
import tempfile
import time
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from fastapi.testclient import TestClient
from amd_server import service, journal, worker
from amd_server.engine import DeviceUnavailable


class Production(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(service, "ROOT", root))
        self.enterContext(patch.object(service, "RESULT_HOURS", 168))
        self.auth = root / "owners.json"
        self.enterContext(
            patch.dict(os.environ, OCR_AUTH_FILE=str(self.auth), OCR_MANAGED="1")
        )
        self.c = self.enterContext(TestClient(service.app))
        self.key = self.rotate("home")

    def rotate(self, owner):
        key = "Bearer " + secrets.token_hex(32)
        self.auth.write_text(
            json.dumps({hashlib.sha256(key.encode()).hexdigest(): owner})
        )
        self.c.headers["Authorization"] = key
        return key

    def test_rotation_isolation(self):
        f = service.ROOT / "upload"
        f.write_bytes(b"test")
        id = service.upload(f, "source.pdf", "home", "key", "digest", 1)
        self.rotate("guest")
        self.assertEqual(self.c.get("/tasks").json(), [])
        self.assertEqual(self.c.get("/tasks/" + id).status_code, 404)
        self.assertEqual(self.c.post("/control/pause").status_code, 403)
        self.rotate("home")
        self.assertEqual(self.c.get("/tasks").json()[0]["id"], id)
        self.assertEqual(
            self.c.get("/status", headers={"Authorization": self.key}).status_code, 401
        )

    def test_pause_and_health(self):
        self.assertEqual(self.c.get("/health").json(), {"api": "ok"})
        self.assertEqual(self.c.get("/capabilities").json()["resultHours"], 168)
        self.assertTrue(self.c.post("/control/pause").json()["paused"])
        self.assertFalse(self.c.post("/control/resume").json()["paused"])
        self.assertEqual(self.c.get("/status").json()["worker"], "offline")

    def test_managed_without_auth_file(self):
        with patch.dict(os.environ, OCR_AUTH_FILE=""), self.assertRaises(RuntimeError):
            service.init()

    def test_wire_contract(self):
        self.assertIn("book-v1", self.c.get("/guide").text)
        paths = self.c.get("/openapi.json").json()["paths"]
        submit = paths["/tasks"]["post"]
        self.assertEqual(
            set(submit["requestBody"]["content"]),
            {"application/pdf", "image/jpeg", "image/png"},
        )
        self.assertEqual(submit["security"], [{"HTTPBearer": []}])
        self.assertEqual([p["name"] for p in submit["parameters"]], ["idempotency-key"])
        self.assertEqual(
            set(paths["/tasks/{id}/result"]["get"]["responses"]["200"]["content"]),
            {"application/zip"},
        )
        self.assertEqual(self.c.get("/capabilities").json()["protocol"], "book-v1")
        self.assertEqual(
            self.c.get("/capabilities", headers={"Authorization": ""}).status_code, 401
        )

    def test_device_observation_is_not_live_after_unload(self):
        def runtime():
            return self.c.get("/status").json()

        self.assertIsNone(runtime()["lastProbe"])
        worker.record_probe(
            device=dict(
                gpu="test",
                architecture="gfx1101",
                hip="7",
                torch="2.9",
                device="cuda:0",
                precision="bf16",
                attention="sdpa",
                use_cache=True,
                freeBytes=10,
                totalBytes=20,
            )
        )
        path = service.ROOT / "worker.json"
        path.write_text('{"worker":"warm"}')
        self.assertTrue(runtime()["modelLoaded"])
        path.write_text('{"worker":"idle"}')
        self.assertFalse(runtime()["modelLoaded"])
        self.assertEqual(runtime()["lastProbe"]["device"]["architecture"], "gfx1101")
        path.write_text('{"worker":"running"}')
        os.utime(path, (0, 0))
        self.assertFalse(runtime()["modelLoaded"])
        self.assertEqual(runtime()["worker"], "offline")
        with (
            patch(
                "amd_server.worker.Engine",
                side_effect=DeviceUnavailable("private path"),
            ),
            self.assertRaises(DeviceUnavailable),
        ):
            worker.load_engine("missing")
        self.assertEqual(runtime()["lastProbe"]["error"], "rocm_unavailable")
        self.assertNotIn("private path", str(runtime()))
        self.assertIsNone(runtime()["lastProbe"]["device"])

    def test_week_expiration(self):
        start = time.time()
        with service.db() as c:
            c.execute(
                "insert into tasks(id,owner,state,pages,done,updated) values('test','home','ready',1,1,?)",
                (start,),
            )
        for hours, want in [(73, "ready"), (168, "expired")]:
            journal.sweep(start + hours * 3600)
            self.assertEqual(self.c.get("/tasks/test").json()["state"], want)


class Guard(TestCase):
    def test_heartbeat(self):
        if os.name == "nt":
            self.skipTest("requires Linux flock")
        from amd_server import scheduler

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(service, "ROOT", Path(tmp)),
            patch.object(scheduler, "GUARD", Path(tmp) / "guard"),
        ):
            self.assertEqual(scheduler.blocked(), "guard_offline")
            scheduler.GUARD.write_text("game")
            self.assertEqual(scheduler.blocked(), "game")
            scheduler.GUARD.write_text("free")
            self.assertFalse(scheduler.blocked())
            os.utime(scheduler.GUARD, (0, 0))
            self.assertEqual(scheduler.blocked(), "guard_offline")
