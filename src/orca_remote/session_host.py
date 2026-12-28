"""Session host: one remote session in a window that Orca can identify.

xfreerdp draws into a GTK window of this process (``/parent-window``), so the
accessibility tree has an application (``orca-remote-session``) and a frame
named after the connection.  The window is full screen and undecorated by
default.  The Orca extension registers the application for Orca's sleep mode,
so Orca stays out of the way while the session has the focus; its session
commands stay available in sleep mode and reach this process through the
control socket.  This process also serves the channel sockets for remote
speech and braille.

xfreerdp's action script (see ``session_keys``) keeps the keys of those
commands from the remote side.  Without the script, the way out is xfreerdp's
own: press and release the right Ctrl key to release the keyboard grab, then
switch windows or close the session window with the window manager.

A session ends when xfreerdp ends, when the user ends it (the end command of
the Orca extension, the end key seen by the action script, closing the window,
a signal), or when this process ends it because the remote side gives no
speech (see ``session_guard``).  Every end goes the same way, also that of a
session which could not be set up: the window closes, the keyboard focus goes
back to the desktop, xfreerdp is ended, and the end record names the reason for
the Orca extension, which announces it.  ``session_log`` keeps a short record
of each session and of these steps.

Usage: orca-remote-session [options] -- XFREERDP-CONNECTION-ARGUMENTS
The password, if xfreerdp asks for one (``/from-stdin``), is read from this
process's standard input and passed on unchanged.
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path

from . import __version__, session_errors, session_guard, session_keys, session_log, session_state
from .client import (
    Listener,
    add_speech_options,
    runtime_dir,
    speech_options,
    start_listeners,
)
from .speech_rules import locale_language
from .wire import VersionMismatch

APP_ID = "orca-remote-session"
SCRIPT_CHECK_SECONDS = 20
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
CHILD_END_SECONDS = 5.0
FORBIDDEN_ARGUMENTS = frozenset(
    (
        "/parent-window",
        "/action-script",
        "/f",
        "/size",
        "/dynamic-resolution",
        "+dynamic-resolution",
    )
)
def parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    if "--" not in argv:
        raise SystemExit("usage: orca-remote-session [options] -- XFREERDP-ARGUMENTS")
    split = argv.index("--")
    parser = argparse.ArgumentParser(prog="orca-remote-session", description=__doc__)
    parser.add_argument("--title", required=True, help="window title naming the connection")
    parser.add_argument("--windowed", action="store_true", help="start in a window")
    parser.add_argument("--no-braille", action="store_true")
    parser.add_argument("--language")
    add_speech_options(parser)
    parser.add_argument("--xfreerdp", default="xfreerdp")
    args = parser.parse_args(argv[:split])
    connection = argv[split + 1 :]
    for argument in connection:
        name = argument.split(":", 1)[0].lower()
        if name in FORBIDDEN_ARGUMENTS or "/" + name.lstrip("+-/") in FORBIDDEN_ARGUMENTS:
            parser.error(f"{argument.split(':', 1)[0]} is set by the session host")
    return args, connection


class ControlSocket:
    """Datagrams from the Orca extension: one command name each."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.unlink(missing_ok=True)
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        old = os.umask(0o177)
        try:
            self.socket.bind(str(path))
        finally:
            os.umask(old)
        self.socket.setblocking(False)

    def receive(self) -> list[str]:
        commands: list[str] = []
        while True:
            try:
                data = self.socket.recv(64)
            except BlockingIOError:
                return commands
            command = data.decode("ascii", "replace").strip()
            if command in session_keys.COMMANDS:
                commands.append(command)

    def close(self) -> None:
        self.socket.close()
        self.path.unlink(missing_ok=True)


def send_command(command: str) -> bool:
    """Sends a command to a running session host; False if there is none."""

    if command not in session_keys.COMMANDS:
        raise ValueError(command)
    path = runtime_dir() / session_keys.CONTROL_SOCKET
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
        try:
            sender.sendto(command.encode("ascii"), str(path))
        except OSError:
            return False
    return True


def refuse(info_path: Path, title: str, key: str) -> int:
    """Leaves the reason for the Orca extension, which announces it, and gives up."""
    print(f"orca-remote-session: {key}", file=sys.stderr)
    state = session_state.SessionState(title=title, pid=os.getpid())
    session_state.write(info_path, state.end(key, closed=False))
    return 1


