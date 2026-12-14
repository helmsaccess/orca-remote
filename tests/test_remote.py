from __future__ import annotations

import io
import json
import queue
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from orca_remote.engine import Engine
from orca_remote.module import Module
from orca_remote.protocol import MAX_FRAME, Decoder, Message, ProtocolError, encode
from orca_remote.utterance import Part, parse
from orca_remote.voices import Voice, voice_label


class DecoderTests(unittest.TestCase):
    def test_fragmented_negotiation_without_unpickling(self):
        payload = b"`protocolVersion`\x02"
        wire = (
            b"\x11S@"
            + len(payload).to_bytes(2, "little")
            + payload
            + encode("protocol_version", version=2, channel="NVDA-SPEECH")
        )
        decoder = Decoder()
        results = []
        for byte in wire:
            results.extend(decoder.feed(bytes([byte])))
        self.assertEqual(["connected", "version", "version"], [r.kind for r in results])

    def test_legacy_object_payload_never_executed(self):
        payload = b"`supportedSettings`" + b"cos\nsystem\n(S'touch /tmp/SHOULD_NOT_EXIST'\ntR."
        self.assertEqual([], Decoder().feed(b"S@" + len(payload).to_bytes(2, "little") + payload))

    def test_legacy_attribute_request_before_the_client_switched_to_json(self):
        # rdAccess: "S@" + little-endian size + backtick-quoted ASCII name, empty value.
        requests = b"".join(
            b"S@" + len(payload).to_bytes(2, "little") + payload
            for payload in (b"`timeSinceInput`", b"`protocolVersion`", b"`supportedSettings`")
        )
        self.assertEqual(
            [
                Message("request", "timeSinceInput"),
                Message("request", "protocolVersion"),
                Message("request", "supportedSettings"),
            ],
            Decoder().feed(requests),
        )
        for payload in (b"`" + b"x" * 65 + b"`", b"`time\xffSinceInput`", b"`timeSinceInput"):
            with self.subTest(payload=payload), self.assertRaises(ProtocolError):
                Decoder().feed(b"S@" + len(payload).to_bytes(2, "little") + payload)

    def test_rejects_legacy_speech_and_old_client(self):
        for wire in [b"SS\x00\x00", b"S@\x12\x00`protocolVersion`\x01"]:
            with self.subTest(wire=wire), self.assertRaises(ProtocolError):
                # Real legacy frame size is constructed to avoid incomplete-frame false success.
                if wire[1:2] == b"@":
                    payload = b"`protocolVersion`\x01"
                    wire = b"S@" + len(payload).to_bytes(2, "little") + payload
                Decoder().feed(wire)

    def test_validation(self):
        cases = [
            b'{"type":"index","index":true}\n',
            b'{"type":"index","index":-1}\n',
            b'{"type":"index","index":1,"index":2}\n',
            b'{"type":"wave","fileName":"secret"}\n',
            b'{"type":"protocol_version","version":2,"channel":"OTHER"}\n',
            b'{"type":"protocol_version","version":false}\n',
            b'{"type":"index","index":"\xff"}\n',
        ]
        for wire in cases:
            with self.subTest(wire=wire), self.assertRaises(ProtocolError):
                Decoder().feed(wire)

    def test_bounded_buffer(self):
        with self.assertRaises(ProtocolError):
            Decoder().feed(b"{" + b" " * MAX_FRAME)

    def test_unicode_and_combined_frames(self):
        frames = Decoder().feed(encode("index", index=17) + b"\x13")
        self.assertEqual([Message("index", 17), Message("disconnected")], frames)
        self.assertIn("ä", encode("speak", sequence=["ä"]).decode())


class LiveNegotiationRegression(unittest.TestCase):
    def test_initial_legacy_index_zero_in_same_read_as_version(self):
        observed = bytes.fromhex("534012006070726f746f636f6c56657273696f6e6002537802000000")
        self.assertEqual([Message("version", 2), Message("index", 0)], Decoder().feed(observed))


