from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from orca_remote.routing import REMOTE, RoutingPolicy
from orca_remote.runtime import RuntimeStatus, display_name


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.status = RuntimeStatus(self.directory, ":200")

    def tearDown(self):
        self.temp.cleanup()

    def test_fresh_private_state_and_display_alias(self):
        self.status.publish(True)
        self.assertTrue(self.status.ready())
        self.assertTrue(RuntimeStatus(self.directory, ":200.0").ready())
        self.assertFalse(RuntimeStatus(self.directory, ":201").ready())
        self.assertEqual(0o600, self.status.path.stat().st_mode & 0o777)

    def test_missing_stale_and_future_states_fail_closed(self):
        self.assertFalse(self.status.ready())
        self.status.publish(True)
        data = json.loads(self.status.path.read_text())
        self.assertFalse(self.status.ready(now=data["updated"] + 4))
        self.assertFalse(self.status.ready(now=data["updated"] - 1))
        self.status.publish(False)
        self.assertFalse(self.status.ready())

    def test_public_file_and_symlink_are_rejected(self):
        self.status.publish(True)
        self.status.path.chmod(0o644)
        self.assertFalse(self.status.ready())
        original = self.directory / "elsewhere"
        self.status.path.rename(original)
        self.status.path.symlink_to(original)
        self.assertFalse(self.status.ready())

    def test_unsafe_parent_is_rejected(self):
        self.directory.chmod(0o755)
        with self.assertRaises(PermissionError):
            RuntimeStatus(self.directory, ":200")

    def test_invalid_metadata_cannot_claim_ready(self):
        self.status.publish(True)
        original = json.loads(self.status.path.read_text())
        for key, value in [
            ("version", True),
            ("uid", -1),
            ("pid", True),
            ("pid", 2147483647),
            ("updated", float("inf")),
            ("updated", "recent"),
            ("display", ":201.0"),
            ("ready", 1),
        ]:
            data = dict(original)
            data[key] = value
            self.status.path.write_text(json.dumps(data))
            with self.subTest(key=key, value=value):
                self.assertFalse(self.status.ready())

    def test_fifo_is_not_read_or_blocked(self):
        os.mkfifo(self.status.path)
        start = time.monotonic()
        self.assertFalse(self.status.ready())
        self.assertLess(time.monotonic() - start, 0.2)

    def test_display_is_local_and_bounded(self):
        self.assertEqual(":200.0", display_name(":200"))
        for display in ["host:10", ":../../file", ":1;reboot", "", ":123456"]:
            with self.subTest(display=display), self.assertRaises(ValueError):
                display_name(display)


class RoutingTests(unittest.TestCase):
    def test_auto_remote_then_local_fallback_then_reconnect(self):
        policy = RoutingPolicy("espeak-ng")
        target = policy.choose(True, "espeak-ng")
        self.assertEqual(REMOTE, target)
        policy.applied("espeak-ng", target)
        target = policy.choose(False, REMOTE)
        self.assertEqual("espeak-ng", target)
        policy.applied(REMOTE, target)
        self.assertEqual(REMOTE, policy.choose(True, "espeak-ng"))

    def test_user_override_disables_automatic_switching(self):
        policy = RoutingPolicy()
        policy.applied("espeak-ng", REMOTE)
        self.assertIsNone(policy.choose(True, "another-user-synth"))
        self.assertFalse(policy.automatic)
        self.assertIsNone(policy.choose(True, "another-user-synth"))

    def test_remembers_real_local_voice_backend(self):
        policy = RoutingPolicy()
        policy.applied("custom-local", REMOTE)
        self.assertEqual("custom-local", policy.fallback)
        self.assertEqual("custom-local", policy.choose(False, REMOTE))

    def test_already_selected_remote_can_be_safely_adopted(self):
        policy = RoutingPolicy()
        self.assertIsNone(policy.choose(True, REMOTE))
        self.assertEqual("espeak-ng", policy.choose(False, REMOTE))

    def test_manual_mode_keeps_its_synthesizer(self):
        policy = RoutingPolicy(automatic=False)
        self.assertIsNone(policy.choose(True, "espeak-ng"))
