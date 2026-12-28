#!/usr/bin/env python3
"""Exercise the built extension in a real, isolated Orca against a synthetic NVDA peer.

Runs Orca, Speech Dispatcher, dconf, Xvfb and AT-SPI on a private session bus
with a temporary home. Intended for a disposable container or test account with
the Orca version under test installed. Braille needs BRLTTY and is not covered.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

PACKAGE = "orca_remote_control"
KEYSYM_INSERT, KEYSYM_SHIFT_L, KEYSYM_F12 = 0xFF63, 0xFFE1, 0xFFC9
# The real module on a second synthetic peer stands in for a local synthesizer.
LOCAL = "local-test"


class Peer:
    """Synthetic speech peer: accepts module connections and completes speech."""

    def __init__(self, path: Path) -> None:
        self.texts: list[str] = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(path))
        self.server.listen(4)
        self.server.settimeout(0.2)
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        while not self.stopped.is_set():
            try:
                conn, _ = self.server.accept()
            except TimeoutError:
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        conn.sendall(
            b"\x11"
            + b'{"type":"protocol_version","version":4,"channel":"NVDA-SPEECH","software":"test peer"}\n'
            + b'{"type":"output","languages":["de","en"],"voices":[],"features":["punctuation"]}\n'
        )
        data = bytearray()
        conn.settimeout(0.2)
        with conn:
            while not self.stopped.is_set():
                try:
                    chunk = conn.recv(65536)
                except TimeoutError:
                    continue
                if not chunk:
                    return
                data.extend(chunk)
                while b"\n" in data:
                    line, _, rest = data.partition(b"\n")
                    data[:] = rest
                    message = json.loads(line)
                    if message.get("type") != "speak":
                        continue
                    parts = message["parts"]
                    self.texts.append("".join(part.get("text", "") for part in parts))
                    replies: list[dict[str, object]] = [
                        {"type": "progress", "mark": part["mark"]} for part in parts if "mark" in part
                    ]
                    for reply in (*replies, {"type": "done", "reason": "end"}):
                        reply["utterance"] = message["utterance"]
                        conn.sendall(json.dumps(reply).encode() + b"\n")

    def close(self) -> None:
        self.stopped.set()
        self.thread.join(2)
        self.server.close()


def wait_for(description: str, condition: Callable[[], bool], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.2)
    raise AssertionError(f"Timed out after {timeout:.0f} s: {description}")


def read_line(stream_fd: int, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    with os.fdopen(stream_fd, "r") as stream:
        os.set_blocking(stream.fileno(), False)
        buffered = ""
        while time.monotonic() < deadline:
            buffered += stream.readline()
            if buffered.endswith("\n"):
                return buffered.strip()
            time.sleep(0.05)
    raise RuntimeError("Helper did not report its address in time")


class Session:
    def __init__(self, root: Path, package: Path, program: str) -> None:
        # The built package carries the installer, which knows how to ask an
        # Orca build for its user directory and settings.
        sys.path.insert(0, str(package / "_backend"))
        from orca_remote.profile_restore import settings_root
        from orca_remote.user_install import identify

        orca = identify(program)
        self.program = program
        self.service = f"{orca.application_id}1.Service"
        self.settings = settings_root(orca.application_id)
        self.root = root
        self.children: list[subprocess.Popen[bytes]] = []
        home = root / "home"
        runtime = root / "runtime"
        for path in (home, runtime):
            path.mkdir(mode=0o700)
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "XDG_DATA_HOME": str(home / ".local/share"),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_STATE_HOME": str(home / ".local/state"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_RUNTIME_DIR": str(runtime),
            "LANG": "C.UTF-8",
            "GSETTINGS_BACKEND": "dconf",
            "GDK_BACKEND": "x11",
        }
        self.extension = Path(self.env["XDG_DATA_HOME"]) / orca.directory / "extensions" / PACKAGE
        shutil.copytree(package, self.extension)
        self.backend = self.extension / "_backend"

    def spawn(self, argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(argv, env=self.env, **kwargs)  # type: ignore[call-overload]
        self.children.append(process)
        return process

    def start_desktop(self) -> None:
        # As in Orca's own test wrapper, host desktop services stay off the private
        # bus. Only dconf is activatable, so settings persist across Orca processes.
        services = self.root / "services"
        services.mkdir()
        (services / "ca.desrt.dconf.service").write_text(
            "[D-BUS Service]\nName=ca.desrt.dconf\nExec=/usr/libexec/dconf-service\n"
        )
        config = self.root / "session.conf"
        config.write_text(
            '<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"'
            ' "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">\n'
            "<busconfig><type>session</type><keep_umask/>"
            f"<listen>unix:dir={self.env['XDG_RUNTIME_DIR']}</listen><auth>EXTERNAL</auth>"
            f"<servicedir>{services}</servicedir>"
            '<policy context="default"><allow send_destination="*" eavesdrop="true"/>'
            '<allow eavesdrop="true"/><allow own="*"/></policy></busconfig>\n'
        )
        read_fd, write_fd = os.pipe()
        self.spawn(
            ["dbus-daemon", f"--config-file={config}", "--nofork", f"--print-address={write_fd}"],
            pass_fds=(write_fd,),
        )
        os.close(write_fd)
        self.env["DBUS_SESSION_BUS_ADDRESS"] = read_line(read_fd, 10)
        read_fd, write_fd = os.pipe()
        self.spawn(
            [
                "Xvfb",
                "-displayfd",
                str(write_fd),
                "-screen",
                "0",
                "1024x768x24",
                "-nolisten",
                "tcp",
            ],
            pass_fds=(write_fd,),
        )
        os.close(write_fd)
        self.env["DISPLAY"] = ":" + read_line(read_fd, 10)
        directory = next(
            path
            for path in ("/usr/libexec", "/usr/libexec/at-spi2", "/usr/lib/at-spi2-core")
            if Path(path, "at-spi-bus-launcher").exists()
        )
        self.spawn([f"{directory}/at-spi-bus-launcher", "--launch-immediately"])
        wait_for("AT-SPI bus", lambda: self.bus_has_owner("org.a11y.Bus"), 10)
        address = self.run(
            [
                "gdbus",
                "call",
                "--session",
                "--dest",
                "org.a11y.Bus",
                "--object-path",
                "/org/a11y/bus",
                "--method",
                "org.a11y.Bus.GetAddress",
            ]
        )
        self.env["AT_SPI_BUS_ADDRESS"] = address.removeprefix("('").removesuffix("',)")
        self.spawn([f"{directory}/at-spi2-registryd"])
        wait_for(
            "AT-SPI registry",
            lambda: self.bus_has_owner(
                "org.a11y.atspi.Registry", address=self.env["AT_SPI_BUS_ADDRESS"]
            ),
            10,
        )

    def bus_has_owner(self, name: str, address: str | None = None) -> bool:
        result = subprocess.run(
            [
                "gdbus",
                "call",
                *(["--address", address] if address else ["--session"]),
                "--dest",
                "org.freedesktop.DBus",
                "--object-path",
                "/org/freedesktop/DBus",
                "--method",
                "org.freedesktop.DBus.NameHasOwner",
                name,
            ],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return result.stdout.strip() == "(true,)"

    def speech_config(self, remote: Path, local: Path) -> None:
        """Run the real module twice: as orca-remote and as a stand-in local synthesizer."""
        lines = []
        for name, peer in (("orca-remote", remote), (LOCAL, local)):
            launcher = self.root / f"sd_{name}"
            command = [sys.executable, __file__, "--speech-module", str(self.backend), str(peer)]
            launcher.write_text("#!/bin/sh\nexec " + shlex.join(command) + "\n")
            launcher.chmod(0o700)
            lines.append(f'AddModule "{name}" "{launcher}"\n')
        config = Path(self.env["XDG_CONFIG_HOME"]) / "speech-dispatcher/speechd.conf"
        config.parent.mkdir(parents=True)
        config.write_text("".join(lines) + f'DefaultModule "{LOCAL}"\n')

    def run(self, argv: list[str]) -> str:
        result = subprocess.run(
            argv, env=self.env, capture_output=True, text=True, timeout=60, check=True
        )
        return result.stdout.strip()

    def dconf(self, key: str) -> str:
        return self.run(["dconf", "read", self.settings + "default/" + key])

    def orca_property(self, module: str, name: str) -> str:
        return self.run(
            [
                "gdbus",
                "call",
                "--session",
                "--dest",
                self.service,
                "--object-path",
                f"/org/gnome/Orca1/Service/{module}",
                "--method",
                "org.freedesktop.DBus.Properties.Get",
                f"org.gnome.Orca1.{module}",
                name,
            ]
        )

    def synthesizer(self) -> str:
        try:
            return self.orca_property("SpeechManager", "CurrentSynthesizer")
        except subprocess.SubprocessError:
            return ""

    def focused_window(self) -> None:
        """AT-SPI grabs Orca's keys on the focused X11 window; there is no window manager."""
        self.spawn([sys.executable, __file__, "--window"])

    def publisher(self) -> subprocess.Popen[bytes]:
        """Publish the readiness the real module reports for an XRDP connection."""
        return self.spawn([sys.executable, __file__, "--publish-ready", str(self.backend)])

    def press_local_speech(self) -> None:
        os.environ.update(
            {
                key: self.env[key]
                for key in (
                    "DISPLAY",
                    "DBUS_SESSION_BUS_ADDRESS",
                    "AT_SPI_BUS_ADDRESS",
                    "GDK_BACKEND",
                )
            }
        )
        import gi

        gi.require_version("Atspi", "2.0")
        gi.require_version("Gdk", "3.0")
        from gi.repository import Atspi, Gdk

        def code(keysym: int) -> int:
            found, keys = Gdk.Keymap.get_default().get_entries_for_keyval(keysym)
            if not found or not keys:
                raise RuntimeError(f"No keycode for keysym {keysym:#x}")
            return int(keys[0].keycode)

        chord = [KEYSYM_INSERT, KEYSYM_SHIFT_L, KEYSYM_F12]
        for keysym in chord:
            Atspi.generate_keyboard_event(code(keysym), None, Atspi.KeySynthType.PRESS)
            time.sleep(0.15)
        for keysym in reversed(chord):
            Atspi.generate_keyboard_event(code(keysym), None, Atspi.KeySynthType.RELEASE)
            time.sleep(0.05)

    def close(self) -> None:
        for process in reversed(self.children):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(5)


