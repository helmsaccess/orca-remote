"""One active utterance; only the I/O worker owns the RDP handle.

Peer liveness is bounded independently of utterance duration. A responsive peer
may legitimately speak a long unmarked part or remain paused; it can always be
cancelled explicitly. A stalled synthesizer on a responsive peer is not detected
by the transport heartbeat and does not imply successful speech completion.
"""

from __future__ import annotations

import contextlib
import select
import socket
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace

from .host_speech import Request
from .speech_messages import (
    Cancel,
    ClientMessage,
    Done,
    Mark,
    Output,
    Ping,
    Progress,
    Speak,
    encode_message,
    parse_client_message,
)
from .transport import Channel, Selectable
from .wire import (
    MAX_UTTERANCE,
    SPEECH_CHANNEL,
    ControlFrame,
    Framer,
    JsonFrame,
    ProtocolError,
    VersionMismatch,
    hello,
    parse_hello,
)

# Upper bound for one worker pass; timers below are checked at this granularity.
TICK = 0.02


class PeerGone(ConnectionError):
    """The peer cannot answer any more: EOF, rd_pipe XOFF, no client, or an expired heartbeat."""


@dataclass
class _Open:
    """The utterance Speech Dispatcher waits for."""

    utterance: int
    # Marks not reported yet, by their number.
    marks: list[tuple[int, str]]
    numbers: frozenset[int]
    # Messages for the rest of a long text; each has a number of its own.
    rest: list[Speak]
    started: bool = False