def signal_source() -> Callable[..., int]:
    """GLib's function that adds a Unix signal as a source of the main loop."""
    import gi  # type: ignore[import-untyped]

    add: Callable[..., int]
    try:
        gi.require_version("GLibUnix", "2.0")
        from gi.repository import GLibUnix

        add = GLibUnix.signal_add
    except (ValueError, ImportError, AttributeError):
        # GLib before its Unix functions moved to a namespace of their own, or
        # with a namespace that does not have this function yet.
        from gi.repository import GLib  # type: ignore[import-untyped]

        add = GLib.unix_signal_add
    return add


def stop_on_signals(add: Callable[..., int], stop: Callable[[], object]) -> None:
    """Has the main loop call ``stop`` for a signal that asks this process to end.

    ``add`` is the function of ``signal_source``.  Without this the default action
    ends the process at once and xfreerdp, with the open connection, stays behind.
    """

    def stopped() -> bool:
        stop()
        return False

    for number in STOP_SIGNALS:
        add(0, number, stopped)


def with_parent_death_signal(command: list[str]) -> list[str]:
    """The command started so that it gets SIGTERM when this process is gone.

    A session host that is killed cannot end xfreerdp, which would keep the
    connection and its keyboard grab without a window.  ``setpriv`` of
    util-linux sets the kernel's parent death signal and then runs the command
    in the same process; without it the command runs unchanged.
    """
    setpriv = shutil.which("setpriv")
    if setpriv is None:
        return command
    return [setpriv, "--pdeathsig", "TERM", "--", *command]


