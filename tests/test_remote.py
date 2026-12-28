from __future__ import annotations

import contextlib
import io
import json
import queue
import socket
import subprocess
import sys
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

from orca_remote.engine import Engine
from orca_remote.host_speech import request
from orca_remote.module import Module
from orca_remote.runtime import GlobalValues
from orca_remote.speech_messages import Output, Voice, encode_message, parse_host_message
from orca_remote.utterance import Part, parse
from orca_remote.wire import (
    PROTOCOL_VERSION,
    SPEECH_CHANNEL,
    ProtocolError,
    VersionMismatch,
    encode,
    parse_hello,
    software,
)

HELLO = encode(
    "protocol_version", version=PROTOCOL_VERSION, channel=SPEECH_CHANNEL, software="NVDA test 1"
)
OUTPUT = encode("output", languages=["de"], voices=[], features=[])
ANNA = Voice("native-id", "Anna", "de-DE")
TOM = Voice("tom-id", "Tom", "en-US")
VOICES = Output(("de-DE", "en-US"), (ANNA, TOM), frozenset())


def wanted(text="Hallo", command="SPEAK", settings=None, output=VOICES, reference=None):
    parts = parse(text) if command == "SPEAK" else [Part(text=text)]
    return request(command, parts, settings or {}, output, reference or GlobalValues())


def wait(condition, seconds=2.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.005)
    return condition()


class HelloTests(unittest.TestCase):
    def test_version_mismatch_names_both_versions_and_software(self):
        with self.assertRaises(VersionMismatch) as caught:
            parse_hello(
                {"type": "protocol_version", "version": 3, "software": "rdAccess 2.0"},
                SPEECH_CHANNEL,
            )
        text = str(caught.exception)
        self.assertIsInstance(caught.exception, ProtocolError)
        self.assertIn("rdAccess 2.0", text)
        self.assertIn("protocol 3", text)
        self.assertIn("expects 4", text)
        self.assertIn(software(), text)

    def test_invalid_software_is_rejected(self):
        hello = {"type": "protocol_version", "version": 4, "channel": SPEECH_CHANNEL}
        for name in ("", "x" * 129, "a\nb", 3):
            with self.subTest(name=name), self.assertRaises(ProtocolError):
                parse_hello({**hello, "software": name}, SPEECH_CHANNEL)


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

    def test_literal(self):
        self.assertEqual([Part(text="2 < 3")], parse("2 < 3"))


