"""Compare book-v1 documentation, generated OpenAPI and the portable server payload."""

import json
from pathlib import Path
import re
import tarfile
import tempfile
import unittest

from amd_server import contract, service
from deploy.amd import release

ROOT = Path(__file__).resolve().parents[1]


class BookContract(unittest.TestCase):
    def test_documented_routes_and_task_schema(self):
        guide = service.guide()
        spec = service.app.openapi()
        self.assertEqual(spec["info"]["version"], "book-v1")
        self.assertIn("book-v1", guide)
        routes = set()
        for method, path in re.findall(r"^\|(GET|POST|DELETE) ([^|]+)\|", guide, re.M):
            for alternative in path.split(" 或 "):
                routes.add((method.lower(), alternative.partition("?")[0]))
        paths = spec["paths"]
        actual = {(m, p) for p, ops in paths.items() for m in ops if p != "/guide"}
        actual.remove(("post", "/control/{action}"))
        actual.update({("post", "/control/pause"), ("post", "/control/resume")})
        self.assertEqual(routes, actual)
        self.assertIn("202", paths["/tasks"]["post"]["responses"])
        ack = paths["/tasks/{id}/ack"]["post"]
        self.assertIn(
            ("checksum", "query", True),
            {(p["name"], p["in"], p["required"]) for p in ack["parameters"]},
        )
        for method, path in actual:
            if path.startswith("/control/"):
                path = "/control/{action}"
            if path not in {"/health", "/tasks/policy"}:
                self.assertEqual(paths[path][method]["security"], [{"HTTPBearer": []}])
        task = paths["/tasks/{id}"]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        self.assertEqual(task["$ref"], "#/components/schemas/Task")
        fields = spec["components"]["schemas"]["Task"]["properties"]
        example = json.loads(re.search(r"```json\s+(.+?)```", guide, re.S).group(1))
        self.assertEqual(set(fields), set(example))
        contract.Task.model_validate(example, strict=True)
        self.assertEqual(
            set(fields["state"]["enum"]),
            {
                "queued",
                "running",
                "ready",
                "failed",
                "cancelled",
                "expired",
                "delivered",
            },
        )
        for state in fields["state"]["enum"]:
            self.assertRegex(guide, rf"(?m)^\|[^|]*\b{state}\b[^|]*\|")

    def test_reproducible_release(self):
        expected = {
            p.relative_to(ROOT).as_posix() for p in (ROOT / "amd_server").glob("*.py")
        }
        expected.update({"docs/BOOK_API.md", "pyproject.toml", "uv.lock", ".python-version"})
        expected.update(
            {
                "docs/BOOK_ARTIFACT.md",
                "schemas/manifest.v1.schema.json",
                "schemas/pages.v1.schema.json",
            }
        )
        expected.update(
            "deploy/amd/" + p
            for p in (
                "install.sh",
                "doctor.sh",
                "switch.sh",
                "release.py",
                "guard.ps1",
                "seed.py",
                "requirements.lock",
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "server.tgz"
            self.assertEqual(
                release.package(dest), release.package(Path(tmp) / "second.tgz")
            )
            with tarfile.open(dest) as archive:
                self.assertCountEqual(archive.getnames(), expected)
                for item in archive:
                    self.assertTrue(item.isfile())
                    data = archive.extractfile(item).read()
                    self.assertEqual(
                        data, (ROOT / item.name).read_bytes().replace(b"\r\n", b"\n")
                    )
