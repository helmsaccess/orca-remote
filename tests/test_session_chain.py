"""The session host as a whole on an X display, with stand-ins for xfreerdp and the remote side.

Needs a display with a window manager that is not the user's desktop: the
session window covers the screen.  ``ORCA_REMOTE_TEST_DISPLAY`` names it, for
example a rootful Xwayland in a headless compositor with marco; without the
variable the tests are skipped.  Nothing connects anywhere: the stand-in for
xfreerdp puts a window into the session window and plays the remote side on
the channel socket.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from orca_remote import session_state

ROOT = Path(__file__).resolve().parents[1]
DISPLAY = os.environ.get("ORCA_REMOTE_TEST_DISPLAY", "")

# Stands in for xfreerdp.  FAKE_RDP names what it does, FAKE_RDP_PID the file for its
# process number.
FAKE_XFREERDP = r'''#!/usr/bin/env python3
import ctypes, ctypes.util, json, os, signal, socket, sys, time

mode = os.environ["FAKE_RDP"].split(",")
with open(os.environ["FAKE_RDP_PID"], "w") as handle:
    handle.write(str(os.getpid()))
if "stubborn" in mode:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
head = "[10:21:34:123] [4242:4243] [ERROR][com.freerdp.core] - "
if "logon_failed" in mode:
    print(head + "[nla_recv_pdu]: ERRCONNECT_LOGON_FAILURE [0x00020014]", file=sys.stderr)
    raise SystemExit(131)
if "unreachable" in mode:
    print(head + "[get_next_addrinfo]: ERRCONNECT_CONNECT_FAILED [0x00020006]", file=sys.stderr)
    raise SystemExit(131)
if "no_desktop" in mode:
    time.sleep(120)


def logged_off(*_args):
    # The remote user signed out: xfreerdp names it and ends.
    sys.stderr.write(head + "[rdp_set_error_info]: ERRINFO_LOGOFF_BY_USER [0x0001000C]\n")
    sys.stderr.flush()
    os._exit(12)


if "logoff" in mode:
    signal.signal(signal.SIGALRM, logged_off)
    signal.alarm(3)
parent = next(int(a.split(":", 1)[1]) for a in sys.argv if a.startswith("/parent-window:"))
x = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
x.XOpenDisplay.restype = ctypes.c_void_p
x.XCreateSimpleWindow.restype = ctypes.c_ulong
x.XCreateSimpleWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong] + [ctypes.c_int] * 2 + [
    ctypes.c_uint] * 3 + [ctypes.c_ulong] * 2
x.XMapWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
x.XFlush.argtypes = [ctypes.c_void_p]
display = ctypes.c_void_p(x.XOpenDisplay(None))
window = x.XCreateSimpleWindow(display, parent, 0, 0, 200, 100, 0, 0, 0)
x.XMapWindow(display, window)
x.XFlush(display)
if "denied" in mode:
    time.sleep(0.5)
    print(head + "[rdp_set_error_info]: ERRINFO_SERVER_DENIED_CONNECTION [0x00010007]",
          file=sys.stderr)
    raise SystemExit(1)
path = os.path.join(os.environ["XDG_RUNTIME_DIR"], "orca-remote", "client-speech.sock")


def hello(version, software):
    message = {"type": "protocol_version", "version": version, "channel": "NVDA-SPEECH",
               "software": software}
    return json.dumps(message).encode() + b"\n"


FIRST = {
    # A pickle, as the protocol before version 3 sent.
    "old_peer": b"\x80\x04\x95\x1a\x00\x00\x00\x00\x00\x00\x00",
    "newer_peer": hello(5, "RD Access Orca Mod 9.0"),
    "good_peer": hello(4, "RD Access Orca Mod 2.0.5-orca.29"),
}
first = next((data for name, data in FIRST.items() if name in mode), None)
while True:
    if first is None:
        time.sleep(1)
        continue
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.connect(path)
            channel.sendall(first)
            while channel.recv(65536):
                pass
    except OSError:
        pass
    # The remote side asks for a refused channel again.
    time.sleep(0.5)
'''

# The session host with the add-in taken as installed, without Speech Dispatcher and
# with short times of the guard: desktop, warning, end, settle.
HOST = """
import functools, os, sys
from pathlib import Path
from orca_remote import client_output, session_errors, session_guard, session_host


class Speaker:
    def __init__(self, *_args, **_values):
        pass

    def __getattr__(self, _name):
        return lambda *_args, **_values: None


class NoSpeaker:
    def __init__(self, *_args, **_values):
        raise OSError("no speech service")


