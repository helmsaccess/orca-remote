from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from orca_remote.braille_runtime import BrailleStatus
from orca_remote.brltty_service import BrlttyService


class BrlttyServiceFilesTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.root = Path(self.work.name)
        self.status = BrailleStatus(self.root, ":99")
        self.screen = self.root / "stock/libbrlttyxa2.so"
        self.screen.parent.mkdir()
        self.screen.write_bytes(b"test screen stub")
        self.services = []

    def tearDown(self):
        for service in self.services:
            service.close()
        self.work.cleanup()

    def module(self, name):
        directory = self.root / name
        directory.mkdir()
        module = directory / "libbrlttybnr.so"
        module.write_bytes(b"explicit test module stub")
        (directory / "build.json").write_text(
            json.dumps(
                {
                    "artifact": module.name,
                    "brltty": "6.9.1",
                    "sha256": hashlib.sha256(module.read_bytes()).hexdigest(),
                }
            )
        )
        return directory

    def service(self, directory):
        value = BrlttyService(self.status, self.root / "unused-test-socket", directory, self.screen)
        self.services.append(value)
        return value

    def test_upgrade_repoints_only_owned_runtime_links(self):
        old = self.module("old")
        new = self.module("new")
        self.service(old)
        self.service(new)
        link = self.status.work / "drivers/libbrlttybnr.so"
        self.assertTrue(link.is_symlink())
        self.assertEqual(new / link.name, link.resolve())
        self.assertEqual(b"explicit test module stub", (old / link.name).read_bytes())

    def test_unexpected_regular_runtime_file_is_preserved(self):
        module = self.module("module")
        self.service(module)
        link = self.status.work / "drivers/libbrlttybnr.so"
        link.unlink()
        link.write_bytes(b"preserve")
        with self.assertRaises(PermissionError):
            self.service(module)
        self.assertEqual(b"preserve", link.read_bytes())

    def test_bad_build_hash_is_rejected(self):
        module = self.module("module")
        (module / "libbrlttybnr.so").write_bytes(b"modified")
        with self.assertRaises(ValueError):
            self.service(module)


if __name__ == "__main__":
    unittest.main()