class SsmlTests(unittest.TestCase):
    def test_marks_and_entities(self):
        self.assertEqual(
            [Part(text="Hallo & "), Part(mark="__spd_id_1"), Part(text="Welt")],
            parse('<speak>Hallo &amp; <mark name="__spd_id_1"/>Welt</speak>'),
        )

    def test_rejects_injection(self):
        for text in [
            '<!DOCTYPE x [<!ENTITY y SYSTEM "file:///etc/passwd">]><speak>&y;</speak>',
            '<speak><audio src="/tmp/file"/></speak>',
            '<mark name="x&#10;703 STOP"/>',
            "<speak>broken",
        ]:
            with self.subTest(text=text), self.assertRaises(ProtocolError):
                parse(text)

    def test_literal_and_bounds(self):
        self.assertEqual([Part(text="2 < 3")], parse("2 < 3"))
        with self.assertRaises(ProtocolError):
            parse("x" * 65537)


class Peer:
    def __init__(self):
        self.incoming = queue.Queue()
        self.sent = []
        self.closed = False

    def read(self, timeout):
        try:
            return self.incoming.get(timeout=timeout)
        except queue.Empty:
            return None

    def write(self, data):
        self.sent.append(json.loads(data))

    def close(self):
        self.closed = True


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.peer = Peer()
        self.events = []
        self.engine = Engine(lambda: self.peer, self.events.append)
        self.engine.ready.set()

    def send(self, text="Hallo"):
        self.assertTrue(self.engine.speak(parse(text)))
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        return self.peer.sent[-1]["sequence"]

    def test_terminal_events_have_one_begin_even_before_remote_playback(self):
        # Output module contract: every END/STOP/PAUSE follows BEGIN. A remote
        # queue may be cancelled before NVDA reaches its first index.
        for terminal in ("stop", "pause", "disconnect", "peer_cancel", "end"):
            for playback_started in (False, True):
                with self.subTest(terminal=terminal, playback_started=playback_started):
                    self.setUp()
                    self.engine.correlated = True
                    sequence = self.send()
                    utterance = self.engine.utterance_id
                    indices = [part[1]["index"] for part in sequence if isinstance(part, list)]
                    if playback_started:
                        self.engine._receive(self.peer, Message("index", indices[0], utterance))
                    else:
                        self.assertEqual([], self.events)
                    expected = "703 STOP"
                    if terminal in ("stop", "pause"):
                        self.engine.stop(paused=terminal == "pause")
                        expected = "704 PAUSE" if terminal == "pause" else "703 STOP"
                    elif terminal == "disconnect":
                        self.engine._disconnect()
                    else:
                        index = 0 if terminal == "peer_cancel" else indices[-1]
                        self.engine._receive(self.peer, Message("index", index, utterance))
                        expected = "703 STOP" if terminal == "peer_cancel" else "702 END"
                    self.assertEqual(["701 BEGIN", expected], self.events)
                    # Terminal state must also reject the old first/last index.
                    for index in indices:
                        self.engine._receive(self.peer, Message("index", index, utterance))
                    self.engine.stop()
                    self.assertEqual(["701 BEGIN", expected], self.events)

    def test_end_requires_real_known_index(self):
        seq = self.send('<speak>Hallo<mark name="__spd_id_1"/> Welt</speak>')
        self.engine._receive(self.peer, Message("index", 99999))
        self.assertEqual([], self.events)
        indices = [part[1]["index"] for part in seq if isinstance(part, list)]
        for index in indices:
            self.engine._receive(self.peer, Message("index", index))
        self.assertEqual(["701 BEGIN", "700-__spd_id_1\n700 INDEX MARK", "702 END"], self.events)

    def test_stop_invalidates_delayed_indices(self):
        self.send()
        last = self.engine.end_index
        self.engine.stop()
        self.engine._receive(self.peer, Message("index", last))
        self.assertEqual(["701 BEGIN", "703 STOP"], self.events)
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        self.assertEqual("cancel", self.peer.sent[-1]["type"])

    def test_stop_wins_over_dequeued_unsent_speech(self):
        self.assertTrue(self.engine.speak([Part(text="old")]))
        dequeued = self.engine.commands.get_nowait()
        self.engine.stop()
        self.engine._send(self.peer, dequeued)
        self.assertEqual([], self.peer.sent)
        self.assertEqual(["701 BEGIN", "703 STOP"], self.events)

    def test_pause_is_distinct_from_success(self):
        self.send()
        self.engine.stop(paused=True)
        self.assertEqual(["701 BEGIN", "704 PAUSE"], self.events)

    def test_disconnect_and_unsolicited_cancel(self):
        self.send()
        self.engine._receive(self.peer, Message("index", 0))
        self.assertEqual(["701 BEGIN", "703 STOP"], self.events)
        self.send()
        self.engine._disconnect()
        self.assertEqual(["701 BEGIN", "703 STOP", "701 BEGIN", "703 STOP"], self.events)
        self.assertFalse(self.engine.speak([Part(text="offline")]))

    def test_disconnect_during_speech_then_reconnect_rejects_old_completion(self):
        self.engine.correlated = True
        self.send()
        old_id = self.engine.utterance_id
        old_end = self.engine.end_index
        self.engine._receive(self.peer, Message("index", old_id, old_id))
        self.assertEqual(["701 BEGIN"], self.events)
        self.engine._disconnect()
        self.engine._disconnect()
        self.assertEqual(["701 BEGIN", "703 STOP"], self.events)
        self.assertFalse(self.engine.speak([Part(text="offline")]))

        replacement = Peer()
        for message in (
            Message("version", 2), Message("commands", ()),
            Message("correlation", True), Message("session_ready", True),
        ):
            self.engine._receive(replacement, message)
        self.assertTrue(self.engine.ready.is_set())
        self.assertTrue(self.engine.speak([Part(text="after reconnect")]))
        self.engine._send(replacement, self.engine.commands.get_nowait())
        current = self.engine.utterance_id
        self.assertNotEqual(old_id, current)
        for message in (Message("index", old_end, old_id), Message("index", 0, old_id)):
            self.engine._receive(replacement, message)
        self.assertEqual(current, self.engine.utterance_id)
        self.assertEqual(["701 BEGIN", "703 STOP"], self.events)
        self.engine._receive(replacement, Message("index", current, current))
        self.engine._receive(replacement, Message("index", self.engine.end_index, current))
        self.assertEqual(["701 BEGIN", "703 STOP", "701 BEGIN", "702 END"], self.events)

    def test_legacy_framed_request_is_answered_like_a_json_request(self):
        for message in Decoder().feed(b"S@\x10\x00`timeSinceInput`"):
            self.engine._receive(self.peer, message)
        self.assertEqual(
            [{"type": "attribute_value", "attribute": "timeSinceInput", "value": 0}],
            self.peer.sent,
        )

    def test_no_unbounded_queue_and_no_index_reuse(self):
        self.send()
        old = self.engine.end_index
        self.assertFalse(self.engine.speak([Part(text="busy")]))
        self.engine._receive(self.peer, Message("index", old))
        self.send()
        self.assertGreater(self.engine.end_index, old)

    def test_punctuation_only_sent_after_explicit_capability(self):
        self.send()
        self.assertNotIn("orcaPunctuation", self.peer.sent[-1])
        self.engine._clear()
        self.engine._receive(self.peer, Message("text_processing", True))
        self.assertTrue(self.engine.speak([Part(text="a;b")], {"punctuation_mode": "ALL"}))
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        self.assertEqual("all", self.peer.sent[-1]["orcaPunctuation"])
        self.engine._disconnect()
        self.assertFalse(self.engine.text_processing)

    def test_key_capability_is_optional_and_reset_on_disconnect(self):
        settings = {"_kind": "key"}
        self.assertTrue(self.engine.speak([Part(text="control_delete")], settings))
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        self.assertNotIn("orcaKey", self.peer.sent[-1])
        self.engine._clear()
        self.engine._receive(self.peer, Message("key_processing", True))
        self.assertTrue(self.engine.speak([Part(text="control_delete")], settings))
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        self.assertIs(True, self.peer.sent[-1]["orcaKey"])
        self.engine._disconnect()
        self.assertFalse(self.engine.key_processing)

    def test_default_voice_requires_explicit_capability_and_resets(self):
        self.send()
        self.assertNotIn("orcaVoiceDefault", self.peer.sent[-1])
        self.engine._clear()
        self.engine._receive(self.peer, Message("voice_defaults", True))
        self.send()
        self.assertIs(True, self.peer.sent[-1]["orcaVoiceDefault"])
        self.engine._disconnect()
        self.assertFalse(self.engine.voice_defaults)

    def test_default_voice_capability_rejects_non_boolean(self):
        for value in (1, "true", None, []):
            with self.assertRaises(ProtocolError):
                Decoder().feed(
                    encode("attribute_value", attribute="orcaVoiceDefaults", value=value)
                )

    def test_voice_selection_uses_current_id_and_falls_back_to_nvda_voice(self):
        voice = Voice("native-id", "Anna", "de")
        settings = {"synthesis_voice": voice_label(voice)}
        # No selection capability or catalog yet: speak with NVDA's current voice.
        self.assertTrue(self.engine.speak([Part(text="test")], settings))
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        self.assertNotIn("orcaVoice", self.peer.sent[-1])
        self.engine._clear()
        self.engine.voice_selection = True
        self.engine.voices = (voice,)
        self.assertTrue(self.engine.speak([Part(text="test")], settings))
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        self.assertEqual("native-id", self.peer.sent[-1]["orcaVoice"])
        self.engine._clear()
        self.engine._receive(self.peer, Message("voice_defaults", True))
        # Empty catalog (remote settings disabled) or a name left from a local
        # synthesizer must not silence Orca.
        for voices, selected in (((), voice_label(voice)), ((voice,), "espeak-ng Standardstimme")):
            self.engine.voices = voices
            self.assertTrue(self.engine.speak([Part(text="test")], {"synthesis_voice": selected}))
            self.engine._send(self.peer, self.engine.commands.get_nowait())
            self.assertNotIn("orcaVoice", self.peer.sent[-1])
            self.assertIs(True, self.peer.sent[-1]["orcaVoiceDefault"])
            self.engine._clear()

    def test_voice_catalog_refreshes_on_synth_change_and_disconnect(self):
        voice = Voice("voice-id", "Name", "de")
        self.assertIsNone(self.engine.voices)
        self.engine._receive(self.peer, Message("commands", ("IndexCommand",)))
        self.assertEqual("availableVoices", self.peer.sent[-1]["attribute"])
        self.engine._receive(self.peer, Message("voices", (voice,)))
        self.assertEqual((voice,), self.engine.voices)
        self.engine._receive(self.peer, Message("commands", ("IndexCommand", "RateCommand")))
        self.assertIsNone(self.engine.voices)
        self.assertEqual("availableVoices", self.peer.sent[-1]["attribute"])
        self.engine._receive(self.peer, Message("voices", ()))
        self.assertEqual((), self.engine.voices)
        self.engine._disconnect()
        self.assertIsNone(self.engine.voices)

    def test_character_semantics_survive_synth_without_character_mode(self):
        self.engine.supported = set()
        self.engine._receive(self.peer, Message("character_processing", True))
        self.assertTrue(
            self.engine.speak([Part(text=" ")], {"_kind": "char", "_character": "true"})
        )
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        self.assertIs(True, self.peer.sent[-1]["orcaCharacter"])
        self.assertIn(" ", self.peer.sent[-1]["sequence"])
        self.engine._disconnect()
        self.assertFalse(self.engine.character_processing)

    def test_character_capability_is_strict_boolean(self):
        for value in (1, "true", [], None):
            with self.assertRaises(ProtocolError):
                Decoder().feed(
                    encode("attribute_value", attribute="orcaCharacterProcessing", value=value)
                )

    def test_key_capability_rejects_truthy_non_boolean_values(self):
        for value in (1, "true", [], None):
            with self.assertRaises(ProtocolError):
                Decoder().feed(
                    encode("attribute_value", attribute="orcaKeyProcessing", value=value)
                )

    def test_text_processing_capability_requires_boolean(self):
        for value in (1, "true", None, []):
            with self.assertRaises(ProtocolError):
                Decoder().feed(
                    encode("attribute_value", attribute="orcaTextProcessing", value=value)
                )
        self.assertEqual(
            [Message("text_processing", True)],
            Decoder().feed(encode("attribute_value", attribute="orcaTextProcessing", value=True)),
        )

    def test_prosody_scoped_to_supported_commands(self):
        self.engine.supported = {"RateCommand", "LangChangeCommand"}
        self.assertTrue(self.engine.speak([Part(text="Hallo")], {"rate": "40", "language": "de"}))
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        seq = self.peer.sent[-1]["sequence"]
        self.assertEqual(
            ["RateCommand", {"_offset": 20, "_multiplier": 1, "isDefault": False}], seq[0]
        )
        self.assertIn(["RateCommand", {"_offset": 0, "_multiplier": 1, "isDefault": True}], seq)

    def test_dispatcher_language_default_and_explicit_language_scope(self):
        self.engine.supported = {"LangChangeCommand"}
        for language in (None, "", "NULL", "de-DE"):
            with self.subTest(language=language):
                self.engine.stop()
                while not self.engine.commands.empty():
                    self.engine._send(self.peer, self.engine.commands.get_nowait())
                settings = {} if language is None else {"language": language}
                self.assertTrue(self.engine.speak([Part(text="Sprache")], settings))
                self.engine._send(self.peer, self.engine.commands.get_nowait())
                sequence = self.peer.sent[-1]["sequence"]
                commands = [
                    item for item in sequence
                    if isinstance(item, list) and item[0] == "LangChangeCommand"
                ]
                expected = [] if language != "de-DE" else [
                    ["LangChangeCommand", {"lang": "de-DE", "isDefault": False}],
                    ["LangChangeCommand", {"lang": None, "isDefault": True}],
                ]
                self.assertEqual(expected, commands)

    def test_readiness_waits_for_correlated_peer_capabilities(self):
        self.engine.ready.clear()
        self.engine._receive(self.peer, Message("version", 2))
        self.engine._receive(self.peer, Message("commands", ()))
        self.assertFalse(self.engine.ready.is_set())
        self.engine._receive(self.peer, Message("index", 0))
        self.assertEqual([], self.events)
        self.engine._receive(self.peer, Message("correlation", True))
        self.assertFalse(self.engine.ready.is_set())
        self.engine._receive(self.peer, Message("session_ready", True))
        self.assertTrue(self.engine.ready.is_set())
        with self.assertRaises(ConnectionError):
            self.engine._receive(self.peer, Message("session_ready", False))

    def test_stale_correlated_cancel_cannot_end_new_utterance(self):
        self.engine.correlated = True
        self.send()
        old = self.engine.utterance_id
        self.engine.stop()
        self.assertTrue(self.engine.speak([Part(text="new")]))
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        current = self.engine.utterance_id
        self.assertNotEqual(old, current)
        self.engine._receive(self.peer, Message("index", 0, old))
        self.engine._receive(self.peer, Message("index", 0))
        self.assertEqual(current, self.engine.utterance_id)
        self.assertEqual(["701 BEGIN", "703 STOP"], self.events)
        self.engine._receive(self.peer, Message("index", self.engine.end_index, current))
        self.assertEqual("702 END", self.events[-1])

    def test_repeated_stop_keeps_remote_cancel_pending(self):
        self.send()
        self.engine.stop()
        self.engine.stop()
        self.assertEqual(1, self.engine.commands.qsize())
        self.engine._send(self.peer, self.engine.commands.get_nowait())
        self.assertEqual("cancel", self.peer.sent[-1]["type"])
        self.assertEqual(["701 BEGIN", "703 STOP"], self.events)

    def test_capability_change_does_not_relabel_an_active_utterance(self):
        self.send()
        self.engine._receive(self.peer, Message("correlation", True))
        self.assertFalse(self.engine.active_correlated)
        self.engine._receive(self.peer, Message("index", self.engine.end_index))
        self.assertEqual(["701 BEGIN", "702 END"], self.events)

    def test_initial_false_readiness_is_polled_until_nvda_main_thread_is_ready(self):
        self.engine.ready.clear()
        self.peer.incoming.put(
            encode("protocol_version", version=2, channel="NVDA-SPEECH")
            + encode("attribute_value", attribute="speechUtteranceIds", value=True)
            + encode("attribute_value", attribute="supportedCommands", value=[])
            + encode("attribute_value", attribute="speechSessionReady", value=False)
        )
        self.engine.start()
        try:
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                count = sum(msg.get("attribute") == "speechSessionReady" for msg in self.peer.sent)
                if count >= 3:
                    break
                time.sleep(0.005)
            self.assertGreaterEqual(count, 3)
            self.assertFalse(self.engine.ready.is_set())
            self.peer.incoming.put(
                encode("attribute_value", attribute="speechSessionReady", value=True)
            )
            self.assertTrue(self.engine.ready.wait(1))
        finally:
            self.engine.close()

    def test_worker_recovers_from_silent_peer_during_active_speech(self):
        before_close = []
        original_close = self.peer.close

        def close_peer():
            before_close.extend(self.peer.sent)
            original_close()

        self.peer.close = close_peer
        replacement = Peer()
        peers = queue.Queue()
        peers.put(self.peer)
        peers.put(replacement)
        stopped = threading.Event()

        def event(value):
            self.events.append(value)
            if value == "703 STOP":
                stopped.set()

        def connect():
            try:
                return peers.get_nowait()
            except queue.Empty:
                raise ConnectionError("No further test connection") from None

        negotiation = (
            encode("protocol_version", version=2, channel="NVDA-SPEECH")
            + encode("attribute_value", attribute="speechUtteranceIds", value=True)
            + encode("attribute_value", attribute="supportedCommands", value=[])
            + encode("attribute_value", attribute="speechSessionReady", value=True)
        )
        self.peer.incoming.put(negotiation)
        replacement.incoming.put(negotiation)
        self.engine = Engine(connect, event, peer_timeout=0.3)
        self.engine.start()
        try:
            self.assertTrue(self.engine.ready.wait(2))
            self.assertTrue(self.engine.speak([Part(text="before silent peer")]))
            deadline = time.monotonic() + 2
            while not self.engine.end_index and time.monotonic() < deadline:
                time.sleep(0.005)
            old_id = self.engine.utterance_id
            self.assertIsNotNone(old_id)
            self.peer.incoming.put(encode("index", index=old_id, utterance=old_id))
            self.assertTrue(stopped.wait(2))
            self.assertEqual(["701 BEGIN", "703 STOP"], self.events)
            deadline = time.monotonic() + 2
            while not self.peer.closed and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertTrue(self.peer.closed)
            self.assertIn({"type": "cancel", "utterance": old_id}, before_close)
            self.assertTrue(self.engine.ready.wait(2))
            self.assertTrue(self.engine.speak([Part(text="after silent peer")]))
            deadline = time.monotonic() + 2
            while not self.engine.end_index and time.monotonic() < deadline:
                time.sleep(0.005)
            current = self.engine.utterance_id
            self.assertIsNotNone(current)
            self.assertNotEqual(old_id, current)
            replacement.incoming.put(
                encode("index", index=0, utterance=old_id)
                + encode("index", index=current, utterance=current)
                + encode("index", index=self.engine.end_index, utterance=current)
            )
            deadline = time.monotonic() + 2
            while "702 END" not in self.events and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual(["701 BEGIN", "703 STOP", "701 BEGIN", "702 END"], self.events)
        finally:
            self.engine.close()
        self.assertFalse(self.engine.thread.is_alive())

    def test_worker_peer_timeout_does_not_fake_speech_success(self):
        self.engine.ready.clear()
        self.engine.peer_timeout = 0.03
        self.peer.incoming.put(
            encode("protocol_version", version=2, channel="NVDA-SPEECH")
            + encode("attribute_value", attribute="speechUtteranceIds", value=True)
            + encode("attribute_value", attribute="supportedCommands", value=[])
            + encode("attribute_value", attribute="speechSessionReady", value=True)
        )
        self.engine.start()
        self.assertTrue(self.engine.ready.wait(1))
        self.assertTrue(self.engine.speak([Part(text="timeout")]))
        deadline = time.monotonic() + 1
        while not self.events and time.monotonic() < deadline:
            time.sleep(0.005)
        self.engine.close()
        self.assertEqual(["701 BEGIN", "703 STOP"], self.events)
        self.assertNotIn("702 END", self.events)
        speech = next(msg for msg in self.peer.sent if msg["type"] == "speak")
        cancels = [msg for msg in self.peer.sent if msg["type"] == "cancel"]
        self.assertTrue(cancels)
        self.assertTrue(all(msg.get("utterance") == speech["utterance"] for msg in cancels))