session_errors.ADDIN_DIRECTORIES = (Path(sys.argv[1]),)
client_output.SpeechdSpeaker = NoSpeaker if os.environ.get("TEST_NO_SPEECH_SERVICE") else Speaker
desktop, warn, end, settle = (float(value) for value in sys.argv[2].split(","))
session_guard.SpeechGuard = functools.partial(
    session_guard.SpeechGuard,
    desktop_seconds=desktop, warn_seconds=warn, end_seconds=end, settle_seconds=settle,
)
raise SystemExit(session_host.run(sys.argv[3:]))
"""

# A local window, which must have the focus again when a session is over.  With an
# argument it is a window of that kind: DOCK as a panel is, DESKTOP as the desktop is.
LOCAL_WINDOW = """
import sys
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gtk
window = Gtk.Window(title="local window of the test")
if len(sys.argv) > 1:
    window.set_type_hint(getattr(Gdk.WindowTypeHint, sys.argv[1]))
window.show_all()
window.connect("realize", lambda *_: None)
print(window.get_window().get_xid(), flush=True)
Gtk.main()
"""


# Prints the time stamp of every request to activate a window that a client sends to
# the window manager.
ACTIVATION_LISTENER = """
import ctypes, ctypes.util

x = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
x.XOpenDisplay.restype = ctypes.c_void_p
x.XDefaultRootWindow.restype = ctypes.c_ulong
x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
x.XInternAtom.restype = ctypes.c_ulong
x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
x.XSelectInput.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_long]
x.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
x.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]


class Message(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("window", ctypes.c_ulong),
                ("message_type", ctypes.c_ulong), ("format", ctypes.c_int),
                ("data", ctypes.c_long * 5)]


class Event(ctypes.Union):
    _fields_ = [("message", Message), ("pad", ctypes.c_long * 24)]


display = ctypes.c_void_p(x.XOpenDisplay(None))
active = x.XInternAtom(display, b"_NET_ACTIVE_WINDOW", 0)
x.XSelectInput(display, x.XDefaultRootWindow(display), 1 << 19)
x.XSync(display, 0)
print("listening", flush=True)
event = Event()
while True:
    x.XNextEvent(display, ctypes.byref(event))
    if event.message.type == 33 and event.message.message_type == active:
        print(event.message.data[1] & 0xFFFFFFFF, flush=True)
"""


def _input_focus() -> int:
    """The window with the keyboard focus of the test display; 0 none, 1 the pointer's."""
    x = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
    x.XOpenDisplay.restype = ctypes.c_void_p
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x.XGetInputFocus.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int)
    ]  # fmt: skip
    x.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = ctypes.c_void_p(x.XOpenDisplay(DISPLAY.encode()))
    focus, revert = ctypes.c_ulong(), ctypes.c_int()
    x.XGetInputFocus(display, ctypes.byref(focus), ctypes.byref(revert))
    x.XCloseDisplay(display)
    return int(focus.value)


def _alive(pid: int) -> bool:
    return session_state.process_alive(pid)


def _wait(condition, seconds: float, what: str) -> None:  # type: ignore[no-untyped-def]
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= end:
            raise AssertionError(f"timed out: {what}")
        time.sleep(0.05)


