from __future__ import annotations

import json
import queue
import socket
import threading
import time
import unittest

from orca_remote.client_protocol import EMPTY_GESTURE_MAP, BrailleClient, SpeechClient
from orca_remote.engine import Engine
from orca_remote.host_speech import request as speech_request
from orca_remote.runtime import GlobalValues
from orca_remote.utterance import Part
from orca_remote.wire import ProtocolError, VersionMismatch, encode
from tests.test_speech_lifecycle import Synthesizer


def server_hello(channel: str = "NVDA-SPEECH", version: int = 4) -> bytes:
    return encode(
        "protocol_version", version=version, channel=channel, software="rdAccess 2.0.5-orca.24"
    )


class Wire:
    def __init__(self) -> None:
        self.frames: list[dict[str, object]] = []

    def __call__(self, data: bytes) -> None:
        for line in data.splitlines():
            self.frames.append(json.loads(line))

    def values(self) -> dict[str, object]:
        return {
            str(f["attribute"]): f["value"] for f in self.frames if f["type"] == "attribute_value"
        }


def request(attribute: str) -> bytes:
    return encode("attribute_request", attribute=attribute)


SPEAK = encode("speak", utterance=1, parts=[{"text": "x"}])


class SpeechClientTests(unittest.TestCase):
    """The connection; the course of an utterance is in test_speech_lifecycle.py."""

    def setUp(self) -> None:
        self.wire = Wire()
        self.synthesizer = Synthesizer()
        self.client = SpeechClient(self.wire, self.synthesizer)

    def test_start_sends_the_hello_and_the_output_follows_the_one_of_the_host(self):
        self.client.start()
        (hello,) = self.wire.frames
        self.assertEqual(
            {"type": "protocol_version", "version": 4, "channel": "NVDA-SPEECH"},
            {key: hello[key] for key in ("type", "version", "channel")},
        )
        self.assertRegex(str(hello["software"]), r"^Orca Remote \d")
        self.client.feed(server_hello())
        self.assertEqual("output", self.wire.frames[1]["type"])

    def test_other_version_is_refused_naming_both_sides(self):
        for version, newer in ((3, False), (5, True)):
            client = SpeechClient(self.wire, self.synthesizer)
            with self.assertRaises(VersionMismatch) as caught:
                client.feed(server_hello(version=version) + SPEAK)
            message = str(caught.exception)
            self.assertIn("rdAccess 2.0.5-orca.24", message)
            self.assertIn(f"protocol {version}", message)
            self.assertIn("expects 4", message)
            self.assertIn("Orca Remote", message)
            self.assertEqual(newer, caught.exception.peer_is_newer)
        self.assertEqual([], self.wire.frames)
        self.assertEqual([], self.synthesizer.orders)

    def test_nothing_is_accepted_before_the_hello(self):
        for first in (SPEAK, server_hello(channel="NVDA-BRAILLE"), b"S@\x01\x00x"):
            with self.subTest(first=first[:30]):
                client = SpeechClient(self.wire, self.synthesizer)
                with self.assertRaises(ProtocolError):
                    client.feed(first)
        self.assertEqual([], self.synthesizer.orders)

    def test_flow_control_from_server_is_a_protocol_error(self):
        self.client.feed(server_hello())
        with self.assertRaises(ProtocolError):
            self.client.feed(b"\x11")

    def test_tone_and_sound_have_no_effect(self):
        self.client.feed(server_hello())
        self.wire.frames.clear()
        self.client.feed(encode("tone", hz=440, ms=50, left=50, right=50))
        self.client.feed(encode("sound", name="focusMode"))
        self.assertEqual([], self.wire.frames)

    def test_a_channel_that_fails_in_a_callback_ends_with_the_next_ping(self):
        def send(data: bytes) -> None:
            if b"done" in data:
                raise BrokenPipeError

        client = SpeechClient(send, self.synthesizer)
        client.feed(server_hello() + SPEAK)
        self.synthesizer.event({"text": "x", "event": "end"})
        with self.assertRaises(ConnectionError):
            client.feed(encode("ping"))

    def test_log_has_one_line_for_each_utterance_without_its_text(self):
        lines: list[str] = []
        client = SpeechClient(self.wire, self.synthesizer, lines.append)
        client.feed(server_hello())
        client.feed(encode("speak", utterance=1, lang="fr", by={"rate": 5}, parts=[{"text": "secret"}]))
        self.synthesizer.event({"text": "secret", "event": "end"})
        client.feed(encode("speak", utterance=2, parts=[{"text": "secret"}]) + encode("cancel"))
        self.assertEqual(2, len(lines))
        self.assertIn("utterance 1: lang fr: de, voice default, rate 50+5=55", lines[0])
        self.assertTrue(lines[0].endswith("; spoken"), lines[0])
        self.assertTrue(lines[1].endswith("; cancelled by the host"), lines[1])
        self.assertNotIn("secret", "".join(lines))