class SocketPeer:
    """Socket-backed channel like XrdpChannel: exposes fileno() for the worker's select()."""

    def __init__(self):
        self.sock, self.remote = socket.socketpair()
        self.remote.settimeout(2)
        self.buffer = b""

    def fileno(self):
        return self.sock.fileno()

    def read(self, timeout):
        self.sock.settimeout(timeout)
        try:
            data = self.sock.recv(65536)
        except TimeoutError:
            return None
        if not data:
            raise ConnectionError
        return data

    def write(self, data):
        self.sock.settimeout(1)
        self.sock.sendall(data)

    def close(self):
        self.sock.close()

    def next(self, kinds):
        while True:
            while b"\n" in self.buffer:
                line, _, self.buffer = self.buffer.partition(b"\n")
                message = json.loads(line)
                if message["type"] in kinds:
                    return message
            self.buffer += self.remote.recv(65536)


class WakeTests(unittest.TestCase):
    def test_queued_commands_wake_the_worker_and_are_drained_in_order(self):
        peer = SocketPeer()
        self.addCleanup(peer.remote.close)
        # A pass that long can only send in time when speak()/stop() wake the worker.
        with patch("orca_remote.engine.TICK", 1.5):
            engine = Engine(lambda: peer, lambda _event: None, peer_timeout=3600)
            engine.start()
            try:
                peer.remote.sendall(
                    b"\x11"
                    + encode("protocol_version", version=2, channel="NVDA-SPEECH")
                    + encode("attribute_value", attribute="supportedCommands", value=[])
                    + encode("attribute_value", attribute="speechUtteranceIds", value=True)
                    + encode("attribute_value", attribute="speechSessionReady", value=True)
                )
                self.assertTrue(engine.ready.wait(1))
                started = time.monotonic()
                self.assertTrue(engine.speak([Part(text="one")]))
                first = peer.next(("speak", "cancel"))
                engine.stop()
                self.assertTrue(engine.speak([Part(text="two")]))
                cancel = peer.next(("speak", "cancel"))
                second = peer.next(("speak", "cancel"))
                elapsed = time.monotonic() - started
            finally:
                engine.stopping.set()
                peer.remote.sendall(encode("index", index=0, utterance=engine.utterance_id))
                engine.close()
        self.assertEqual("speak", first["type"])
        self.assertEqual({"type": "cancel", "utterance": first["utterance"]}, cancel)
        self.assertEqual("two", second["sequence"][1])
        self.assertLess(elapsed, 1)
        self.assertFalse(engine.thread.is_alive())
        self.assertIsNone(engine.wake_r)
        self.assertIsNone(engine.wake_w)

    def test_wake_never_blocks_the_caller_and_is_harmless_after_shutdown(self):
        engine = Engine(Peer, lambda _event: None)
        engine.wake_r, engine.wake_w = socket.socketpair()
        engine.wake_w.setblocking(False)
        started = time.monotonic()
        for _ in range(100000):
            engine._wake()
        self.assertLess(time.monotonic() - started, 2)
        engine.wake_r.close()
        engine.wake_w.close()
        engine._wake()