class RequestTests(unittest.TestCase):
    """What becomes of Speech Dispatcher's settings."""

    def message(self, *args, **kwargs):
        return wanted(*args, **kwargs).message

    def test_marks_are_numbered_after_the_first_one_of_the_module(self):
        result = wanted('<speak>Hallo <mark name="a"/>Welt<mark name="b"/></speak>')
        self.assertEqual(((2, "a"), (3, "b")), result.marks)
        self.assertEqual([1, 2, 3], [p.number for p in result.message.parts if hasattr(p, "number")])

    def test_values_are_offsets_to_the_saved_global_ones(self):
        settings = {"rate": "14", "pitch": "0", "pitch_range": "-20", "volume": "100"}
        by = self.message(settings=settings, reference=GlobalValues(rate=-6)).by
        self.assertEqual((10, 0, -10, 0), (by.rate, by.pitch, by.range, by.volume))

    def test_without_a_file_the_defaults_of_speech_dispatcher_are_the_measure(self):
        by = self.message(settings={"rate": "-6", "volume": "60"}).by
        self.assertEqual((-3, -20), (by.rate, by.volume))

    def test_language_code_is_given_with_a_hyphen_or_not_at_all(self):
        for language, expected in (
            ("de_DE", "de-DE"),
            ("en", "en"),
            ("NULL", None),
            ("", None),
            ("de;x", None),
        ):
            with self.subTest(language=language):
                self.assertEqual(expected, self.message(settings={"language": language}).language)

    def test_voice_is_named_only_for_text_in_its_language(self):
        for voice, language, expected in (
            ("Tom", "en", "tom-id"),
            ("Tom", "en-GB", "tom-id"),
            ("Tom", "de", None),
            ("Tom", "NULL", None),
            ("Standardstimme", "de", None),
            ("espeak-ng default voice", "de", None),
            ("NULL", "de", None),
        ):
            with self.subTest(voice=voice, language=language):
                settings = {"synthesis_voice": voice, "language": language}
                self.assertEqual(expected, self.message(settings=settings).voice)

    def test_punctuation_and_capitals(self):
        message = self.message(settings={"punctuation_mode": "most", "cap_let_recogn": "spell"})
        self.assertEqual(("most", "spell"), (message.punctuation, message.capitals))
        message = self.message(settings={"cap_let_recogn": "none"})
        self.assertEqual(("none", None), (message.punctuation, message.capitals))

    def test_character_and_key(self):
        for command, kind in (("CHAR", "character"), ("KEY", "key")):
            message = self.message(" ", command)
            self.assertEqual((kind, 1), (message.kind, len(message.parts)))
        for text in ("a\nb", "", "x" * 129):
            with self.subTest(text=text), self.assertRaises(ProtocolError):
                wanted(text, "KEY")

    def test_control_characters_in_a_text_become_spaces(self):
        (_mark, text) = self.message("a\x07b\tc\nd\x85").parts
        self.assertEqual("a b\tc\nd ", text.text)

    def test_long_text_is_divided_after_a_space(self):
        text = "Wörter " * 20000
        request = wanted(f'<speak>{text}<mark name="a"/>Ende</speak>', settings={"rate": "20"})
        messages = [request.message, *request.rest]
        texts = [[p.text for p in m.parts if hasattr(p, "text")] for m in messages]
        self.assertEqual(text + "Ende", "".join("".join(message) for message in texts))
        self.assertTrue(all(message[0].endswith("Wörter ") for message in texts))
        self.assertEqual({10}, {m.by.rate for m in messages})
        for message in messages:
            parse_host_message(json.loads(encode_message(replace(message, utterance=1))))

    def test_text_without_spaces_and_many_marks_are_divided_too(self):
        for text in ("ü" * 100000, '<mark name="a"/>x' * 5000):
            with self.subTest(text=text[:20]):
                request = wanted(f"<speak>{text}</speak>")
                self.assertTrue(request.rest)
                for message in (request.message, *request.rest):
                    parse_host_message(json.loads(encode_message(replace(message, utterance=1))))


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
    """The worker thread; the course of an utterance is in test_speech_lifecycle.py."""

    def setUp(self):
        self.peer = Peer()
        self.events = []
        self.engine = Engine(lambda: self.peer, self.events.append)

    def types(self, kind):
        return [message for message in self.peer.sent if message["type"] == kind]

    def test_hello_is_sent_on_xon_and_readiness_waits_for_the_output(self):
        self.engine.start()
        try:
            self.peer.incoming.put(b"\x11")
            self.assertTrue(wait(lambda: self.peer.sent))
            self.assertEqual(
                {
                    "type": "protocol_version",
                    "version": PROTOCOL_VERSION,
                    "channel": SPEECH_CHANNEL,
                    "software": software(),
                },
                self.peer.sent[0],
            )
            self.peer.incoming.put(HELLO)
            time.sleep(0.05)
            self.assertFalse(self.engine.ready.is_set())
            self.assertIsNone(self.engine.speak(wanted()))
            self.assertEqual([], self.types("ping"))
            self.peer.incoming.put(OUTPUT)
            self.assertTrue(self.engine.ready.wait(1))
            self.assertTrue(wait(lambda: self.types("ping")))
        finally:
            self.engine.close()

    def test_a_client_that_never_offers_speech_is_given_up(self):
        self.engine = Engine(lambda: self.peer, self.events.append, handshake_timeout=0.1)
        self.peer.incoming.put(HELLO)
        self.engine.start()
        try:
            self.assertTrue(wait(lambda: self.peer.closed))
        finally:
            self.engine.close()

    def test_one_open_utterance_and_ascending_numbers(self):
        self.engine.ready.set()
        self.assertEqual(1, self.engine.speak(wanted()))
        self.assertIsNone(self.engine.speak(wanted("busy")))
        self.engine.stop()
        self.assertEqual(2, self.engine.speak(wanted()))
        self.engine._disconnect()
        self.engine.ready.set()
        self.assertEqual(3, self.engine.speak(wanted()))

    def test_stop_drops_speech_that_was_not_sent_yet(self):
        self.engine.ready.set()
        self.engine.speak(wanted("old"))
        self.engine.stop()
        self.engine.stop()
        self.engine._send(self.peer)
        self.assertEqual([{"type": "cancel"}], self.peer.sent)
        self.assertEqual(["701 BEGIN", "703 STOP"], self.events)

    def test_every_output_gets_another_number(self):
        published = []
        self.engine = Engine(
            lambda: self.peer, self.events.append, status=lambda *state: published.append(state)
        )
        self.peer.incoming.put(HELLO + OUTPUT)
        self.engine.start()
        try:
            self.assertTrue(self.engine.ready.wait(1))
            first = self.engine.output_number
            self.assertTrue(wait(lambda: (True, first) in published))
            self.peer.incoming.put(encode("output", languages=["en"], voices=[], features=[]))
            self.assertTrue(wait(lambda: self.engine.output.languages == ("en",)))
            self.assertNotEqual(first, self.engine.output_number)
        finally:
            self.engine.close()

    def test_worker_recovers_from_silent_peer_during_active_speech(self):
        replacement = Peer()
        peers = queue.Queue()
        peers.put(self.peer)
        peers.put(replacement)

        def connect():
            try:
                return peers.get_nowait()
            except queue.Empty:
                raise ConnectionError("No further test connection") from None

        self.peer.incoming.put(HELLO + OUTPUT)
        replacement.incoming.put(HELLO + OUTPUT)
        self.engine = Engine(connect, self.events.append, peer_timeout=0.3)
        self.engine.start()
        try:
            self.assertTrue(self.engine.ready.wait(2))
            self.assertEqual(1, self.engine.speak(wanted("before silent peer")))
            self.assertTrue(wait(lambda: self.types("speak")))
            self.peer.incoming.put(encode("progress", utterance=1, mark=1))
            self.assertTrue(wait(lambda: self.peer.closed))
            self.assertEqual(["701 BEGIN", "703 STOP"], self.events)
            self.assertEqual({"type": "cancel"}, self.peer.sent[-1])
            self.assertTrue(self.engine.ready.wait(2))
            self.assertEqual(2, self.engine.speak(wanted("after silent peer")))
            replacement.incoming.put(
                encode("done", utterance=1, reason="cancelled")
                + encode("done", utterance=2, reason="end")
            )
            self.assertTrue(wait(lambda: "702 END" in self.events))
            self.assertEqual(["701 BEGIN", "703 STOP", "701 BEGIN", "702 END"], self.events)
        finally:
            self.engine.close()
        self.assertFalse(self.engine.thread.is_alive())

    def test_worker_refuses_another_version_and_names_both(self):
        error = io.StringIO()
        self.peer.incoming.put(
            encode("protocol_version", version=3, channel=SPEECH_CHANNEL, software="rdAccess 2.0")
            + OUTPUT
        )
        with contextlib.redirect_stderr(error):
            self.engine.start()
            try:
                self.assertTrue(wait(lambda: self.peer.closed))
            finally:
                self.engine.close()
        self.assertFalse(self.engine.ready.is_set())
        self.assertIn("rdAccess 2.0", error.getvalue())
        self.assertIn("protocol 3", error.getvalue())
        self.assertIn("expects 4", error.getvalue())

    def test_worker_rejects_messages_before_the_hello(self):
        self.peer.incoming.put(OUTPUT)
        with contextlib.redirect_stderr(io.StringIO()):
            self.engine.start()
            try:
                self.assertTrue(wait(lambda: self.peer.closed))
            finally:
                self.engine.close()
        self.assertFalse(self.engine.ready.is_set())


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
                peer.remote.sendall(b"\x11" + HELLO + OUTPUT)
                self.assertTrue(engine.ready.wait(1))
                started = time.monotonic()
                engine.speak(wanted("one"))
                first = peer.next(("speak", "cancel"))
                engine.stop()
                engine.speak(wanted("two"))
                cancel = peer.next(("speak", "cancel"))
                second = peer.next(("speak", "cancel"))
                elapsed = time.monotonic() - started
            finally:
                engine.stopping.set()
                peer.remote.sendall(encode("done", utterance=2, reason="cancelled"))
                engine.close()
        self.assertEqual("speak", first["type"])
        self.assertEqual({"type": "cancel"}, cancel)
        self.assertEqual({"text": "two"}, second["parts"][1])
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


