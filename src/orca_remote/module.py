"""Speech Dispatcher 0.12 output-module protocol, not SSIP's client protocol."""

from __future__ import annotations

import argparse
import os
import sys
import threading
from collections.abc import Callable
from typing import TextIO

from .engine import Engine
from .host_speech import request
from .runtime import GlobalValues, GlobalVoiceFile, RuntimeStatus
from .transport import UnixTestChannel, XrdpChannel
from .utterance import Part, parse
from .voices import list_response
from .wire import ProtocolError

# Speech Dispatcher's LogLevel from which each utterance gets a line, without its text.
UTTERANCE_LOG_LEVEL = 4


class Module:
    def __init__(
        self,
        source: TextIO,
        target: TextIO,
        factory: Callable[[Callable[[str], None]], Engine],
        reference: Callable[[], GlobalValues | None] = lambda: None,
    ) -> None:
        self.source = source
        self.target = target
        self.output_lock = threading.RLock()
        self.engine = factory(self.emit)
        self.reference = reference
        self.settings: dict[str, str] = {}
        self.log_level = 0

    def emit(self, text: str) -> None:
        with self.output_lock:
            self.target.write(text + "\n")
            self.target.flush()

    def block(self) -> str:
        lines: list[str] = []
        while True:
            line = self.source.readline()
            if not line:
                raise EOFError
            if line == ".\n":
                return "\n".join(lines)
            if line.startswith(".."):
                line = line[1:]
            lines.append(line.rstrip("\n"))

    def speak(self, command: str, parts: list[Part]) -> str:
        """The reply to Speech Dispatcher."""
        output = self.engine.output
        if output is None:
            return "301 REMOTE UNAVAILABLE"
        reference = self.reference() or GlobalValues()
        wanted = request(command, parts, self.settings, output, reference)
        number = self.engine.speak(wanted)
        if number is None:
            return "301 REMOTE UNAVAILABLE"
        if self.log_level >= UTTERANCE_LOG_LEVEL:
            print(f"orca-remote: utterance {number}: {wanted.note}", file=sys.stderr, flush=True)
        return "200 OK SPEAKING"

    def run(self) -> None:
        if self.source.readline(64) != "INIT\n":
            self.emit("399 INIT REQUIRED")
            return
        self.engine.start()
        try:
            self.emit("299-ORCA REMOTE\n299 OK LOADED SUCCESSFULLY")
            while True:
                line = self.source.readline(256)
                if not line:
                    return
                cmd = line.rstrip("\n")
                if cmd in ("SET", "AUDIO", "LOGLEVEL"):
                    self.emit(
                        "207 OK RECEIVING AUDIO SETTINGS"
                        if cmd == "AUDIO"
                        else "203 OK RECEIVING SETTINGS"
                    )
                    block = self.block()
                    if cmd == "AUDIO" and any(
                        line.partition("=")[0].strip() == "audio_output_method"
                        and line.partition("=")[2].strip() == "server"
                        for line in block.splitlines()
                    ):
                        # We send text to the client, never PCM to Speech Dispatcher.
                        # Reject its server-audio probe so it delivers module events directly.
                        self.emit("300 SERVER AUDIO NOT SUPPORTED")
                        continue
                    if cmd == "SET":
                        for setting in block.splitlines():
                            key, sep, value = setting.partition("=")
                            if not sep or len(key) > 64 or len(value) > 256:
                                raise ProtocolError("invalid setting")
                            self.settings[key] = value
                    elif cmd == "LOGLEVEL":
                        level = block.partition("=")[2].strip()
                        self.log_level = int(level) if level.isdecimal() else 0
                    self.emit("203 OK SETTINGS RECEIVED")
                elif cmd.startswith("LIST VOICES"):
                    with self.engine.lock:
                        output = self.engine.output
                    self.emit(list_response(output, cmd))
                elif cmd in ("SPEAK", "KEY", "CHAR", "SOUND_ICON"):
                    self.emit("202 OK RECEIVING MESSAGE")
                    text = self.block()
                    if cmd == "SOUND_ICON":
                        self.emit("301 SOUND ICONS NOT SUPPORTED")
                        continue
                    if cmd == "CHAR" and text == "space":
                        text = " "
                    try:
                        parts = parse(text) if cmd == "SPEAK" else [Part(text=text)]
                        # Serialize acceptance before worker callbacks can reach stdout.
                        with self.engine.lock:
                            self.emit(self.speak(cmd, parts))
                    except ProtocolError:
                        self.emit("301 UNSUPPORTED MESSAGE")
                elif cmd in ("STOP", "PAUSE"):
                    self.engine.stop(paused=cmd == "PAUSE")
                elif cmd == "QUIT":
                    self.engine.stop()
                    self.emit("210 OK QUIT")
                    return
                else:
                    self.emit("300 UNKNOWN COMMAND")
        except (EOFError, ProtocolError, UnicodeError):
            return
        finally:
            self.engine.close()


def protocol_output() -> TextIO:
    """Reserve stdout for the module protocol before loading native libraries.

    libxrdpapi can print diagnostics directly to fd 1 on failed channel opens.
    Send those to stderr, while protocol replies use a private duplicate.
    This process-wide redirection must happen before the worker starts.
    """
    sys.stdout.flush()
    descriptor = os.dup(sys.stdout.fileno())
    try:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        return os.fdopen(descriptor, "w", encoding="utf-8", buffering=1)
    except BaseException:
        os.close(descriptor)
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("config", nargs="?", help="Reserved Speech Dispatcher module config")
    parser.add_argument("--test-socket", help="Same-user deterministic test endpoint")
    args = parser.parse_args()
    factory = (lambda: UnixTestChannel(args.test_socket)) if args.test_socket else XrdpChannel
    try:
        status = None if args.test_socket else RuntimeStatus()
    except (OSError, ValueError):
        status = None
    try:
        reference = GlobalVoiceFile()
    except (OSError, ValueError):
        reference = None
    with protocol_output() as output:
        Module(
            sys.stdin,
            output,
            lambda callback: Engine(factory, callback, status=status.publish if status else None),
            reference.read if reference else lambda: None,
        ).run()


if __name__ == "__main__":
    main()
