"""The log of sessions: what a line holds, and that the file stays small."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orca_remote import session_log
from orca_remote.session_log import SessionLog


class SessionLogTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state/orca-remote/sessions.log"

    def log(self, **values: object) -> SessionLog:
        return SessionLog(self.path, pid=4711, clock=lambda: 0.0, **values)  # type: ignore[arg-type]

    def test_an_event_is_one_line_with_time_process_and_values(self):
        self.log().event("end", reason="logged_off", closed=False, xfreerdp=12, peer=None)
        self.assertRegex(
            self.path.read_text(),
            r"\A19(69|70)-\d\d-\d\dT\d\d:\d\d:00[+-]\d{4} \[4711\] "
            r"end reason=logged_off closed=no xfreerdp=12 peer=none\n\Z",
        )

    def test_text_from_outside_stays_one_short_word(self):
        self.log().event("peer", software="RD Access\nOrca Mod 2.0.5 " + "x" * 200)
        (line,) = self.path.read_text().splitlines()
        word = line.split("software=")[1]
        self.assertTrue(word.startswith("RD_Access_Orca_Mod_2.0.5_xxx"))
        self.assertEqual(session_log.VALUE_LIMIT, len(word))

    def test_file_and_directory_are_the_users_alone(self):
        self.log().event("start")
        self.assertEqual(0o600, stat.S_IMODE(self.path.stat().st_mode))
        self.assertEqual(0o700, stat.S_IMODE(self.path.parent.stat().st_mode))

    def test_a_full_file_becomes_the_one_earlier_file(self):
        log = self.log(max_bytes=200)
        for number in range(40):
            log.event("teardown", step=f"step-{number}", result="done")
        earlier = self.path.with_name("sessions.log.1")
        self.assertEqual(
            ["sessions.log", "sessions.log.1"], sorted(p.name for p in self.path.parent.iterdir())
        )
        self.assertLessEqual(self.path.stat().st_size, 200)
        self.assertLessEqual(earlier.stat().st_size, 200)
        # Nothing is lost between the two, and the last event is in the current file.
        self.assertTrue(self.path.read_text().endswith("step=step-39 result=done\n"))
        first = int(earlier.read_text().split("step=step-")[1].split()[0])
        lines = earlier.read_text().splitlines() + self.path.read_text().splitlines()
        self.assertEqual(
            [f"step=step-{number}" for number in range(first, 40)],
            [line.split()[3] for line in lines],
        )

    def test_a_log_that_cannot_be_written_does_not_stop_the_session(self):
        self.path.parent.parent.mkdir()
        self.path.parent.write_text("not a directory")
        self.log().event("start")

    def test_the_default_place_is_the_state_directory(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/somewhere/state"}):
            self.assertEqual(Path("/somewhere/state/orca-remote/sessions.log"), SessionLog().path)
        with mock.patch.dict(os.environ, {"HOME": "/home/someone"}):
            os.environ.pop("XDG_STATE_HOME", None)
            self.assertEqual(
                Path("/home/someone/.local/state/orca-remote/sessions.log"), SessionLog().path
            )


if __name__ == "__main__":
    unittest.main()
