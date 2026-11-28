"""Deployment tests use only stdlib; no service/GPU dependencies are imported."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
sys.path.insert(0, str(DEPLOY))
import run_service as service
import dependency_lock as locks


class ServiceConfigTests(unittest.TestCase):
    def test_base_paths_and_environment_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / "ocr.env"
            env.write_text(f'# example\nBASE="{directory}"\nOCR_WORKERS=3\n', encoding="utf-8")
            config = service.load_config(env, {"OCR_WORKERS": "4"})
            self.assertEqual(config["OCR_WORKERS"], "4")
            self.assertEqual(Path(config["OCR_SCRIPTS"]).resolve(), (Path(directory) / "scripts").resolve())
            self.assertEqual(Path(config["HF_HOME"]).resolve(), (Path(directory) / "cache/hf").resolve())

    def test_bad_ports_and_env_fail(self):
        for values in ({"VLM_PORT": "0"}, {"OCR_API_PORT": "65536"},
                       {"OCR_WORKERS": "-1"}, {"OCR_API_PORT": "8118"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                service.load_config(environ=values)
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / "bad.env"
            env.write_text("export BASE=/tmp/test", encoding="utf-8")
            with self.assertRaises(ValueError):
                service.load_config(env, {})

    def test_command_retains_paths_with_spaces(self):
        config = service.load_config(environ={"BASE": str(DEPLOY / "path with spaces")})
        argv = service.command(config, "gateway")
        self.assertEqual(argv[0], config["CL_PYTHON"])
        self.assertEqual(argv[1:5], ["-m", "uvicorn", "server_pool:app", "--host"])
        self.assertIn(config["FD_CONFIG"], service.command(config, "fastdeploy"))

    def test_http_grace_is_bounded_and_configurable(self):
        default = service.command(service.load_config(environ={}), "gateway")
        self.assertEqual(default[-2:], ["--timeout-graceful-shutdown", "10"])
        for value in ("0", "7"):
            config = service.load_config(environ={"OCR_HTTP_SHUTDOWN_GRACE_SEC": value})
            self.assertEqual(service.command(config, "gateway")[-2:], ["--timeout-graceful-shutdown", value])
        for value in ("-1", "not-an-integer"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                service.load_config(environ={"OCR_HTTP_SHUTDOWN_GRACE_SEC": value})

    def test_occupied_port_does_not_terminate_owner(self):
        with socket.socket() as owner:
            owner.bind(("127.0.0.1", 0))
            owner.listen()
            port = owner.getsockname()[1]
            with self.assertRaises(RuntimeError):
                service.check_port("127.0.0.1", port)
            self.assertEqual(owner.getsockname()[1], port)

    def test_wait_ready_fails_if_owned_service_exits(self):
        with self.assertRaises(RuntimeError):
            service.wait_ready("http://127.0.0.1:1/ready", 5, alive=lambda: False)

    def test_wait_ready_retries_http_until_success(self):
        class Handler(BaseHTTPRequestHandler):
            attempts = 0
            def do_GET(self):
                Handler.attempts += 1
                self.send_response(503 if Handler.attempts == 1 else 200)
                self.end_headers()
            def log_message(self, *args):
                pass
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                service.wait_ready(f"http://127.0.0.1:{server.server_port}/ready", 5)
                self.assertEqual(Handler.attempts, 2)
            finally:
                server.shutdown()
                thread.join(timeout=2)

    def test_wait_ready_timeout(self):
        with self.assertRaises(TimeoutError):
            service.wait_ready("http://127.0.0.1:1/ready", 0)

    def test_gateway_waits_backend_before_exec(self):
        config = service.load_config(environ={})
        with patch.object(service, "check_port"), patch.object(service, "wait_ready") as wait, \
             patch.object(service.Path, "mkdir"), patch.object(service.os, "chdir"), \
             patch.object(service.os, "execvpe") as execute:
            service.foreground(config, "gateway")
            wait.assert_called_once_with(config["FD_HEALTH_URL"], 600)
            self.assertEqual(execute.call_args.args[1], service.command(config, "gateway"))

    def test_start_failure_stops_only_new_units(self):
        config = service.load_config(environ={})
        calls = []
        def control(argv, check=True, **kwargs):
            calls.append(argv)
            # FastDeploy already belongs to an earlier invocation.
            active = "ocr-fastdeploy@demo.service" in argv
            return Mock(returncode=0, stdout="active\n" if active else "inactive\n")
        with patch.object(service.Path, "is_dir", return_value=True), \
             patch.object(service, "load_config", return_value=config), \
             patch.object(service.subprocess, "run", side_effect=control), \
             patch.object(service, "wait_ready", side_effect=[None, TimeoutError("failed")]):
            with self.assertRaises(TimeoutError):
                service.systemd("start", "demo")
        stopped = [call[-1] for call in calls if call[1] == "stop"]
        self.assertEqual(stopped, ["ocr-gateway@demo.service"])

    def test_existing_activation_is_not_owned_by_this_start(self):
        config = service.load_config(environ={})
        with patch.object(service.Path, "is_dir", return_value=True), \
             patch.object(service, "load_config", return_value=config), \
             patch.object(service.subprocess, "run", return_value=Mock(returncode=0, stdout="activating\n")) as run, \
             patch.object(service, "wait_ready", side_effect=TimeoutError("failed")):
            with self.assertRaises(TimeoutError):
                service.systemd("start", "demo")
        self.assertFalse(any(call.args[0][1] in ("start", "stop") for call in run.call_args_list))

    def test_failed_start_request_is_cleaned_up(self):
        config = service.load_config(environ={})
        calls = []
        def control(argv, check=True, **kwargs):
            calls.append(argv)
            if argv[1] == "start":
                raise service.subprocess.CalledProcessError(1, argv)
            return Mock(returncode=0, stdout="inactive\n")
        with patch.object(service.Path, "is_dir", return_value=True), \
             patch.object(service, "load_config", return_value=config), \
             patch.object(service.subprocess, "run", side_effect=control):
            with self.assertRaises(service.subprocess.CalledProcessError):
                service.systemd("start", "demo")
        self.assertIn(["systemctl", "stop", "ocr-fastdeploy@demo.service"], calls)

    def test_no_systemd_reports_foreground_commands_before_reading_env(self):
        with patch.object(service.Path, "is_dir", return_value=False), \
             patch.object(service, "load_config") as config:
            with self.assertRaisesRegex(RuntimeError, "run fastdeploy"):
                service.systemd("start", "demo")
            config.assert_not_called()

    def test_invalid_instance_is_rejected(self):
        with self.assertRaises(ValueError):
            service.systemd("stop", "../../other")

    def test_units_own_cgroups_and_restart_gateway(self):
        for name in ("ocr-fastdeploy@.service", "ocr-gateway@.service"):
            text = (DEPLOY / "systemd" / name).read_text(encoding="utf-8")
            self.assertIn("KillMode=mixed" if "gateway" in name else "KillMode=control-group", text)
            self.assertIn("Restart=always", text)
            self.assertIn("EnvironmentFile=/etc/ocr/%i.env", text)
            self.assertIn("TimeoutStopSec=150", text)


class LockTests(unittest.TestCase):
    def test_only_portable_exact_pins(self):
        self.assertEqual(locks.pinned_requirements("demo==1.2.3\n"), {"demo": "1.2.3"})
        for invalid in ("demo>=1", "-e ./local", "demo @ file:///local", ""):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                locks.pinned_requirements(invalid)

    def test_metadata_hash_and_gpu_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "requirements-fd.lock.txt"
            lock.write_bytes(b"demo==1.2.3\n")
            metadata = Path(str(lock) + ".metadata.json")
            meta = {"schema_version": 1, "kind": "fd", "sha256": hashlib.sha256(lock.read_bytes()).hexdigest(),
                    "gpu_inference_verified": True, "model_revision": "abc123", "smoke_command": ["python", "smoke.py"]}
            metadata.write_text(json.dumps(meta), encoding="utf-8")
            self.assertEqual(locks.check_manifest(lock, "fd")["model_revision"], "abc123")
            lock.write_bytes(b"demo==9\n")
            with self.assertRaises(ValueError):
                locks.check_manifest(lock, "fd")

    def test_environment_preflight_accepts_venv_and_conda(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = str(Path(directory) / "target")
            python = Path(prefix) / "bin/python"
            for base, conda in ((directory, False), (prefix, True)):
                details = {"prefix": prefix, "base_prefix": base, "conda": conda, "python": "3.10.14"}
                with patch.object(locks.subprocess, "run", return_value=Mock(stdout=json.dumps(details))):
                    self.assertEqual(locks.check_environment(python, "3.10.14", {})["conda"], conda)

    def test_environment_preflight_rejects_system_or_wrong_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = str(Path(directory) / "target")
            python = Path(prefix) / "bin/python"
            invalid = (
                {"prefix": prefix, "base_prefix": prefix, "conda": False, "python": "3.10.14"},
                {"prefix": directory, "base_prefix": directory, "conda": True, "python": "3.10.14"},
                {"prefix": prefix, "base_prefix": prefix, "conda": True, "python": "3.11.1"},
            )
            for details in invalid:
                with self.subTest(details=details), \
                     patch.object(locks.subprocess, "run", return_value=Mock(stdout=json.dumps(details))), \
                     self.assertRaises(ValueError):
                    locks.check_environment(python, "3.10.14", {})

    def test_smoke_different_venv_symlinks_are_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "python-binary"
            binary.touch()
            first, second = root / "venv-a-python", root / "venv-b-python"
            try:
                first.symlink_to(binary)
                second.symlink_to(binary)
            except OSError as exc:
                self.skipTest(f"Host lacks symlink creation support: {exc}")
            self.assertEqual(first.resolve(), second.resolve())
            with patch.object(locks.sys, "executable", str(first)), \
                 patch.object(locks.subprocess, "run") as run:
                with self.assertRaises(ValueError):
                    locks.validate("fd", json.dumps([str(second), "smoke.py"]))
                run.assert_not_called()
            with patch.object(locks.sys, "executable", str(first)), \
                 patch.object(locks.subprocess, "run", side_effect=RuntimeError("reached pip check")):
                with self.assertRaisesRegex(RuntimeError, "reached pip check"):
                    locks.validate("fd", json.dumps([str(first), "smoke.py"]))

    def test_smoke_must_use_target_python(self):
        with self.assertRaises(ValueError):
            locks.validate("fd", json.dumps(["different-python", "smoke.py"]))


if __name__ == "__main__":
    unittest.main()