class StillEngine(Engine):
    """Accepts requests without a connection."""

    def start(self):
        self.output = VOICES
        self.ready.set()

    def close(self):
        pass


def run_module(text, engine=StillEngine, reference=lambda: None):
    output = io.StringIO()
    engines = []

    def factory(event):
        engines.append(engine(Peer, event))
        return engines[0]

    Module(io.StringIO(text), output, factory, reference).run()
    return output.getvalue().splitlines(), engines[0]


class ModuleTests(unittest.TestCase):
    def test_pending_terminals_follow_acceptance_on_module_stdout(self):
        lines, _engine = run_module(
            "INIT\nSPEAK\nerste\n.\nPAUSE\nSPEAK\nzweite\n.\nSTOP\nQUIT\n"
        )
        self.assertEqual(
            [
                "200 OK SPEAKING",
                "701 BEGIN",
                "704 PAUSE",
                "200 OK SPEAKING",
                "701 BEGIN",
                "703 STOP",
            ],
            [line for line in lines if line.startswith(("200 ", "701 ", "702 ", "703 ", "704 "))],
        )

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

    def test_voices_of_the_client_are_listed(self):
        lines, _engine = run_module("INIT\nLIST VOICES\nQUIT\n")
        self.assertIn("200-Anna\tde-DE\tnone", lines)

    def test_settings_and_dot_stuffing_reach_the_message(self):
        sent = []

        class CapturingEngine(StillEngine):
            def speak(self, request):
                sent.append(request.message)
                return 1

        lines, _engine = run_module(
            "INIT\nSET\nrate=14\npunctuation_mode=some\n.\n"
            "SPEAK\n..hello\n.\nCHAR\n<\n.\nCHAR\nspace\n.\nKEY\n&\n.\nKEY\nspace\n.\nSTOP\nQUIT\n",
            CapturingEngine,
            lambda: GlobalValues(rate=-6),
        )
        self.assertEqual([".hello", "<", " ", "&", "space"], [m.parts[-1].text for m in sent])
        self.assertEqual([None, "character", "character", "key", "key"], [m.kind for m in sent])
        self.assertEqual({(10, "some")}, {(m.by.rate, m.punctuation) for m in sent})
        self.assertEqual("210 OK QUIT", lines[-1])

    def test_text_that_cannot_be_sent_is_refused(self):
        lines, _engine = run_module("INIT\nSPEAK\n<speak>broken\n.\nKEY\na\nb\n.\nQUIT\n")
        self.assertEqual(2, lines.count("301 UNSUPPORTED MESSAGE"))

    def test_without_a_client_speech_is_refused(self):
        class NoClient(StillEngine):
            def start(self):
                pass

        lines, _engine = run_module("INIT\nSPEAK\ntext\n.\nQUIT\n", NoClient)
        self.assertIn("301 REMOTE UNAVAILABLE", lines)

    def test_each_utterance_gets_a_line_without_text_at_a_high_log_level(self):
        for level, expected in ((3, 0), (4, 1)):
            error = io.StringIO()
            with contextlib.redirect_stderr(error):
                run_module(
                    f"INIT\nLOGLEVEL\nlog_level={level}\n.\nSET\nrate=14\nlanguage=de\n.\n"
                    "SPEAK\nsecret\n.\nQUIT\n"
                )
            lines = error.getvalue().splitlines()
            self.assertEqual(expected, len(lines))
            self.assertNotIn("secret", error.getvalue())
        self.assertIn("utterance 1: lang de, voice default, rate 57-50=+7", lines[0])

    def test_a_long_line_does_not_end_the_module(self):
        lines, engine = run_module("INIT\nSPEAK\n" + "Wort " * 30000 + "\n.\nSTOP\nQUIT\n")
        self.assertIn("200 OK SPEAKING", lines)
        self.assertEqual(1, engine.last_utterance)
        self.assertEqual("210 OK QUIT", lines[-1])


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
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        self.assertEqual("200 OK SPEAKING\n", result.stdout)
        self.assertEqual("native reconnect diagnostic\n", result.stderr)


if __name__ == "__main__":
    unittest.main()
