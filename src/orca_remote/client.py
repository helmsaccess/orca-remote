"""Client-role process: accepts the FreeRDP add-in's channel sockets.

The add-in ``liborca-remote-client.so`` (``xfreerdp /dvc:orca-remote``)
connects to ``$XDG_RUNTIME_DIR/orca-remote/client-speech.sock`` and
``client-braille.sock`` when the remote rdAccess opens NVDA-SPEECH or
NVDA-BRAILLE.  One connection per channel is served at a time.

Remote speech uses the speech settings the local screen reader publishes
(``speech_settings``); explicit options replace single values of them.
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import signal
import socket
import stat
import struct
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from .client_protocol import (
    BrailleClient,
    Display,
    Log,
    OutputUnavailable,
    Speaker,
    SpeechClient,
    _Role,
)
from .session_log import state_dir
from .speech_rules import locale_language, percent
from .speech_settings import SPEECH_FILE, SettingsFile, SpeechOptions, SpeechSettings
from .wire import ProtocolError, VersionMismatch

SOCKETS = {"speech": "client-speech.sock", "braille": "client-braille.sock"}
READ_SIZE = 65536
SPEECH_LOG_SWITCH = "ORCA_REMOTE_SPEECH_LOG"
SEND_TIMEOUT = 1.0
# The remote side asks for a channel again about twice a second.  A channel whose local
# output is missing is taken away for a growing time, so that those requests are refused
# at once instead of being accepted and closed each time.
UNAVAILABLE_SECONDS = (5.0, 10.0, 20.0, 40.0, 60.0)


def runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR", "")
    if not base.startswith("/"):
        raise RuntimeError("XDG_RUNTIME_DIR must be set to the session's runtime directory")
    path = Path(base) / "orca-remote"
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("orca-remote runtime directory must be private to this user")
    return path


def peer_uid(sock: socket.socket) -> int:
    _pid, uid, _gid = struct.unpack(
        "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    )
    return int(uid)


class Listener:
    """Serves one channel; a second simultaneous client is refused.

    While the factory reports its output as unavailable, the socket is removed
    for the next time of ``pauses`` and then offered again.
    """

    def __init__(
        self,
        path: Path,
        factory: Callable[[Callable[[bytes], None]], _Role],
        on_refused: Callable[[VersionMismatch], None] | None = None,
        pauses: tuple[float, ...] = UNAVAILABLE_SECONDS,
    ) -> None:
        self.path = path
        self.factory = factory
        self.on_refused = on_refused
        self.pauses = pauses
        self.active: socket.socket | None = None
        # Set once the remote side has opened this channel.
        self.opened = threading.Event()
        # Set once a remote side has completed the handshake of this channel.
        self.established = threading.Event()
        self.peer: str | None = None
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        # Position in pauses of the pause in effect or to come; None while not paused.
        self.pause: int | None = None
        self.failures = 0
        self.server = self._bind()

    def _bind(self) -> socket.socket:
        if self.path.is_socket() or self.path.exists():
            self.path.unlink()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            server.bind(str(self.path))
        finally:
            os.umask(old)
        server.listen(2)
        return server

    def _withdraw(self) -> None:
        """Ends accepting; a blocked accept returns with an error."""
        self.path.unlink(missing_ok=True)
        try:
            self.server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.server.close()

    def _resume(self) -> bool:
        """After the socket was withdrawn: offers it again after the pause; False when closed."""
        with self.lock:
            if self.pause is None:
                return False
            seconds = self.pauses[self.pause]
        if self.stopped.wait(seconds):
            return False
        with self.lock:
            if self.stopped.is_set():
                return False
            self.server = self._bind()
            self.pause = None
        return True

    def serve_forever(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                if self._resume():
                    continue
                return
            if peer_uid(conn) != os.getuid():
                conn.close()
                continue
            with self.lock:
                busy = self.active is not None
                if not busy:
                    self.active = conn
            if busy:
                conn.close()
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        # Receiving blocks without limit while the remote side is idle; only
        # sending is bounded, so a stalled FreeRDP cannot block speech callbacks.
        seconds = int(SEND_TIMEOUT)
        conn.setsockopt(
            socket.SOL_SOCKET,
            socket.SO_SNDTIMEO,
            struct.pack("ll", seconds, int((SEND_TIMEOUT - seconds) * 1e6)),
        )

        def send(data: bytes) -> None:
            conn.sendall(data)

        role: _Role | None = None
        self.opened.set()
        try:
            role = self.factory(send)
            with self.lock:
                self.failures = 0
            role.start()
            while True:
                data = conn.recv(READ_SIZE)
                if not data:
                    break
                role.feed(data)
                if role.peer is not None:
                    self.peer = role.peer
                    self.established.set()
        except ProtocolError as error:
            # Protocol errors never contain payloads; a VersionMismatch names both
            # protocol versions and the validated peer software.
            print(f"orca-remote-client: {self.path.name}: {error}", file=sys.stderr)
            if isinstance(error, VersionMismatch) and self.on_refused is not None:
                self.on_refused(error)
        except OutputUnavailable as error:
            with self.lock:
                if self.pause is None and self.pauses and not self.stopped.is_set():
                    self.pause = min(self.failures, len(self.pauses) - 1)
                    self.failures += 1
                    print(
                        f"orca-remote-client: {self.path.name}: {error}; "
                        f"offered again in {self.pauses[self.pause]:g} s",
                        file=sys.stderr,
                    )
                    self._withdraw()
        except (OSError, ValueError) as error:
            print(f"orca-remote-client: {self.path.name}: {type(error).__name__}", file=sys.stderr)
        finally:
            if role is not None:
                role.close()
            conn.close()
            with self.lock:
                self.active = None

    def close(self) -> None:
        with self.lock:
            self.stopped.set()
            self._withdraw()


def speech_log() -> Log | None:
    """Writes how each utterance was spoken, if ``ORCA_REMOTE_SPEECH_LOG`` is set; never text."""
    if not os.environ.get(SPEECH_LOG_SWITCH):
        return None
    logger = logging.getLogger("orca_remote.speech")
    if not logger.handlers:
        directory = state_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            directory / "speech.log", maxBytes=1024 * 1024, backupCount=1, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger.info


def start_listeners(
    language: str,
    options: SpeechOptions | None = None,
    *,
    follow_screen_reader: bool = True,
    braille: bool = True,
    braille_window: int | Callable[[], int | None] | None = None,
    on_refused: Callable[[VersionMismatch], None] | None = None,
) -> list[Listener]:
    """Binds the channel sockets and serves each in a daemon thread.

    Remote speech follows the settings the local screen reader publishes in the
    runtime directory; values set in ``options`` replace those.
    """

    from .client_output import BrlapiDisplay, SpeechdSpeaker

    directory = runtime_dir()
    replacing = options or SpeechOptions()
    published = SettingsFile(directory / SPEECH_FILE)

    def settings() -> SpeechSettings:
        own = published.current() if follow_screen_reader else None
        return replacing.over(own or SpeechSettings())

    speaker: Speaker = SpeechdSpeaker(settings, language)
    log = speech_log()
    listeners = [
        Listener(
            directory / SOCKETS["speech"],
            lambda send: SpeechClient(send, speaker, log),
            on_refused,
        )
    ]
    if braille:

        def braille_role(send: Callable[[bytes], None]) -> _Role:
            window = braille_window() if callable(braille_window) else braille_window
            display: Display = BrlapiDisplay(window)
            return BrailleClient(send, display)

        listeners.append(Listener(directory / SOCKETS["braille"], braille_role, on_refused))
    for listener in listeners:
        threading.Thread(target=listener.serve_forever, daemon=True).start()
    return listeners


def add_speech_options(parser: argparse.ArgumentParser) -> None:
    """Options that replace single speech settings of the local screen reader."""
    level = "-100 to 100"
    parser.add_argument("--module", help="Speech Dispatcher output module")
    parser.add_argument("--voice", help="Speech Dispatcher synthesis voice")
    parser.add_argument("--rate", type=_level, help=f"Speech Dispatcher rate, {level}")
    parser.add_argument("--pitch", type=_level, help=f"Speech Dispatcher pitch, {level}")
    parser.add_argument("--volume", type=_level, help=f"Speech Dispatcher volume, {level}")
    parser.add_argument(
        "--own-speech-settings",
        action="store_true",
        help="do not use the local screen reader's speech settings",
    )


def _level(value: str) -> int:
    level = int(value)
    if not -100 <= level <= 100:
        raise ValueError(value)
    return percent(level)


def speech_options(args: argparse.Namespace) -> SpeechOptions:
    return SpeechOptions(args.module, args.voice, args.rate, args.pitch, args.volume)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_speech_options(parser)
    parser.add_argument("--language", default=None, help="language of the voice")
    parser.add_argument("--no-braille", action="store_true", help="do not offer NVDA-BRAILLE")
    parser.add_argument(
        "--braille-window",
        type=lambda value: int(value, 0),
        help="X window of the RDP client; BRLTTY shows remote braille while it has focus",
    )
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        parser.error("run as the desktop user, never as root")

    listeners = start_listeners(
        args.language or locale_language(),
        speech_options(args),
        follow_screen_reader=not args.own_speech_settings,
        braille=not args.no_braille,
        braille_window=args.braille_window,
    )
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    print("orca-remote-client: ready", flush=True)
    stop.wait()
    for listener in listeners:
        listener.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
