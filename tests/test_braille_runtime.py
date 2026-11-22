from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from orca_remote.braille_runtime import BrailleStatus, EndpointInfo
from orca_remote.runtime import RuntimeStatus


class BrailleStatusTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.root = Path(self.work.name)
        self.status = BrailleStatus(self.root, ":42")
        self.status.work.mkdir(mode=0o700)
        fd = os.open(self.status.auth, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(bytes(32))
        self.info = EndpointInfo(50000, os.getpid(), 40, 1, self.status.auth)

    def tearDown(self):
        self.work.cleanup()

    def test_exact_private_info_and_separate_speech_health(self):
        speech = RuntimeStatus(self.root, ":42")
        self.status.publish(self.info)
        self.assertEqual(self.info, self.status.read())
        self.assertEqual("127.0.0.1:45899", self.status.read().host)
        self.assertFalse(speech.ready())
        self.assertEqual(0o600, self.status.path.stat().st_mode & 0o777)
        self.status.publish(None)
        self.assertIsNone(self.status.read())

    def test_info_cannot_point_at_remote_or_arbitrary_authentication(self):
        self.status.publish(self.info)
        valid = json.loads(self.status.path.read_text())
        for field, value in (
            ("port", True),
            ("port", 4101),
            ("port", 65536),
            ("columns", 513),
            ("rows", 17),
            ("pid", -1),
            ("display", ":43.0"),
            ("host", "remote.invalid"),
        ):
            with self.subTest(field=field, value=value):
                changed = dict(valid)
                changed[field] = value
                self.status.path.write_text(json.dumps(changed))
                self.assertIsNone(self.status.read())

    def test_expired_health_and_exposed_key_are_not_ready(self):
        self.status.publish(self.info)
        self.status.auth.chmod(0o644)
        self.assertIsNone(self.status.read())
        self.status.auth.chmod(0o600)
        health = json.loads(self.status.health.path.read_text())
        health["updated"] -= 10
        self.status.health.path.write_text(json.dumps(health))
        self.assertIsNone(self.status.read())

    def test_info_symlink_is_not_followed(self):
        self.status.publish(self.info)
        original = self.status.path.read_bytes()
        target = self.root / "other"
        target.write_bytes(original)
        self.status.path.unlink()
        self.status.path.symlink_to(target)
        self.assertIsNone(self.status.read())


if __name__ == "__main__":
    unittest.main()