class ModuleTests(unittest.TestCase):
    def test_pending_terminals_follow_acceptance_on_module_stdout(self):
        class WaitingEngine(Engine):
            def start(self):
                self.ready.set()

            def close(self):
                pass

        output = io.StringIO()
        Module(
            io.StringIO("INIT\nSPEAK\nerste\n.\nPAUSE\nSPEAK\nzweite\n.\nSTOP\nQUIT\n"),
            output,
            lambda event: WaitingEngine(Peer, event),
        ).run()
        lifecycle = [
            line for line in output.getvalue().splitlines()
            if line.startswith(("200 ", "701 ", "702 ", "703 ", "704 "))
        ]
        self.assertEqual([
            "200 OK SPEAKING", "701 BEGIN", "704 PAUSE",
            "200 OK SPEAKING", "701 BEGIN", "703 STOP",
        ], lifecycle)

    def test_server_audio_probe_is_rejected_then_module_output_accepted(self):
        class TestEngine(Engine):
            def start(self):
                pass

            def close(self):
                pass

        output = io.StringIO()
        Module(
            io.StringIO(
                "INIT\nAUDIO\naudio_output_method=server\n.\n"
                "AUDIO\naudio_output_method=pulse\n.\nQUIT\n"
            ),
            output,
            lambda event: TestEngine(Peer, event),
        ).run()
        lines = output.getvalue().splitlines()
        self.assertEqual(2, lines.count("207 OK RECEIVING AUDIO SETTINGS"))
        self.assertEqual(1, lines.count("300 SERVER AUDIO NOT SUPPORTED"))
        self.assertEqual(1, lines.count("203 OK SETTINGS RECEIVED"))
        self.assertLess(
            lines.index("300 SERVER AUDIO NOT SUPPORTED"), lines.index("203 OK SETTINGS RECEIVED")
        )
        self.assertEqual("210 OK QUIT", lines[-1])

    def test_list_voices_exposes_only_negotiated_selection(self):
        voice = Voice("native-id", "Anna", "de")
        for supported in (False, True):

            class CatalogEngine(Engine):
                def start(self, enabled=supported):
                    self.voice_selection = enabled
                    self.voices = (voice,)

                def close(self):
                    pass

            output = io.StringIO()
            Module(
                io.StringIO("INIT\nLIST VOICES\nQUIT\n"),
                output,
                lambda event: CatalogEngine(Peer, event),
            ).run()
            if supported:
                self.assertIn("200-" + voice_label(voice) + "\tde\tnone", output.getvalue())
            else:
                self.assertIn("200-NVDA\tnone\tdefault", output.getvalue())
                self.assertNotIn(voice_label(voice), output.getvalue())

    def test_initialization_dot_stuffing_and_shutdown(self):
        captured = []

        class TestEngine(Engine):
            def start(self):
                self.ready.set()

            def close(self):
                pass

            def speak(self, parts, settings=None):
                captured.extend(parts)
                return True

        source = io.StringIO(
            "INIT\nSET\nrate=0\n.\nSPEAK\n..hello\n.\nCHAR\n<\n.\nKEY\n&\n.\nSTOP\nQUIT\n"
        )
        output = io.StringIO()
        Module(source, output, lambda event: TestEngine(Peer, event)).run()
        self.assertEqual([Part(text=".hello"), Part(text="<"), Part(text="&")], captured)
        self.assertIn("200 OK SPEAKING", output.getvalue())
        self.assertIn("210 OK QUIT", output.getvalue())

    def test_single_character_keys_do_not_use_normal_punctuation_filter(self):
        captured = []

        class TestEngine(Engine):
            def start(self):
                self.ready.set()

            def close(self):
                pass

            def speak(self, parts, settings=None):
                captured.append((parts, settings))
                return True

        source = io.StringIO(
            "INIT\nSET\npunctuation_mode=none\n.\nKEY\nspace\n.\nKEY\n;\n.\nKEY\nReturn\n.\nQUIT\n"
        )
        Module(source, io.StringIO(), lambda event: TestEngine(Peer, event)).run()
        self.assertEqual([Part(text="space")], captured[0][0])
        self.assertEqual("key", captured[0][1]["_kind"])
        self.assertEqual("true", captured[1][1]["_character"])
        self.assertNotIn("_character", captured[2][1])
        self.assertEqual("none", captured[2][1]["punctuation_mode"])

    def test_invalid_and_oversized_input_terminate_boundedly(self):
        result = subprocess.run(
            [sys.executable, "-m", "orca_remote.module"],
            input="INIT\nSPEAK\n" + "a" * 70000 + "\n.\n",
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        self.assertEqual(0, result.returncode)
        self.assertNotIn("200 OK SPEAKING", result.stdout)
        self.assertNotIn("a" * 100, result.stderr)


if __name__ == "__main__":
    unittest.main()


class ProtocolOutputTests(unittest.TestCase):
    def test_native_stdout_diagnostics_cannot_corrupt_module_replies(self):
        code = """
import os
from orca_remote.module import protocol_output
with protocol_output() as output:
    os.write(1, b"native reconnect diagnostic\\n")
    output.write("200 OK SPEAKING\\n")
"""
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True,
            timeout=5, check=True,
        )
        self.assertEqual("200 OK SPEAKING\n", result.stdout)
        self.assertEqual("native reconnect diagnostic\n", result.stderr)