class FakeDisplay:
    def __init__(self, columns: int = 40, rows: int = 1) -> None:
        self.dimensions = (columns, rows)
        self.frames: list[list[int]] = []
        self.keys: queue.Queue[tuple[str, int] | None] = queue.Queue()
        self.closed = threading.Event()

    def size(self) -> tuple[int, int]:
        return self.dimensions

    def write(self, cells):  # type: ignore[no-untyped-def]
        self.frames.append(list(cells))

    def read_action(self, timeout: float) -> tuple[str, int] | None:
        try:
            return self.keys.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        self.closed.set()


class BrailleClientTests(unittest.TestCase):
    def test_client_state_follows_the_server_hello_unrequested(self):
        wire = Wire()
        BrailleClient(wire, FakeDisplay(40)).feed(server_hello("NVDA-BRAILLE"))
        self.assertEqual(
            {
                "supportedSettings": [],
                "displayDimensions": [40, 1],
                "gestureMap": EMPTY_GESTURE_MAP,
            },
            wire.values(),
        )

    def test_server_state_values_are_accepted_and_others_refused(self):
        client = BrailleClient(Wire(), FakeDisplay(40))
        client.feed(server_hello("NVDA-BRAILLE"))
        for attribute, value in (
            ("timeSinceInput", 250),
            ("capsLockToggle", None),
            ("capsLockToggle", True),
            ("brailleInputForms", ["action", "gesture"]),
        ):
            client.feed(encode("attribute_value", attribute=attribute, value=value))
        for message in (
            encode("attribute_value", attribute="timeSinceInput", value=-1),
            encode("attribute_value", attribute="capsLockToggle", value="yes"),
            encode("attribute_value", attribute="brailleInputForms", value=[1]),
            encode("attribute_value", attribute="setting_dotFirmness", value=1),
            encode("attribute_value", attribute="capsLockToggle"),
            encode("attribute_value", attribute="capsLockToggle", value=None, more=1),
            encode("attribute_request", attribute="gestureMap", more=1),
            encode("display", cells=[0] * 40, more=1),
            encode("display"),
            encode("attribute_value", attribute="nvdaVersion", value="x"),
            encode("attribute_value", attribute=None, value="x"),
            encode("speak", utterance=1, parts=[{"text": "x"}]),
        ):
            with self.subTest(message=message), self.assertRaises(ProtocolError):
                client.feed(message)

    def test_dimensions_empty_gesture_map_cells_and_actions(self):
        wire = Wire()
        display = FakeDisplay(40)
        client = BrailleClient(wire, display)
        client.start()
        self.assertEqual("NVDA-BRAILLE", wire.frames[0]["channel"])
        client.feed(server_hello("NVDA-BRAILLE"))
        for name in ("displayDimensions", "gestureMap", "supportedSettings"):
            client.feed(request(name))
        self.assertEqual(
            {
                "displayDimensions": [40, 1],
                "gestureMap": EMPTY_GESTURE_MAP,
                "supportedSettings": [],
            },
            wire.values(),
        )
        for retired in ("numCells", "orcaBrailleDimensions", "orcaBrailleInput"):
            with self.subTest(retired=retired), self.assertRaises(ProtocolError):
                client.feed(request(retired))
        client.feed(
            encode("attribute_value", attribute="brailleInputForms", value=["action", "gesture"])
        )
        client.feed(encode("display", cells=[0x01] * 40))
        client.feed(encode("display", cells=[0x01] * 80))  # old size: dropped
        self.assertEqual([[0x01] * 40], display.frames)
        for cells in ([256] * 40, [True] * 40, "x"):
            with self.assertRaises(ProtocolError):
                client.feed(encode("display", cells=cells))
        client.action("route", 5)
        client.action("pan_left")
        client.action("dots", 0x1B)
        client.action("dots", 0)
        client.action("key", 3)
        self.assertEqual(
            [
                {"type": "braille_input", "action": "route", "argument": 5},
                {"type": "braille_input", "action": "pan_left", "argument": 0},
                {"type": "braille_input", "action": "dots", "argument": 0x1B},
                {"type": "braille_input", "action": "dots", "argument": 0},
                {"type": "braille_input", "action": "key", "argument": 3},
            ],
            wire.frames[-5:],
        )
        for action, argument in (
            ("route", 40),
            ("dots", 256),
            ("key", 2),
            ("pan_left", 1),
            ("kb:alt+f4", 0),
        ):
            with self.subTest(action=action), self.assertRaises(ValueError):
                client.action(action, argument)

    def test_display_keys_become_actions_and_closing_releases_the_display(self):
        wire = Wire()
        display = FakeDisplay(40)
        client = BrailleClient(wire, display)
        client.start()
        client.feed(server_hello("NVDA-BRAILLE"))
        display.keys.put(("route", 7))
        display.keys.put(("pan_right", 0))

        def inputs() -> list[tuple[object, object]]:
            frames = list(wire.frames)
            return [(f["action"], f["argument"]) for f in frames if f["type"] == "braille_input"]

        deadline = time.monotonic() + 5
        while len(inputs()) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        client.close()
        self.assertTrue(display.closed.wait(5))
        self.assertEqual([("route", 7), ("pan_right", 0)], inputs())

    def test_no_display(self):
        wire = Wire()
        client = BrailleClient(wire, FakeDisplay(0, 0))
        client.feed(server_hello("NVDA-BRAILLE"))
        client.feed(request("displayDimensions"))
        client.feed(encode("display", cells=[]))
        self.assertEqual([0, 0], wire.values()["displayDimensions"])


