from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from orca_remote import session_state
from orca_remote.session_state import SessionState


class RecordTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "session.json"

    def test_a_written_state_is_read_back_from_a_private_file(self):
        state = SessionState("Büro", 4711, True, False, ("keys_not_kept",), "NVDA 2026.1")
        session_state.write(self.path, state)
        self.assertEqual(0o600, self.path.stat().st_mode & 0o777)
        self.assertEqual([self.path.name], os.listdir(self.path.parent))
        found = session_state.read(self.path)
        assert found is not None
        self.assertEqual(state, found[0])
        self.assertLess(found[1], 5.0)

    def test_the_end_record_keeps_title_and_process_and_names_the_reason(self):
        running = SessionState("Büro", 4711, True, True, ("keys_not_kept",), "peer")
        ended = running.end("logged_off", closed=False)
        self.assertEqual(
            SessionState("Büro", 4711, False, False, ("keys_not_kept",), "peer", "logged_off", True),
            ended,
        )
        self.assertTrue(running.end(None, closed=True).closed)

    def test_no_file_is_told_apart_from_an_unusable_one(self):
        self.assertIsNone(session_state.read(self.path))
        for text in ("", "{", "[]", '"x"', "x" * 20000):
            with self.subTest(text=text[:10]):
                self.path.write_text(text)
                found = session_state.read(self.path)
                assert found is not None
                self.assertEqual(SessionState(), found[0])

    def test_the_age_of_the_file_is_reported(self):
        session_state.write(self.path, SessionState("Büro", 4711))
        past = time.time() - 120
        os.utime(self.path, (past, past))
        found = session_state.read(self.path)
        assert found is not None
        self.assertGreater(found[1], 100)

    def test_unusable_values_are_left_out(self):
        state = session_state.parse(
            '{"title": "a\\nb", "pid": "7", "speech": 1, "notices": ["ok", 3, "x\\u0000"], '
            '"peer": 5, "error": ["e"], "ended": "yes", "closed": null}'
        )
        self.assertEqual(SessionState(notices=("ok",)), state)
        self.assertIsNone(session_state.parse('{"pid": 1}').pid)
        self.assertIsNone(session_state.parse('{"pid": true}').pid)

    def test_leftovers_of_a_killed_host_are_removed(self):
        directory = self.path.parent
        for name in (
            "session-55.status",
            "session-55.action",
            "session-55.log",
            "session-55.end",
            "session-56.log",
        ):
            (directory / name).write_text("x")
        session_state.remove_leftovers(directory, 55)
        self.assertEqual(["session-56.log"], os.listdir(directory))
        session_state.remove_leftovers(directory, 55)


class ProcessTests(unittest.TestCase):
    def test_this_process_is_alive(self):
        self.assertTrue(session_state.process_alive(os.getpid()))

    def test_an_ended_process_is_not_alive_even_before_it_is_collected(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            end = time.monotonic() + 10
            while session_state.process_alive(child.pid):
                self.assertLess(time.monotonic(), end, "the ended child still counts as alive")
                time.sleep(0.02)
            # Not collected yet: the process entry still exists.
            self.assertTrue(Path(f"/proc/{child.pid}").exists())
        finally:
            child.wait()
        self.assertFalse(session_state.process_alive(child.pid))

    def test_a_vanished_host_ends_the_session_without_a_reason(self):
        running = SessionState("Büro", 4711, True, True)
        self.assertIs(running, session_state.settled(running, alive=True))
        self.assertEqual(
            SessionState("Büro", 4711, ended=True), session_state.settled(running, alive=False)
        )
        ended = running.end("logged_off", closed=False)
        self.assertIs(ended, session_state.settled(ended, alive=False))
        without_process = SessionState("Büro")
        self.assertIs(without_process, session_state.settled(without_process, alive=False))


if __name__ == "__main__":
    unittest.main()