@unittest.skipUnless(DISPLAY, "needs ORCA_REMOTE_TEST_DISPLAY, an X display for tests")
@unittest.skipUnless(shutil.which("xprop") and shutil.which("wmctrl"), "needs xprop and wmctrl")
class SessionChainTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.runtime = self.base / "run"
        self.runtime.mkdir(mode=0o700)
        self.files = self.runtime / "orca-remote"
        addins = self.base / "addins"
        addins.mkdir()
        (addins / "liborca-remote-client.so").touch()
        self.fake = self.base / "xfreerdp"
        self.fake.write_text(FAKE_XFREERDP)
        self.fake.chmod(0o700)
        self.fake_pid = self.base / "xfreerdp.pid"
        self.environment = {
            **os.environ,
            "DISPLAY": DISPLAY,
            "GDK_BACKEND": "x11",
            "NO_AT_BRIDGE": "1",
            "XDG_RUNTIME_DIR": str(self.runtime),
            "XDG_STATE_HOME": str(self.base / "state"),
            "PYTHONPATH": str(ROOT / "src"),
            "FAKE_RDP_PID": str(self.fake_pid),
        }
        self.environment.pop("WAYLAND_DISPLAY", None)
        self.local, self.local_window = self.open_window()
        _wait(lambda: self.active_window() == self.local_window, 10, "local window active")
        self.host: subprocess.Popen[str] | None = None
        self.addins = addins

    def open_window(self, kind: str | None = None) -> tuple[subprocess.Popen[str], int]:
        process = subprocess.Popen(
            [sys.executable, "-c", LOCAL_WINDOW, *([kind] if kind else [])],
            env=self.environment,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(self.end, process)
        assert process.stdout is not None
        self.addCleanup(process.stdout.close)
        return process, int(process.stdout.readline())

    def leave_only(self, kind: str) -> int:
        """Closes the local window; a window of the kind is all that is left.  Returns it."""
        _process, window = self.open_window(kind)
        self.end(self.local)
        _wait(lambda: self.active_window() != self.local_window, 10, "local window closed")
        return window

    @staticmethod
    def end(process: subprocess.Popen[str]) -> None:
        if process.poll() is None:
            process.kill()
        process.wait()

    def active_window(self) -> int:
        output = subprocess.run(
            ["xprop", "-root", "_NET_ACTIVE_WINDOW"],
            env=self.environment, capture_output=True, text=True, timeout=10, check=True,
        ).stdout  # fmt: skip
        found = re.search(r"window id # (0x[0-9a-f]+)", output)
        return int(found[1], 16) if found else 0

    def start(self, mode: str, times: str = "20,20,20,1", **environment: str) -> None:
        self.host = subprocess.Popen(
            [
                sys.executable, "-c", HOST, str(self.addins), times,
                "--title", "Büro", "--no-braille", "--xfreerdp", str(self.fake), "--", "/v:test",
            ],
            env={**self.environment, "FAKE_RDP": mode, **environment},
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )  # fmt: skip
        self.addCleanup(self.end, self.host)
        assert self.host.stderr is not None
        self.addCleanup(self.host.stderr.close)
        if not environment:
            _wait(self.fake_pid.exists, 15, "the stand-in for xfreerdp started")

    def state(self) -> session_state.SessionState:
        found = session_state.read(self.files / "session.json")
        return found[0] if found is not None else session_state.SessionState()

    def wait_for_desktop(self) -> None:
        """The session window is active and holds the window of the stand-in."""
        _wait(
            lambda: self.active_window() not in (0, self.local_window), 15, "session window active"
        )

    def assert_ended(
        self,
        error: str | None,
        closed: bool,
        seconds: float = 15,
        peer: str | None = None,
        local: bool = True,
    ) -> session_state.SessionState:
        """The session host ended by itself and left only the end record."""
        assert self.host is not None
        try:
            self.host.wait(seconds)
        except subprocess.TimeoutExpired:
            self.fail("the session host did not end")
        state = self.state()
        self.assertEqual(
            session_state.SessionState(
                "Büro", self.host.pid, error=error, peer=peer, ended=True, closed=closed,
                notices=state.notices,
            ),
            state,
        )  # fmt: skip
        if self.fake_pid.exists():
            self.assertFalse(_alive(int(self.fake_pid.read_text())), "xfreerdp stayed behind")
        # The file of the end keys belongs to the Orca extension.
        left = {path.name for path in self.files.iterdir()} - {"session-end-keys"}
        self.assertEqual({"session.json"}, left)
        if local:
            _wait(lambda: self.active_window() == self.local_window, 5, "local window active again")
        # Without a window that has the keyboard focus, the keys of the window manager
        # and of the panel do nothing.
        _wait(lambda: _input_focus() != 0, 3, "the keyboard focus is on the desktop again")
        return state

    def log(self) -> str:
        return (self.base / "state/orca-remote/sessions.log").read_text(encoding="utf-8")

    def test_a_remote_side_of_an_earlier_protocol_ends_the_session(self):
        self.start("old_peer")
        state = self.assert_ended("incompatible_older", closed=False)
        self.assertEqual((), state.notices)

    def test_a_remote_side_of_a_later_protocol_ends_the_session_and_is_named(self):
        self.start("newer_peer")
        self.assert_ended("incompatible_newer", closed=False, peer="RD Access Orca Mod 9.0")

    def test_a_desktop_without_speech_is_announced_and_then_ended(self):
        self.start("silent", "20,1,4,1")
        _wait(lambda: self.state().notices == ("no_remote_speech",), 10, "the notice")
        self.assertFalse(self.state().ended)
        state = self.assert_ended("silent_session", closed=False)
        self.assertEqual(("no_remote_speech",), state.notices)

    def test_a_connection_that_shows_no_desktop_is_ended(self):
        self.start("no_desktop", "2,20,20,1")
        self.assert_ended("connect_failed", closed=False)

    def test_a_refused_logon_and_an_unreachable_computer_are_named(self):
        for mode in ("logon_failed", "unreachable"):
            with self.subTest(mode=mode):
                self.fake_pid.unlink(missing_ok=True)
                self.start(mode)
                self.assert_ended(mode, closed=False)

    def test_a_connection_the_remote_computer_denies_is_named(self):
        self.start("denied")
        self.assert_ended("denied_by_server", closed=False)

    def test_a_session_with_speech_goes_on_until_the_end_command(self):
        self.start("good_peer", "20,1,2,1")
        _wait(lambda: self.state().speech, 10, "speech connected")
        self.wait_for_desktop()
        time.sleep(3)
        self.assertFalse(self.state().ended)
        self.assertEqual((), self.state().notices)
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.sendto(b"end", str(self.files / "session-control.sock"))
        self.assert_ended(None, closed=True)

    def test_the_end_key_seen_by_the_action_script_ends_the_session(self):
        self.start("good_peer")
        self.wait_for_desktop()
        assert self.host is not None
        script = self.files / f"session-{self.host.pid}.action"
        (self.files / "session-end-keys").write_text("shift+ctrl+alt+q\n")
        for key, answer in (("ctrl+alt+x", "/false\n"), ("shift+ctrl+alt+q", "key-local\n")):
            output = subprocess.run(
                [str(script), "key", key], capture_output=True, text=True, timeout=5, check=True
            ).stdout
            self.assertTrue(output.endswith(answer), output)
        self.assert_ended(None, closed=True)

    def test_closing_the_window_ends_the_session_even_if_xfreerdp_does_not_end(self):
        self.start("silent,stubborn")
        self.wait_for_desktop()
        started = time.monotonic()
        subprocess.run(["wmctrl", "-c", "Büro"], env=self.environment, timeout=10, check=True)
        # The window is gone and a local window active at once; xfreerdp is killed after.
        _wait(lambda: self.active_window() == self.local_window, 3, "local window active again")
        self.assertLess(time.monotonic() - started, 3)
        self.assert_ended(None, closed=True)

    def test_a_sign_out_on_the_remote_computer_gives_the_local_window_the_focus(self):
        self.start("good_peer,logoff")
        _wait(lambda: self.state().speech, 10, "speech connected")
        self.assert_ended("logged_off", closed=False)

    def test_the_keyboard_works_after_a_session_when_only_a_panel_is_left(self):
        # No window can be activated then; the window manager's keys and the panel's
        # still have to work.
        self.leave_only("DOCK")
        self.start("good_peer,logoff")
        _wait(lambda: self.state().speech, 10, "speech connected")
        self.assert_ended("logged_off", closed=False, local=False)

    def test_the_desktop_gets_the_focus_when_no_other_window_is_open(self):
        desktop = self.leave_only("DESKTOP")
        self.start("good_peer,logoff")
        _wait(lambda: self.state().speech, 10, "speech connected")
        self.assert_ended("logged_off", closed=False, local=False)
        _wait(lambda: self.active_window() == desktop, 3, "the desktop is active")

    def test_a_window_is_never_activated_without_a_time(self):
        # The window manager judges such a request by its time; without one it has to
        # guess, and warns about a faulty program.
        listener = subprocess.Popen(
            [sys.executable, "-c", ACTIVATION_LISTENER],
            env=self.environment, stdout=subprocess.PIPE, text=True,
        )  # fmt: skip
        self.addCleanup(self.end, listener)
        assert listener.stdout is not None
        self.addCleanup(listener.stdout.close)
        self.assertEqual("listening\n", listener.stdout.readline())
        for mode in ("good_peer,logoff", "silent"):
            with self.subTest(mode=mode):
                self.fake_pid.unlink(missing_ok=True)
                self.start(mode)
                self.wait_for_desktop()
                if mode == "silent":
                    assert self.host is not None
                    self.host.send_signal(signal.SIGTERM)
                self.assert_ended(None if mode == "silent" else "logged_off", mode == "silent")
        listener.terminate()
        times = listener.stdout.read().split()
        self.assertNotIn("0", times)

    def test_a_session_that_cannot_start_leaves_its_reason_and_nothing_else(self):
        self.start("good_peer", TEST_NO_SPEECH_SERVICE="1")
        self.assert_ended("start_failed", closed=False)
        self.assertFalse(self.fake_pid.exists(), "xfreerdp was started")

    def test_the_log_of_sessions_tells_how_a_session_went_and_names_no_connection(self):
        self.start("good_peer,logoff")
        _wait(lambda: self.state().speech, 10, "speech connected")
        self.assert_ended("logged_off", closed=False)
        log = self.log()
        assert self.host is not None
        for expected in (
            f"[{self.host.pid}] start ",
            "peer software=RD_Access_Orca_Mod_2.0.5-orca.29",
            "end reason=logged_off closed=no xfreerdp=12",
            "teardown step=window result=done",
            "teardown step=focus result=",
            "teardown step=xfreerdp result=done",
        ):
            self.assertIn(expected, log)
        for secret in ("Büro", "/v:", "test"):
            self.assertNotIn(secret, log)

    def test_a_signal_ends_the_session(self):
        self.start("silent")
        self.wait_for_desktop()
        assert self.host is not None
        self.host.send_signal(signal.SIGTERM)
        self.assert_ended(None, closed=True)


if __name__ == "__main__":
    unittest.main()