class SocketChannel:
    """The Linux server role's Channel over one end of a socket pair."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock

    def read(self, timeout: float) -> bytes | None:
        self.sock.settimeout(timeout)
        try:
            data = self.sock.recv(65536)
        except TimeoutError:
            return None
        if not data:
            raise ConnectionError("closed")
        return data

    def fileno(self) -> int:
        return self.sock.fileno()

    def write(self, data: bytes) -> None:
        self.sock.sendall(data)

    def close(self) -> None:
        self.sock.close()


class OrcaToOrcaTests(unittest.TestCase):
    """The existing server role (Speech Dispatcher module) against the client role."""

    def test_server_engine_negotiates_and_speaks_through_the_client(self):
        server_end, client_end = socket.socketpair()
        events: list[str] = []
        engine = Engine(lambda: SocketChannel(server_end), events.append, peer_timeout=3600)
        synthesizer = Synthesizer()
        client = SpeechClient(client_end.sendall, synthesizer)
        # The FreeRDP add-in reports the local client with XON, like rd_pipe.
        client_end.sendall(b"\x11")
        client.start()
        stop = threading.Event()

        def pump() -> None:
            client_end.settimeout(0.1)
            while not stop.is_set():
                try:
                    data = client_end.recv(65536)
                except TimeoutError:
                    continue
                except OSError:
                    return
                if not data:
                    return
                client.feed(data)

        def speak(command: str, parts: list[Part], **settings: str) -> None:
            assert engine.output is not None
            wanted = speech_request(command, parts, settings, engine.output, GlobalValues())
            self.assertIsNotNone(engine.speak(wanted))

        def wait(condition) -> None:  # type: ignore[no-untyped-def]
            deadline = time.monotonic() + 5
            while not condition() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(condition())

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        engine.start()
        try:
            self.assertTrue(engine.ready.wait(5), "server role never became ready")
            speak("SPEAK", [Part(text="Hallo "), Part(mark="m1"), Part(text="Welt")], rate="20")
            wait(lambda: synthesizer.orders)
            self.assertEqual(60, synthesizer.orders[0][1].setting.rate)
            for step in ({"mark": 1}, {"mark": 2}, {"event": "end"}):
                synthesizer.event({"text": "Hallo Welt", **step})
            wait(lambda: "702 END" in events)
            self.assertEqual(["701 BEGIN", "700-m1\n700 INDEX MARK", "702 END"], events)
            # SSIP KEY with Orca's punctuation level arrives as a key for the local SSIP KEY.
            speak("KEY", [Part(text="control_c")], punctuation_mode="all")
            wait(lambda: len(synthesizer.orders) == 2)
            key = synthesizer.orders[1][1]
            self.assertEqual(
                ("key", "control_c", "all"), (key.kind, key.text, key.setting.punctuation)
            )
            synthesizer.event({"text": "control_c", "event": "end"})
            wait(lambda: events.count("702 END") == 2)
        finally:
            stop.set()
            engine.close()
            client_end.close()
            reader.join(2)


if __name__ == "__main__":
    unittest.main()