class Engine:
    def __init__(
        self,
        factory: Callable[[], Channel],
        event: Callable[[str], None],
        *,
        connect_timeout: float = 2.0,
        status: Callable[[bool, int], None] | None = None,
        peer_timeout: float = 5.0,
        handshake_timeout: float = 15.0,
    ) -> None:
        self.factory = factory
        self.event = event
        self.connect_timeout = connect_timeout
        self.handshake_timeout = handshake_timeout
        self.status = status
        self.peer_timeout = peer_timeout
        self.ready = threading.Event()
        self.stopping = threading.Event()
        self.lock = threading.RLock()
        # What the worker has yet to write.
        self.commands: deque[Speak | Cancel] = deque()
        self.open: _Open | None = None
        self.last_utterance = 0
        # The last utterance written to the channel while its ``done`` is missing.
        self.unanswered: int | None = None
        self.output: Output | None = None
        # Another number for each ``output``, also of another process of this module.
        self.output_number = 0
        self.peer: str | None = None
        self.peer_seen = False
        self.last_peer_message = 0.0
        self.wake_r: socket.socket | None = None
        self.wake_w: socket.socket | None = None
        self.thread = threading.Thread(target=self._run, name="orca-remote-io", daemon=True)

    def start(self) -> None:
        self.wake_r, self.wake_w = socket.socketpair()
        self.wake_r.setblocking(False)
        self.wake_w.setblocking(False)
        self.thread.start()

    def _wake(self) -> None:
        # Called with the lock held; the worker closes the pair under the same lock.
        if self.wake_w is not None:
            try:
                self.wake_w.send(b"\0")
            except OSError:
                # A full buffer already holds a pending wake-up. Never block the caller.
                pass

    def _read(self, channel: Channel, timeout: float) -> bytes | None:
        wake = self.wake_r
        if wake is None or not isinstance(channel, Selectable):
            return channel.read(timeout)
        readable, _, _ = select.select([channel, wake], [], [], timeout)
        if wake in readable:
            try:
                wake.recv(4096)
            except BlockingIOError:
                pass
        return channel.read(timeout) if channel in readable else None

    def speak(self, request: Request) -> int | None:
        """The number of the accepted utterance; None if it cannot be spoken now."""
        with self.lock:
            if not self.ready.is_set() or self.open is not None:
                return None
            own = [] if request.message.kind else [1]
            numbers = frozenset([*own, *(number for number, _name in request.marks)])
            self.open = _Open(0, list(request.marks), numbers, list(request.rest))
            return self._say(self.open, request.message)

    def _say(self, utterance: _Open, message: Speak) -> int:
        self.last_utterance += 1
        utterance.utterance = self.last_utterance
        self.commands.append(replace(message, utterance=self.last_utterance))
        self._wake()
        return self.last_utterance

    def stop(self, paused: bool = False) -> None:
        # For the host the utterance ends here; later messages about it are ignored.
        with self.lock:
            self.commands.clear()
            if self.ready.is_set():
                # Also without an open utterance: a character is done before it is heard.
                self.commands.append(Cancel())
                self._wake()
            self._finish("704 PAUSE" if paused else "703 STOP")

    def _finish(self, event: str) -> None:
        """Ends the open utterance; Speech Dispatcher needs BEGIN before every other event."""
        finished, self.open = self.open, None
        if finished is not None:
            self._begin(finished)
            self.event(event)

    def _begin(self, utterance: _Open) -> None:
        if not utterance.started:
            utterance.started = True
            self.event("701 BEGIN")

    def _reach(self, utterance: _Open, mark: int) -> None:
        """Reports every mark up to this one: synthesizers leave some out."""
        while utterance.marks and utterance.marks[0][0] <= mark:
            self.event("700-" + utterance.marks.pop(0)[1] + "\n700 INDEX MARK")

    def close(self) -> None:
        self.stopping.set()
        with self.lock:
            self._wake()
        self.thread.join(timeout=3)
        try:
            if self.status:
                self.status(False, self.output_number)
        except OSError:
            pass

    def _disconnect(self) -> None:
        with self.lock:
            # Retire ownership before callbacks, including a possibly broken
            # Speech Dispatcher output. Repeated cleanup cannot emit twice.
            self.ready.clear()
            self.peer = None
            self.peer_seen = False
            self.output = None
            self.commands.clear()
            self.unanswered = None
            try:
                if self.status:
                    self.status(False, self.output_number)
            except OSError:
                # RuntimeStatus already tolerates filesystem errors. Keep the
                # optional callback boundary independent from terminal delivery.
                pass
            self._finish("703 STOP")

    def _send(self, channel: Channel) -> None:
        with self.lock:
            while self.commands:
                message = self.commands.popleft()
                if isinstance(message, Speak):
                    self.unanswered = message.utterance
                channel.write(encode_message(message))

    def _feed(self, channel: Channel, framer: Framer, data: bytes) -> None:
        for frame in framer.feed(data):
            self.peer_seen = True
            self.last_peer_message = time.monotonic()
            if isinstance(frame, ControlFrame):
                # Every XON starts a new client connection with its own hello.
                if not frame.connected:
                    raise PeerGone("rd_pipe disconnected")
                self.peer = None
                channel.write(hello(SPEECH_CHANNEL))
            elif self.peer is None:
                self.peer = parse_hello(frame.fields, SPEECH_CHANNEL).software
            else:
                self._receive(parse_client_message(frame.fields))

    def _receive(self, message: ClientMessage) -> None:
        with self.lock:
            if isinstance(message, Output):
                self.output = message
                self.output_number = time.monotonic_ns()
                self.ready.set()
                return
            if not isinstance(message, (Progress, Done)):
                return
            if isinstance(message, Done) and message.utterance == self.unanswered:
                self.unanswered = None
            utterance = self.open
            if utterance is None or utterance.utterance != message.utterance:
                # Crossed with a cancel.
                return
            if isinstance(message, Progress):
                if message.mark not in utterance.numbers:
                    raise ProtocolError("unknown mark")
                self._begin(utterance)
                self._reach(utterance, message.mark)
            elif message.cancelled:
                self._finish("703 STOP")
            else:
                self._begin(utterance)
                if utterance.rest:
                    marks = [
                        part.number
                        for message in utterance.rest
                        for part in message.parts
                        if isinstance(part, Mark)
                    ]
                    self._reach(utterance, min(marks, default=MAX_UTTERANCE) - 1)
                    self._say(utterance, utterance.rest.pop(0))
                    return
                self._reach(utterance, MAX_UTTERANCE)
                self._finish("702 END")

    def _run(self) -> None:
        try:
            self._serve()
        finally:
            with self.lock:
                for wake in (self.wake_r, self.wake_w):
                    if wake is not None:
                        wake.close()
                self.wake_r = self.wake_w = None

    def _serve(self) -> None:
        while not self.stopping.is_set():
            channel: Channel | None = None
            framer = Framer()
            gone = False
            try:
                channel = self.factory()
                self._converse(channel, framer)
            except (OSError, ValueError, RuntimeError) as error:
                gone = isinstance(error, PeerGone)
                if isinstance(error, VersionMismatch):
                    # The only peer text that is reported: a validated software name.
                    print(f"orca-remote: {error}", file=sys.stderr, flush=True)
                # Deliberately do not log peer payloads, text, or exception arguments.
            finally:
                try:
                    spoken = self.unanswered
                    if channel is not None and spoken is not None:
                        # The RDP transport may buffer writes during a transient network
                        # outage, so a restored peer cannot keep the abandoned speech
                        # ahead of a new connection's utterances.
                        with contextlib.suppress(OSError, ValueError):
                            channel.write(encode_message(Cancel()))
                    self._disconnect()
                    if channel is not None and spoken is not None and not gone:
                        with contextlib.suppress(OSError, ValueError):
                            self._await_end(channel, framer, spoken)
                finally:
                    if channel is not None:
                        channel.close()
            self.stopping.wait(0.5)

    def _converse(self, channel: Channel, framer: Framer) -> None:
        opened = time.monotonic()
        ping_at = report_at = opened
        while not self.stopping.is_set():
            try:
                data = self._read(channel, TICK)
            except ConnectionError as error:
                raise PeerGone("RDP peer disconnected") from error
            if data:
                self._feed(channel, framer, data)
            now = time.monotonic()
            if not self.peer_seen and now - opened > self.connect_timeout:
                raise PeerGone("RDP pipe has no client")
            if self.status and now >= report_at:
                self.status(self.ready.is_set(), self.output_number)
                report_at = now + 0.5
            if not self.ready.is_set():
                if now - opened > self.handshake_timeout:
                    raise TimeoutError("the client offers no speech")
                continue
            if now - self.last_peer_message > self.peer_timeout:
                raise PeerGone("RDP peer heartbeat expired")
            if now >= ping_at:
                channel.write(encode_message(Ping()))
                ping_at = now + 0.5
            self._send(channel)

    def _await_end(self, channel: Channel, framer: Framer, utterance: int) -> None:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            for frame in framer.feed(channel.read(0.05) or b""):
                if isinstance(frame, JsonFrame):
                    message = parse_client_message(frame.fields)
                    if isinstance(message, Done) and message.utterance == utterance:
                        return