def check(session: Session, remote: Peer, local: Peer, log: Path) -> None:
    print("approve:", session.run([session.program, "--approve-extension", PACKAGE]))
    session.focused_window()
    publisher = session.publisher()
    orca = session.spawn([session.program, f"--debug-file={log}"])
    wait_for("Orca D-Bus service", lambda: session.bus_has_owner(session.service), 60)

    wait_for("NVDA speech selected", lambda: "'orca-remote'" in session.synthesizer(), 30)
    wait_for(
        "connection announced through NVDA",
        lambda: any(
            "Speech of the connected computer is in use" in text for text in remote.texts
        ),
        15,
    )
    assert session.dconf("speech/synthesizer") == "'orca-remote'"
    settings = session.dconf("extensions/orca-remote-control/settings")
    assert f"'fallback': <'{LOCAL}'>" in settings, settings
    print("ready: runtime and profile use orca-remote, announcement reached the NVDA peer")

    publisher.terminate()
    publisher.wait(5)
    wait_for("local speech restored", lambda: f"'{LOCAL}'" in session.synthesizer(), 15)
    assert session.dconf("speech/synthesizer") == f"'{LOCAL}'"
    wait_for(
        "loss announced locally",
        lambda: any("Using local speech" in text for text in local.texts),
        15,
    )
    print("lost: runtime and profile restored to the local synthesizer, announced locally")

    session.publisher()
    wait_for("NVDA speech selected again", lambda: "'orca-remote'" in session.synthesizer(), 15)
    session.press_local_speech()
    wait_for("local speech command", lambda: f"'{LOCAL}'" in session.synthesizer(), 10)
    wait_for(
        "automatic speech disabled",
        lambda: "'automatic': <false>" in session.dconf("extensions/orca-remote-control/settings"),
        5,
    )
    time.sleep(3)
    assert f"'{LOCAL}'" in session.synthesizer(), "automatic switching ignored the user command"
    print("command: Orca+Shift+F12 kept local speech while NVDA stayed ready")

    orca.send_signal(signal.SIGTERM)
    orca.wait(20)
    text = log.read_text(errors="replace")
    for expected in (
        "EXTENSION: OrcaRemoteControl 4 command(s) registered.",
        "EXTENSION LOADER: Calling OrcaRemoteControl. on_ready ()",
        "EXTENSION LOADER: Shutting down user extension OrcaRemoteControl",
    ):
        assert expected in text, f"missing in Orca debug log: {expected}"
    for unexpected in (
        "Failed to load",
        "Failed to instantiate",
        "Shutdown hook timed out",
        "ORCA REMOTE: Connection update failed",
    ):
        assert unexpected not in text, f"found in Orca debug log: {unexpected}"
    print("log: loaded with 4 commands, on_ready and on_shutdown without extension errors")