def end_child(proc: subprocess.Popen[str], seconds: float = CHILD_END_SECONDS) -> None:
    """Ends xfreerdp: asks it to, and kills it if it has not ended in time."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def run(argv: list[str]) -> int:
    args, connection = parse_args(argv)
    directory = runtime_dir()
    control_path = directory / session_keys.CONTROL_SOCKET
    info_path = directory / session_keys.SESSION_INFO
    problem = session_errors.missing_requirement(args.xfreerdp, control_path)
    if problem is not None:
        if problem == "already_running":
            # The running session owns the info file.
            print(f"orca-remote-session: {problem}", file=sys.stderr)
            return 1
        return refuse(info_path, args.title, problem)
    false_path = shutil.which("false")
    if false_path is None:
        raise SystemExit("false not found")

    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkX11", "3.0")
    from gi.repository import Gdk, GdkX11, GLib, Gtk

    from .x11 import Display

    GLib.set_prgname(APP_ID)
    GLib.set_application_name(args.title)
    pid = os.getpid()
    bindings_file = directory / session_keys.BINDINGS_FILE
    status_file = directory / f"session-{pid}.status"
    end_request = directory / f"session-{pid}.end"
    script_path = directory / f"session-{pid}.action"
    log_path = directory / f"session-{pid}.log"
    status_file.unlink(missing_ok=True)
    end_request.unlink(missing_ok=True)
    listed = session_keys.listing(session_keys.read_bindings(str(bindings_file)))
    fd = os.open(script_path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o700)
    with os.fdopen(fd, "w") as handle:
        handle.write(
            session_keys.script(
                listed,
                str(bindings_file),
                str(status_file),
                false_path,
                str(directory / session_keys.END_KEYS_FILE),
                str(end_request),
            )
        )
    control = ControlSocket(control_path)
    log = session_log.SessionLog()
    log.event("start", version=__version__, windowed=args.windowed, braille=not args.no_braille)
    # What the session has acquired so far; the teardown releases what is there.
    displays: list[Display] = []
    listeners: list[Listener] = []
    windows: list[tuple[Gtk.Window, int]] = []
    processes: list[subprocess.Popen[str]] = []
    pumps: list[threading.Thread] = []
    saved_caps: list[bool] = []
    child: list[int] = []
    running: list[bool] = []
    last_info: list[session_state.SessionState] = []
    logged: set[tuple[object, ...]] = set()
    closed_by_user = threading.Event()
    error = session_errors.ErrorRecord()
    guard = session_guard.SpeechGuard(time.monotonic())

    def log_once(event: str, /, **values: object) -> None:
        entry = (event, *values.items())
        if entry not in logged:
            logged.add(entry)
            log.event(event, **values)

    def restore_caps_lock() -> None:
        if saved_caps and displays[0].caps_lock() != saved_caps[0]:
            displays[0].set_caps_lock(saved_caps[0])
        saved_caps.clear()

    def current_info() -> session_state.SessionState:
        return session_state.SessionState(
            title=args.title,
            pid=pid,
            speech=bool(listeners) and listeners[0].active is not None,
            braille=len(listeners) > 1 and listeners[1].active is not None,
            notices=tuple(error.notices),
            peer=error.peer,
        )

    def session() -> None:
        """Sets the session up and runs it until it is over."""
        x = Display()
        displays.append(x)

        def refused(mismatch: VersionMismatch) -> None:
            guard.refused(mismatch.peer_is_newer, mismatch.peer, time.monotonic())

        listeners.extend(
            start_listeners(
                args.language or locale_language(),
                speech_options(args),
                follow_screen_reader=not args.own_speech_settings,
                braille=not args.no_braille,
                braille_window=lambda: child[0] if child else None,
                on_refused=refused,
            )
        )

        window = Gtk.Window(title=args.title)
        window.set_default_size(1024, 768)
        area = Gtk.DrawingArea()
        area.set_can_focus(True)
        window.add(area)
        gdk_display = Gdk.Display.get_default()
        monitor = gdk_display.get_primary_monitor() or gdk_display.get_monitor(0)
        geometry = monitor.get_geometry()
        scale = monitor.get_scale_factor()
        if not args.windowed:
            window.fullscreen()
        window.show_all()
        gdk_window = area.get_window()
        assert isinstance(gdk_window, GdkX11.X11Window)
        gdk_window.ensure_native()
        parent = gdk_window.get_xid()
        windows.append((window, gdk_window.get_toplevel().get_xid()))

        command = [
            args.xfreerdp,
            f"/parent-window:{parent}",
            f"/size:{geometry.width * scale}x{geometry.height * scale}",
            "/dynamic-resolution",
            f"/action-script:{script_path}",
            "/dvc:orca-remote",
            *connection,
        ]

        def close_session(*_args: object) -> bool:
            """The user ends the session; nothing here waits for xfreerdp or the remote side."""
            closed_by_user.set()
            if Gtk.main_level():
                Gtk.main_quit()
            return True

        # Before xfreerdp starts, so that no signal can end this process without it.
        stop_on_signals(signal_source(), close_session)
        proc = subprocess.Popen(
            with_parent_death_signal(command), stdin=sys.stdin, stderr=subprocess.PIPE, text=True
        )
        processes.append(proc)
        log.event("xfreerdp-started")

        def warn_script(reason: str) -> None:
            if "keys_not_kept" not in error.notices:
                print(f"orca-remote-session: action script unavailable: {reason}", file=sys.stderr)
                error.notice("keys_not_kept")

        def pump_log() -> None:
            assert proc.stderr is not None
            fd = os.open(log_path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as xfreerdp_log:
                for line in proc.stderr:
                    xfreerdp_log.write(line)
                    xfreerdp_log.flush()
                    error.note(line)
                    if session_keys.SCRIPT_FAILURE.search(line):
                        warn_script(line.strip()[-160:])

        pump = threading.Thread(target=pump_log, daemon=True)
        pump.start()
        pumps.append(pump)

        def focus_child() -> bool:
            if child and window.is_active():
                x.focus(child[0])
            return False

        def fit_child(*_args: object) -> None:
            if child:
                allocation = area.get_allocation()
                x.resize(child[0], allocation.width * scale, allocation.height * scale)

        def on_active(*_args: object) -> None:
            if window.is_active():
                # Caps Lock presses in the session also toggle the local lock state;
                # the state from before entering comes back on leaving.
                saved_caps[:] = [x.caps_lock()]
                GLib.timeout_add(50, focus_child)
            else:
                restore_caps_lock()

        def toggle_fullscreen() -> None:
            toplevel = gdk_window.get_toplevel()
            if toplevel.get_state() & Gdk.WindowState.FULLSCREEN:
                window.unfullscreen()
            else:
                window.fullscreen()

        actions = {"leave": window.iconify, "fullscreen": toggle_fullscreen, "end": close_session}

        def update_info() -> None:
            info = current_info()
            if last_info != [info]:
                session_state.write(info_path, info)
                last_info[:] = [info]

        def poll() -> bool:
            try:
                return check()
            except Exception as problem:  # noqa: BLE001 - a session nothing watches cannot end
                traceback.print_exc()
                log.event("failed", error=type(problem).__name__, running=True)
                Gtk.main_quit()
                return False

        def check() -> bool:
            if not child:
                children = x.children(parent)
                if children:
                    child.append(children[0])
                    guard.desktop_appeared(time.monotonic())
                    log_once("desktop")
                    fit_child()
                    focus_child()
            for name in control.receive():
                log_once("command", name=name)
                actions[name]()
            if end_request.exists():
                # The end key, seen by the action script.
                log_once("end-key")
                close_session()
            established = listeners[0].established.is_set()
            if established:
                log_once("peer", software=listeners[0].peer)
            decision = guard.check(time.monotonic(), established)
            if decision is not None and decision.notice is not None:
                error.notice(decision.notice)
            for notice in error.notices:
                log_once("notice", key=notice)
            update_info()
            if proc.poll() is not None or closed_by_user.is_set():
                if Gtk.main_level():
                    Gtk.main_quit()
                return False
            if decision is not None and decision.end is not None:
                print(f"orca-remote-session: ending the session: {decision.end}", file=sys.stderr)
                error.decide(decision.end, decision.peer)
                Gtk.main_quit()
                return False
            return True

        def check_script() -> bool:
            if proc.poll() is None and not status_file.exists():
                warn_script("xfreerdp never asked the action script for its keys")
            return False

        window.connect("notify::is-active", on_active)
        area.connect("size-allocate", fit_child)

        def on_destroy(*_args: object) -> None:
            # Not expected while the session runs; without its window the session is over.
            if Gtk.main_level():
                close_session()

        # Closing the window ends the session at once, whatever xfreerdp does.
        window.connect("delete-event", close_session)
        window.connect("destroy", on_destroy)
        GLib.timeout_add(100, poll)
        GLib.timeout_add_seconds(SCRIPT_CHECK_SECONDS, check_script)
        running.append(True)
        Gtk.main()

    def step(name: str, action: Callable[[], object]) -> None:
        """One step of the teardown; a step that fails does not keep the others from running."""
        try:
            result = action()
        except Exception as problem:  # noqa: BLE001 - whatever fails, the next steps release the rest
            print(f"orca-remote-session: teardown, {name}: {problem!r}", file=sys.stderr)
            log.event("teardown", step=name, failed=type(problem).__name__)
        else:
            log.event("teardown", step=name, result=result if isinstance(result, str) else "done")

    def close_window() -> None:
        windows[0][0].destroy()
        while Gtk.events_pending():
            Gtk.main_iteration()
        Gdk.Display.get_default().sync()

    def close_channels() -> None:
        for listener in listeners:
            listener.close()

    def remove_files() -> None:
        for path in (script_path, status_file, end_request, log_path):
            path.unlink(missing_ok=True)

    def teardown() -> None:
        """Releases what the session acquired; every way a session ends comes through here.

        The window goes first and nothing waits while it exists: Orca asks this
        process about its window, and stays blocked while the main loop does not
        run.  Without the window the application leaves the desktop at once, and
        Orca stops treating it as the active application.  The keyboard focus
        goes back to the desktop right after, before xfreerdp is waited for, and
        is looked at once more when xfreerdp, which held the keyboard, is gone.
        """
        if displays:
            step("caps-lock", restore_caps_lock)
        if windows:
            step("window", close_window)
            step("focus", lambda: displays[0].hand_over_focus(windows[0][1]))
        if processes:
            step("xfreerdp", lambda: end_child(processes[0]))
            step("focus-after-xfreerdp", lambda: displays[0].hand_over_focus(windows[0][1]))
        # The log thread may still hold the last lines, which carry the reason.
        for pump in pumps:
            pump.join(1)
        code = processes[0].returncode if processes else None
        if processes and not closed_by_user.is_set():
            error.finish(connected=bool(child), failed=code != 0)
        log.event("end", reason=error.key, closed=closed_by_user.is_set(), xfreerdp=code)
        step("channels", close_channels)
        step("control-socket", control.close)
        step("files", remove_files)
        if displays:
            step("display", displays[0].close)
        # The end record stays for the Orca extension, which announces the end.
        step(
            "end-record",
            lambda: session_state.write(
                info_path, current_info().end(error.key, closed=closed_by_user.is_set())
            ),
        )

    try:
        session()
    except Exception as problem:  # noqa: BLE001 - whatever fails, the teardown has to run and name it
        traceback.print_exc()
        log.event("failed", error=type(problem).__name__, running=bool(running))
        if not running:
            error.set("start_failed")
    finally:
        teardown()
    if error.key == "start_failed":
        return 1
    return (processes[0].returncode or 0) if processes else 1


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
