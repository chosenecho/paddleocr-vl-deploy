import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from amd_server.engine import Engine, flags


class DeviceGuards(unittest.TestCase):
    def test_missing_weights(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                Engine(tmp)

    def test_no_fallback(self):
        for hip, available in ((None, True), ("7", False)):
            fake = SimpleNamespace(
                version=SimpleNamespace(hip=hip),
                cuda=SimpleNamespace(is_available=lambda: available),
            )
            with TemporaryDirectory() as tmp, patch.dict(sys.modules, torch=fake):
                Path(tmp, "model.safetensors").touch()
                with self.assertRaisesRegex(RuntimeError, "ROCm device unavailable"):
                    Engine(tmp)

    def test_page_warnings(self):
        self.assertEqual(flags("   ", False), ["empty"])
        self.assertEqual(flags("first line", True), ["truncated"])
        self.assertEqual(flags("abcde" * 5, True), ["truncated", "repetition"])
        self.assertEqual(flags("Series" + " " * 40 + "No. 4", False), [])
        self.assertEqual(flags("long text\n" * 5, False), ["repetition"])
        self.assertEqual(flags("1234", False), [])