def show_window() -> None:
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk

    window = Gtk.Window(title="Orca Remote test")
    window.add(Gtk.Entry())
    window.connect(
        "map-event", lambda *_: GLib.timeout_add(200, lambda: window.get_window().focus(0))
    )
    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    Gtk.main()


def speech_module(backend: Path, peer: Path) -> None:
    sys.path.insert(0, str(backend))
    from orca_remote.module import main as module_main

    sys.argv = [sys.argv[0], "--test-socket", str(peer)]
    module_main()


def publish_ready(backend: Path) -> None:
    sys.path.insert(0, str(backend))
    from orca_remote.runtime import RuntimeStatus

    status = RuntimeStatus()
    while True:
        status.publish(True)
        time.sleep(0.5)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, help="Built orca_remote_control")
    parser.add_argument("--keep", type=Path, help="Copy the Orca debug log here")
    parser.add_argument(
        "--orca", default="orca", metavar="PROGRAM", help="Orca program under test (default: orca)"
    )
    helpers = parser.add_mutually_exclusive_group()
    helpers.add_argument("--window", action="store_true", help=argparse.SUPPRESS)
    helpers.add_argument("--publish-ready", type=Path, help=argparse.SUPPRESS)
    helpers.add_argument("--speech-module", type=Path, nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.window:
        show_window()
        return
    if args.publish_ready:
        publish_ready(args.publish_ready)
        return
    if args.speech_module:
        speech_module(*args.speech_module)
        return
    if args.package is None:
        parser.error("--package is required")
    print(
        subprocess.run(
            [args.orca, "--version"], capture_output=True, text=True, timeout=30, check=True
        ).stdout.strip()
    )
    with tempfile.TemporaryDirectory(prefix="orca-remote-extension-") as name:
        root = Path(name)
        session = Session(root, args.package.resolve(), args.orca)
        remote, local = Peer(root / "remote"), Peer(root / "local")
        log = root / "orca-debug.log"
        try:
            session.start_desktop()
            session.speech_config(root / "remote", root / "local")
            check(session, remote, local, log)
        finally:
            session.close()
            remote.close()
            local.close()
            if args.keep and log.exists():
                shutil.copyfile(log, args.keep)
    print("PASS")


if __name__ == "__main__":
    main()
