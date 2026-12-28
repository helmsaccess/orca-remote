"""Client role of the protocol (docs/protokoll.md) for FreeRDP on Linux.

A remote NVDA with rdAccess or a remote Orca Remote sends speech and braille
through FreeRDP; these classes validate its messages, hand them to local output
and answer.  No I/O happens here: inbound bytes go to ``feed`` and outbound
frames to the ``send`` callable.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from .braille_protocol import Action, Input
from .client_voice import Group, Planner
from .speech_messages import (
    MAX_OPEN,
    Cancel,
    Done,
    Output,
    Pause,
    Ping,
    Pong,
    Progress,
    Sound,
    Speak,
    Tone,
    encode_message,
    parse_host_message,
)
from .wire import (
    BRAILLE_CHANNEL,
    MAX_CELLS,
    MAX_ROWS,
    SPEECH_CHANNEL,
    ControlFrame,
    Framer,
    ProtocolError,
    encode,
    hello,
    parse_hello,
    require_fields,
)

EMPTY_GESTURE_MAP = ["GlobalGestureMap", {}]
KEY_POLL_SECONDS = 0.2

Send = Callable[[bytes], None]
Log = Callable[[str], None]


class OutputUnavailable(Exception):
    """The local output of a channel cannot be used now, for example braille without BrlAPI."""


class Speaker(Protocol):
    """Local speech output.  No method waits for the synthesizer."""

    def output(self) -> Output:
        """What can be spoken now."""
        ...

    def refresh(self) -> None:
        """Looks for a changed or restarted synthesizer; ``output`` tells it later."""
        ...

    def planner(self) -> Planner:
        """Voices and settings for the next request."""
        ...

    def speak(
        self,
        group: Group,
        on_mark: Callable[[int], None],
        on_end: Callable[[bool], None],
    ) -> None:
        """Queues a group.  The callbacks come from other threads, ``on_end`` with
        whether the group was cancelled.
        """
        ...

    def cancel(self) -> None:
        """Drops what is queued and silences what is spoken."""
        ...


class Display(Protocol):
    def size(self) -> tuple[int, int]: ...

    def write(self, cells: Sequence[int]) -> None: ...

    def read_action(self, timeout: float) -> tuple[str, int] | None:
        """The next key of the display as a braille action, or None after the timeout."""
        ...

    def close(self) -> None: ...


class _Role:
    channel = ""

    def __init__(self, send: Send) -> None:
        self._send_raw = send
        self.framer = Framer()
        self.peer: str | None = None
        self.send_lock = threading.Lock()

    def _write(self, data: bytes) -> None:
        with self.send_lock:
            self._send_raw(data)

    def start(self) -> None:
        """The first message of the connection; the server answers with its own."""
        self._write(hello(self.channel))

    def feed(self, data: bytes) -> None:
        for frame in self.framer.feed(data):
            if isinstance(frame, ControlFrame):
                # Flow control only goes from the bridge to the server.
                raise ProtocolError("unexpected flow control from server")
            if self.peer is None:
                self.peer = parse_hello(frame.fields, self.channel).software
                self._greeted()
            else:
                self._receive(frame.fields)

    def _greeted(self) -> None:
        """The server's protocol_version was accepted."""
        raise NotImplementedError

    def _receive(self, obj: dict[str, object]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


@dataclass
class _Job:
    """An utterance that has no ``done`` yet."""

    message: Speak
    # The last mark the host knows as reached.
    reached: int = 0
    # Spoken, or nothing to speak; ``done`` waits for the utterances before.
    finished: bool = False
    note: str = ""


class SpeechClient(_Role):
    """Client side of NVDA-SPEECH: speaks locally and reports marks and ends.

    Every utterance that is waiting or spoken is a job.  ``attempt`` numbers the
    order given to the speaker: cancel, pause and an end that somebody else
    caused start a new number, and callbacks of an older one are ignored.
    Messages are sent under the lock, so their order is that of the events.
    """

    channel = SPEECH_CHANNEL

    def __init__(self, send: Send, speaker: Speaker, log: Log | None = None) -> None:
        super().__init__(send)
        self.speaker = speaker
        self.log = log
        self.lock = threading.Lock()
        self.jobs: list[_Job] = []
        self.attempt = 0
        self.last_utterance = 0
        self.paused = False
        self.closed = False
        self.announced: Output | None = None

    def _greeted(self) -> None:
        self._announce()

    def _announce(self) -> None:
        output = self.speaker.output()
        if output != self.announced:
            self._write(encode_message(output))
            self.announced = output

    def _receive(self, obj: dict[str, object]) -> None:
        match parse_host_message(obj):
            case Speak() as message:
                self._speak(message)
            case Cancel():
                self._cancel()
            case Pause(on):
                self._pause(on)
            case Ping():
                if self.closed:
                    raise ConnectionError("channel failed")
                self._write(encode_message(Pong()))
                self.speaker.refresh()
                self._announce()
            case Tone() | Sound():
                # Speech Dispatcher cannot play them; ``features`` does not name them.
                pass

    def _report(self, message: Progress | Done) -> None:
        try:
            self._write(encode_message(message))
        except OSError:
            # This may be a thread of the speech library.  The reading thread
            # ends the connection.
            self.closed = True

    def _speak(self, message: Speak) -> None:
        with self.lock:
            if message.utterance <= self.last_utterance:
                raise ProtocolError("utterances must ascend")
            if len(self.jobs) >= MAX_OPEN:
                raise ProtocolError("too many open utterances")
            self.last_utterance = message.utterance
            job = _Job(message)
            self.jobs.append(job)
            if not self.paused:
                self._start(job)
                self._settle()

    def _start(self, job: _Job) -> None:
        """Queues what is left of the job.  Called with the lock held."""
        planner = self.speaker.planner()
        groups = planner.plan(job.message, job.reached)
        if self.log is not None:
            job.note = planner.explain(job.message)
        job.finished = not groups
        for position, group in enumerate(groups, 1):
            self._queue(job, group, position == len(groups))

    def _queue(self, job: _Job, group: Group, last: bool) -> None:
        attempt = self.attempt

        def on_mark(mark: int) -> None:
            with self.lock:
                if attempt == self.attempt:
                    self._reach(job, mark)

        def on_end(cancelled: bool) -> None:
            with self.lock:
                if attempt != self.attempt:
                    return
                if cancelled:
                    # Another program, or the synthesizer failed: all of it is over.
                    self._drop("output ended")
                elif last:
                    job.finished = True
                    self._settle()
                elif group.marks:
                    self._reach(job, group.marks[-1])

        self.speaker.speak(group, on_mark, on_end)

    def _reach(self, job: _Job, mark: int) -> None:
        if mark > job.reached:
            job.reached = mark
            self._report(Progress(job.message.utterance, mark))

    def _settle(self) -> None:
        while self.jobs and self.jobs[0].finished:
            self._end(self.jobs.pop(0), None)

    def _end(self, job: _Job, reason: str | None) -> None:
        """``reason`` says why it was cancelled; None if it was not."""
        self._report(Done(job.message.utterance, reason is not None))
        if self.log is not None:
            self.log(f"utterance {job.message.utterance}: {job.note}; {reason or 'spoken'}")

    def _drop(self, reason: str) -> None:
        self.attempt += 1
        self.speaker.cancel()
        jobs, self.jobs = self.jobs, []
        for job in jobs:
            self._end(job, reason)

    def _cancel(self) -> None:
        with self.lock:
            self.paused = False
            # Also without a job: a character is done before it is heard.
            self._drop("cancelled by the host")

    def _pause(self, on: bool) -> None:
        with self.lock:
            if on == self.paused:
                return
            self.paused = on
            if on:
                self.attempt += 1
                self.speaker.cancel()
                return
            for job in self.jobs:
                if not job.finished:
                    self._start(job)
            self._settle()

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.attempt += 1
            self.jobs.clear()
            self.speaker.cancel()


def _check_server_state(attribute: object, value: object) -> None:
    """This client does not use the state (focus timing, caps lock, forms of input)."""
    if attribute == "timeSinceInput":
        valid = type(value) is int and value >= 0
    elif attribute == "capsLockToggle":
        valid = value is None or type(value) is bool
    elif attribute == "brailleInputForms":
        valid = isinstance(value, list) and all(isinstance(form, str) for form in value)
    else:
        raise ProtocolError("unsupported attribute value")
    if not valid:
        raise ProtocolError("invalid attribute value")


class BrailleClient(_Role):
    """Client side of NVDA-BRAILLE: show the server's cells, send actions back."""

    channel = BRAILLE_CHANNEL

    def __init__(self, send: Send, display: Display) -> None:
        super().__init__(send)
        self.display = display
        columns, rows = display.size()
        if not 0 <= columns <= MAX_CELLS or not 0 <= rows <= MAX_ROWS or columns * rows > MAX_CELLS:
            raise ValueError("unsupported display size")
        self.columns = columns if rows else 0
        self.rows = rows if columns else 0
        self.closed = threading.Event()

    def start(self) -> None:
        super().start()
        threading.Thread(target=self._read_keys, daemon=True).start()

    def _read_keys(self) -> None:
        # The display belongs to this thread: it reads the keys and closes it.
        try:
            while not self.closed.is_set():
                key = self.display.read_action(KEY_POLL_SECONDS)
                if key is not None and self.peer is not None:
                    self.action(*key)
        except (OSError, ValueError):
            pass
        finally:
            self.display.close()

    def close(self) -> None:
        self.closed.set()

    def _values(self) -> dict[str, object]:
        """Client state; the server waits for all of it and may ask for it again."""
        return {
            "supportedSettings": [],
            "displayDimensions": [self.columns, self.rows],
            # Input uses the action form only, which every server accepts.
            "gestureMap": EMPTY_GESTURE_MAP,
        }

    def _tell(self, attribute: str, value: object) -> None:
        self._write(encode("attribute_value", attribute=attribute, value=value))

    def _greeted(self) -> None:
        for attribute, value in self._values().items():
            self._tell(attribute, value)

    def _receive(self, obj: dict[str, object]) -> None:
        kind = obj.get("type")
        if kind == "attribute_request":
            require_fields(obj, "attribute")
            attribute, values = obj["attribute"], self._values()
            if not isinstance(attribute, str) or attribute not in values:
                raise ProtocolError("unsupported attribute request")
            self._tell(attribute, values[attribute])
        elif kind == "attribute_value":
            require_fields(obj, "attribute", "value")
            _check_server_state(obj["attribute"], obj["value"])
        elif kind == "display":
            require_fields(obj, "cells")
            self._show(obj)
        else:
            raise ProtocolError("unsupported braille message")

    def _show(self, obj: dict[str, object]) -> None:
        cells = obj["cells"]
        if not isinstance(cells, list) or not all(
            type(cell) is int and 0 <= cell <= 255 for cell in cells
        ):
            raise ProtocolError("invalid braille cells")
        if len(cells) != self.columns * self.rows:
            # A frame for an old display size.
            return
        self.display.write(cells)

    def action(self, action: str, argument: int = 0) -> None:
        try:
            Input(Action(action), argument).validate(self.columns * self.rows)
        except ProtocolError as error:
            raise ValueError("invalid braille action argument") from error
        self._write(encode("braille_input", action=action, argument=argument))
