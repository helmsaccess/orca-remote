"""One active utterance; only the I/O worker owns the RDP handle.

Peer liveness is bounded independently of utterance duration. A responsive peer
may legitimately speak a long unmarked part or remain paused; it can always be
cancelled explicitly. A stalled synthesizer on a responsive peer is not detected
by the transport heartbeat and does not imply successful speech completion.
"""

from __future__ import annotations

import queue
import select
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .protocol import CHANNEL, Decoder, Message, ProtocolError, encode
from .transport import Channel, Selectable
from .utterance import Part
from .voices import Voice, find_voice

# Upper bound for one worker pass; timers below are checked at this granularity.
TICK = 0.02


class PeerGone(ConnectionError):
    """The peer cannot answer any more: EOF, rd_pipe XOFF, no client, or an expired heartbeat."""


@dataclass(frozen=True)
class Speak:
    parts: tuple[Part, ...]
    generation: int
    settings: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Cancel:
    utterance: int | None


class Engine:
    def __init__(
        self,
        factory: Callable[[], Channel],
        event: Callable[[str], None],
        *,
        connect_timeout: float = 2.0,
        status: Callable[[bool], None] | None = None,
        peer_timeout: float = 5.0,
    ) -> None:
        self.factory = factory
        self.event = event
        self.connect_timeout = connect_timeout
        self.peer_seen = False
        self.status = status
        self.peer_timeout = peer_timeout
        self.last_peer_reply = 0.0
        self.ready = threading.Event()
        self.stopping = threading.Event()
        self.lock = threading.RLock()
        self.generation = 0
        self.pending = False
        self.commands: queue.Queue[Speak | Cancel] = queue.Queue(maxsize=8)
        self.active: dict[int, str] = {}
        self.end_index = 0
        self.started = False
        self.correlated = False
        self.text_processing = False
        self.key_processing = False
        self.character_processing = False
        self.voice_selection = False
        self.voice_defaults = False
        self.session_ready = False
        self.version_seen = False
        self.commands_seen = False
        self.requested_capabilities = False
        self.active_correlated = False
        self.utterance_id: int | None = None
        self.last_cancel_id: int | None = None
        self.supported: set[str] = set()
        self.voices: tuple[Voice, ...] | None = None
        self.next_index = 1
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

    def _selected_voice(self, selected: str) -> Voice | None:
        """Return the NVDA voice for an Orca voice name, or None for NVDA's current voice.

        While Orca Remote is the synthesizer, speech always goes to the RDP peer.
        A voice the peer does not offer (a name left from a local synthesizer, an
        empty catalog or no voice selection support) falls back to NVDA's current
        voice instead of silencing Orca.
        """
        if selected in ("NULL", "NVDA", "") or not self.voice_selection or not self.voices:
            return None
        try:
            return find_voice(self.voices, selected)
        except ProtocolError:
            return None

    def speak(self, parts: list[Part], settings: dict[str, str] | None = None) -> bool:
        with self.lock:
            if not self.ready.is_set() or self.end_index or self.pending:
                return False
            try:
                self.commands.put_nowait(
                    Speak(tuple(parts), self.generation, tuple((settings or {}).items()))
                )
                self.pending = True
            except queue.Full:
                return False
            self._wake()
            return True

    def stop(self, paused: bool = False) -> None:
        # Stop has priority and invalidates old indices synchronously.
        with self.lock:
            was_active = bool(self.end_index) or self.pending
            was_started = self.started
            target_id = self.utterance_id if self.active_correlated else self.last_cancel_id
            self.last_cancel_id = target_id
            self._clear()
            if self.ready.is_set() and (target_id is not None or not self.correlated):
                self.commands.put_nowait(Cancel(target_id))
                self._wake()
            if was_active:
                self._emit_terminal("704 PAUSE" if paused else "703 STOP", was_started)

    def _emit_terminal(self, event: str, was_started: bool) -> None:
        # The output-module protocol requires BEGIN before every terminal event,
        # including a request cancelled before the remote queue starts playback.
        # Preserve real playback BEGIN normally; only close an unstarted request
        # with the permitted receive-time fallback. Never fabricate text marks.
        if not was_started:
            self.event("701 BEGIN")
        self.event(event)

    def close(self) -> None:
        self.stopping.set()
        with self.lock:
            self._wake()
        self.thread.join(timeout=3)
        try:
            if self.status:
                self.status(False)
        except OSError:
            pass

    def _clear(self) -> None:
        self.generation += 1
        self.pending = False
        self.active.clear()
        self.end_index = 0
        self.utterance_id = None
        self.active_correlated = False
        self.started = False
        while True:
            try:
                self.commands.get_nowait()
            except queue.Empty:
                break

    def _disconnect(self) -> None:
        with self.lock:
            # Retire ownership before callbacks, including a possibly broken
            # Speech Dispatcher output. Repeated cleanup cannot emit twice.
            self.ready.clear()
            self.peer_seen = False
            self.last_peer_reply = 0.0
            self.supported.clear()
            self.correlated = False
            self.text_processing = False
            self.key_processing = False
            self.character_processing = False
            self.voice_selection = False
            self.voice_defaults = False
            self.session_ready = False
            self.version_seen = False
            self.commands_seen = False
            self.requested_capabilities = False
            self.voices = None
            active = bool(self.end_index) or self.pending
            was_started = self.started
            self._clear()
            try:
                if self.status:
                    self.status(False)
            except OSError:
                # RuntimeStatus already tolerates filesystem errors. Keep the
                # optional callback boundary independent from terminal delivery.
                pass
            if active:
                self._emit_terminal("703 STOP", was_started)

    def _allocate(self) -> int:
        # Never reuse indices within one module lifetime: delayed callbacks stay stale.
        if self.next_index >= 2147483647:
            raise ProtocolError("index space exhausted; restart module")
        index = self.next_index
        self.next_index += 1
        return index

    def _send(self, channel: Channel, cmd: Speak | Cancel) -> None:
        with self.lock:
            if isinstance(cmd, Cancel):
                if self.correlated and cmd.utterance is not None:
                    channel.write(encode("cancel", utterance=cmd.utterance))
                else:
                    channel.write(encode("cancel"))
                return
            if cmd.generation != self.generation:
                return
            self.pending = False
            self.active_correlated = self.correlated
            sequence: list[object] = []
            resets: list[object] = []
            settings = dict(cmd.settings)
            for setting, command in (
                ("rate", "RateCommand"),
                ("pitch", "PitchCommand"),
                ("volume", "VolumeCommand"),
            ):
                if command in self.supported and setting in settings:
                    try:
                        value = int(settings[setting])
                    except ValueError as error:
                        raise ProtocolError("invalid numeric speech setting") from error
                    if not -100 <= value <= 100:
                        raise ProtocolError("speech setting out of range")
                    sequence.append(
                        [
                            command,
                            {
                                "_offset": int(value / 2),
                                "_multiplier": 1,
                                "isDefault": int(value / 2) == 0,
                            },
                        ]
                    )
                    resets.append([command, {"_offset": 0, "_multiplier": 1, "isDefault": True}])
            if (
                "CharacterModeCommand" in self.supported
                and settings.get("_character") == "true"
                and not self.character_processing
            ):
                sequence.append(["CharacterModeCommand", {"state": True, "isDefault": False}])
                resets.append(["CharacterModeCommand", {"state": False, "isDefault": True}])
            language = settings.get("language", "")
            if "LangChangeCommand" in self.supported and language and language != "NULL":
                sequence.append(["LangChangeCommand", {"lang": language, "isDefault": False}])
                resets.append(["LangChangeCommand", {"lang": None, "isDefault": True}])
            start = self._allocate()
            self.utterance_id = start
            self.active[start] = "BEGIN"
            sequence.append(["IndexCommand", {"index": start}])
            for part in cmd.parts:
                if part.text:
                    sequence.append(part.text)
                if part.mark:
                    index = self._allocate()
                    self.active[index] = part.mark
                    sequence.append(["IndexCommand", {"index": index}])
            sequence.extend(resets)
            self.end_index = self._allocate()
            sequence.append(["IndexCommand", {"index": self.end_index}])
            metadata: dict[str, object] = {}
            voice = self._selected_voice(settings.get("synthesis_voice", "NULL"))
            if voice is not None:
                metadata["orcaVoice"] = voice.identifier
            elif self.voice_defaults:
                metadata["orcaVoiceDefault"] = True
            if self.active_correlated:
                metadata["utterance"] = self.utterance_id
            if self.character_processing and settings.get("_kind") == "char":
                metadata["orcaCharacter"] = True
            if self.key_processing and settings.get("_kind") == "key":
                metadata["orcaKey"] = True
            if self.text_processing:
                punctuation = settings.get("punctuation_mode", "none").lower()
                if punctuation not in ("none", "some", "most", "all"):
                    raise ProtocolError("invalid punctuation mode")
                metadata["orcaPunctuation"] = punctuation
            channel.write(encode("speak", sequence=sequence, **metadata))

    def _receive(self, channel: Channel, message: Message) -> None:
        self.peer_seen = True
        self.last_peer_reply = time.monotonic()
        if message.kind == "connected":
            channel.write(encode("protocol_version", version=2, channel=CHANNEL))
        elif message.kind == "version":
            self.version_seen = True
            if not self.requested_capabilities:
                self.requested_capabilities = True
                channel.write(encode("attribute_request", attribute="supportedCommands"))
                channel.write(encode("attribute_request", attribute="speechUtteranceIds"))
                channel.write(encode("attribute_request", attribute="speechSessionReady"))
                channel.write(encode("attribute_request", attribute="orcaTextProcessing"))
                channel.write(encode("attribute_request", attribute="orcaKeyProcessing"))
                channel.write(encode("attribute_request", attribute="orcaCharacterProcessing"))
                channel.write(encode("attribute_request", attribute="orcaVoiceSelection"))
                channel.write(encode("attribute_request", attribute="orcaVoiceDefaults"))
        elif message.kind == "voices" and isinstance(message.value, tuple):
            voices: list[Voice] = []
            for voice in message.value:
                if not isinstance(voice, Voice):
                    raise ProtocolError("invalid voice catalog message")
                voices.append(voice)
            with self.lock:
                self.voices = tuple(voices)
        elif message.kind == "voice_defaults":
            self.voice_defaults = message.value is True
        elif message.kind == "voice_selection":
            self.voice_selection = message.value is True
        elif message.kind == "character_processing":
            self.character_processing = message.value is True
        elif message.kind == "key_processing":
            self.key_processing = message.value is True
        elif message.kind == "text_processing":
            self.text_processing = message.value is True
        elif message.kind == "session_ready":
            self.session_ready = message.value is True
            if not self.session_ready and self.ready.is_set():
                raise ConnectionError("NVDA speech session is no longer ready")
            if self.version_seen and self.commands_seen and self.correlated and self.session_ready:
                self.ready.set()
        elif message.kind == "correlation":
            self.correlated = message.value is True
            if self.version_seen and self.commands_seen and self.correlated and self.session_ready:
                self.ready.set()
        elif message.kind == "commands" and isinstance(message.value, tuple):
            commands: set[str] = set()
            for command in message.value:
                if not isinstance(command, str):
                    raise ProtocolError("invalid supported command")
                commands.add(command)
            self.supported = commands
            # supportedCommands is also pushed when the local synthesizer changes.
            # Invalidate old IDs before asking the permission-aware existing sender.
            with self.lock:
                self.voices = None
            channel.write(encode("attribute_request", attribute="availableVoices"))
            self.commands_seen = True
            if self.version_seen and self.correlated and self.session_ready:
                self.ready.set()
        elif message.kind == "disconnected":
            raise PeerGone("rd_pipe disconnected")
        elif message.kind == "request":
            values: dict[str, object] = {
                "protocolVersion": 2,
                "timeSinceInput": 0,
                "supportedSettings": [],
                "capsLockToggle": None,
            }
            if message.value in values:
                channel.write(
                    encode(
                        "attribute_value", attribute=message.value, value=values[str(message.value)]
                    )
                )
        elif message.kind == "index":
            with self.lock:
                index = message.value
                if self.active_correlated and (
                    message.utterance is None or message.utterance != self.utterance_id
                ):
                    return
                if type(index) is not int:
                    return
                if index == 0 and self.end_index:
                    was_started = self.started
                    self._clear()
                    self._emit_terminal("703 STOP", was_started)
                elif index == self.end_index and self.end_index:
                    was_started = self.started
                    self._clear()
                    self._emit_terminal("702 END", was_started)
                elif index in self.active:
                    mark = self.active.pop(index)
                    if mark == "BEGIN":
                        self.started = True
                        self.event("701 BEGIN")
                    else:
                        self.event("700-" + mark + "\n700 INDEX MARK")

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
            cancel_target: int | None = None
            gone = False
            try:
                channel = self.factory()
                decoder = Decoder()
                opened = time.monotonic()
                handshake = opened + 15
                ping_at = opened
                report_at = opened
                while not self.stopping.is_set():
                    try:
                        data = self._read(channel, TICK)
                    except ConnectionError as error:
                        raise PeerGone("RDP peer disconnected") from error
                    if data:
                        for message in decoder.feed(data):
                            self._receive(channel, message)
                    if not self.peer_seen and time.monotonic() - opened > self.connect_timeout:
                        raise PeerGone("RDP pipe has no client")
                    if not self.ready.is_set() and time.monotonic() > handshake:
                        raise TimeoutError("rdAccess v2 negotiation timed out")
                    now = time.monotonic()
                    if self.status and now >= report_at:
                        self.status(self.ready.is_set())
                        report_at = now + 0.5
                    if self.version_seen and not self.ready.is_set() and now >= ping_at:
                        channel.write(encode("attribute_request", attribute="speechSessionReady"))
                        # NVDA usually becomes ready within milliseconds; back off after that.
                        ping_at = now + (0.05 if now - opened < 1 else 0.25)
                    if self.ready.is_set():
                        if now - self.last_peer_reply > self.peer_timeout:
                            raise PeerGone("RDP peer heartbeat expired")
                        if now >= ping_at:
                            channel.write(
                                encode("attribute_request", attribute="speechSessionReady")
                            )
                            ping_at = now + 0.5
                        while True:
                            try:
                                cmd = self.commands.get_nowait()
                            except queue.Empty:
                                break
                            self._send(channel, cmd)
            except (OSError, ValueError, RuntimeError) as error:
                gone = isinstance(error, PeerGone)
                # Preserve the correlation before disconnect clears local state. The
                # RDP transport may buffer writes during a transient network outage.
                # Queue CANCEL before channel close so restored peers cannot retain
                # the abandoned speech ahead of a new connection's utterances.
                with self.lock:
                    cancel_target = (
                        self.utterance_id if self.active_correlated else self.last_cancel_id
                    )
                # Deliberately do not log peer payloads, text, or exception arguments.
                self._disconnect()
            finally:
                try:
                    with self.lock:
                        target = cancel_target
                        if target is None:
                            target = (
                                self.utterance_id if self.active_correlated else self.last_cancel_id
                            )
                    if channel and target is not None:
                        # A bounded correlated cancellation acknowledgement precedes channel close.
                        # It cannot cancel a newer request belonging to the same client handler.
                        # A peer known to be gone still gets the buffered CANCEL but cannot
                        # acknowledge it; do not delay the reconnect by waiting for that.
                        try:
                            channel.write(encode("cancel", utterance=target))
                            deadline = time.monotonic() + (0 if gone else 1)
                            while time.monotonic() < deadline:
                                data = channel.read(0.05)
                                if data and any(
                                    message.kind == "index"
                                    and message.value == 0
                                    and message.utterance == target
                                    for message in decoder.feed(data)
                                ):
                                    break
                        except (OSError, ValueError):
                            pass
                    self._disconnect()
                finally:
                    if channel:
                        channel.close()
            self.stopping.wait(0.5)
