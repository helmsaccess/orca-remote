"""Ending the session host: xfreerdp must never stay behind."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from orca_remote import session_host, session_state

ROOT = Path(__file__).resolve().parents[1]

try:
    from gi.repository import GLib  # noqa: F401

    HAVE_GLIB = True
except ImportError:
    HAVE_GLIB = False

# A process like the session host's end: a child, a GLib main loop that the
# signals stop, and the child ended afterwards.
HOST = """
import subprocess, sys
from gi.repository import GLib
from orca_remote import session_host

child = subprocess.Popen([sys.executable, "-c", sys.argv[2]], text=True)
loop = GLib.MainLoop()
session_host.stop_on_signals(session_host.signal_source(), loop.quit)
with open(sys.argv[1], "w") as handle:
    handle.write(str(child.pid))
try:
    loop.run()
finally:
    session_host.end_child(child, 2.0)
print("ended", child.returncode)
"""
CHILD = "import time; time.sleep(60)"
STUBBORN_CHILD = (
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print('ready', flush=True); time.sleep(60)"
)


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


@unittest.skipUnless(HAVE_GLIB, "needs PyGObject")
class StopSignalTests(unittest.TestCase):
    def run_host(self, number: int) -> None:
        with tempfile.TemporaryDirectory() as name:
            pid_file = Path(name) / "child"
            host = subprocess.Popen(
                [sys.executable, "-c", HOST, str(pid_file), CHILD],
                env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                stdout=subprocess.PIPE,
                text=True,
            )
            try:
                end = time.monotonic() + 10
                while not (pid_file.exists() and pid_file.read_text()):
                    self.assertLess(time.monotonic(), end, "host did not start")
                    time.sleep(0.02)
                child = int(pid_file.read_text())
                self.assertTrue(_alive(child))
                host.send_signal(number)
                output, _ = host.communicate(timeout=10)
            finally:
                if host.poll() is None:
                    host.kill()
                    host.wait()
            self.assertEqual(0, host.returncode)
            self.assertEqual(f"ended {-signal.SIGTERM}\n", output)
            self.assertFalse(_alive(child))

    def test_each_stop_signal_ends_the_child_before_the_host(self):
        self.assertEqual(
            (signal.SIGTERM, signal.SIGINT, signal.SIGHUP), session_host.STOP_SIGNALS
        )
        for number in session_host.STOP_SIGNALS:
            with self.subTest(signal=number):
                self.run_host(number)


# A parent that starts a child the way the session host starts xfreerdp and then waits.
PARENT = """
import subprocess, sys, time
from orca_remote import session_host

child = subprocess.Popen(session_host.with_parent_death_signal([sys.executable, "-c", sys.argv[1]]))
print(child.pid, flush=True)
time.sleep(60)
"""


class ParentDeathTests(unittest.TestCase):
    def test_without_setpriv_the_command_is_unchanged(self):
        with mock.patch("shutil.which", return_value=None):
            self.assertEqual(["xfreerdp", "/v:x"], session_host.with_parent_death_signal(["xfreerdp", "/v:x"]))

    def test_with_setpriv_the_command_gets_the_parent_death_signal(self):
        with mock.patch("shutil.which", return_value="/usr/bin/setpriv"):
            self.assertEqual(
                ["/usr/bin/setpriv", "--pdeathsig", "TERM", "--", "xfreerdp", "/v:x"],
                session_host.with_parent_death_signal(["xfreerdp", "/v:x"]),
            )

    @unittest.skipUnless(shutil.which("setpriv"), "needs setpriv of util-linux")
    def test_a_killed_host_takes_its_child_along(self):
        parent = subprocess.Popen(
            [sys.executable, "-c", PARENT, CHILD],
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            stdout=subprocess.PIPE,
            text=True,
        )
        assert parent.stdout is not None
        try:
            child = int(parent.stdout.readline())
            self.assertTrue(_alive(child))
            parent.kill()
            parent.wait()
            end = time.monotonic() + 10
            while _alive(child):
                self.assertLess(time.monotonic(), end, "the child outlived its killed parent")
                time.sleep(0.02)
        finally:
            parent.stdout.close()
            if parent.poll() is None:
                parent.kill()
                parent.wait()


class RefusalTests(unittest.TestCase):
    def test_a_refused_start_leaves_an_end_record_with_the_reason_and_does_not_wait(self):
        with tempfile.TemporaryDirectory() as name, mock.patch("sys.stderr"):
            path = Path(name) / "session.json"
            started = time.monotonic()
            self.assertEqual(1, session_host.refuse(path, "Büro", "addin_missing"))
            self.assertLess(time.monotonic() - started, 0.5)
            found = session_state.read(path)
            assert found is not None
            self.assertEqual(
                session_state.SessionState(
                    "Büro", os.getpid(), error="addin_missing", ended=True
                ),
                found[0],
            )


class EndChildTests(unittest.TestCase):
    def test_a_child_that_ignores_the_request_is_killed(self):
        child = subprocess.Popen(
            [sys.executable, "-c", STUBBORN_CHILD], stdout=subprocess.PIPE, text=True
        )
        assert child.stdout is not None
        try:
            self.assertEqual("ready\n", child.stdout.readline())
            started = time.monotonic()
            session_host.end_child(child, 0.3)
            self.assertEqual(-signal.SIGKILL, child.returncode)
            self.assertGreaterEqual(time.monotonic() - started, 0.3)
        finally:
            child.stdout.close()
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_an_ended_child_is_left_alone(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"], text=True)
        child.wait()
        session_host.end_child(child, 0.3)
        self.assertEqual(0, child.returncode)


if __name__ == "__main__":
    unittest.main()
