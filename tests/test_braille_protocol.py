from __future__ import annotations

import struct
import unittest

from orca_remote.braille_protocol import Action, CellDecoder, Decoder, Input, Message
from orca_remote.wire import MAX_FRAME, ProtocolError, VersionMismatch, encode, software

HELLO = encode("protocol_version", version=4, channel="NVDA-BRAILLE", software="NVDA test 1")

COMMON = {
    "id": "dotFirmness",
    "displayNameWithAccelerator": "Dot &firmness",
    "displayName": "Dot firmness",
    "availableInSettingsRing": True,
}
FIRMNESS = [
    "NumericDriverSetting",
    {**COMMON, "defaultVal": 1, "minVal": 0, "maxVal": 2, "minStep": 1, "normalStep": 1, "largeStep": 1},
]
TETHER = ["DriverSetting", {**COMMON, "id": "mode", "defaultVal": None}]
SCRIPTS = {"braille_routeTo": ["br(test):routing"], "None": "br(test):x"}


def ready() -> Decoder:
    """A decoder that has seen the client's protocol_version."""
    decoder = Decoder()
    decoder.feed(HELLO)
    return decoder


class BrailleProtocolTests(unittest.TestCase):
    def test_fragmented_hello_and_dimensions(self):
        wire = (
            b"\x11"
            + HELLO
            + encode("attribute_value", attribute="displayDimensions", value=[40, 1])
        )
        decoder = Decoder()
        messages = []
        for byte in wire:
            messages.extend(decoder.feed(bytes([byte])))
        self.assertEqual(
            [
                Message("connected"),
                Message("version", "NVDA test 1"),
                Message("dimensions", (40, 1)),
            ],
            messages,
        )

    def test_dimensions_are_one_validated_snapshot(self):
        self.assertEqual(
            [Message("dimensions", (80, 1))],
            ready().feed(encode("attribute_value", attribute="displayDimensions", value=[80, 1])),
        )
        for value in ([40, True], [0, 1], [513, 1], [20, 17], [40], "40,1", [-1, 0], [0, 0, 0]):
            with self.subTest(value=value), self.assertRaises(ProtocolError):
                ready().feed(encode("attribute_value", attribute="displayDimensions", value=value))

    def test_no_display_is_a_valid_dimensions_state(self):
        self.assertEqual(
            [Message("dimensions", (0, 0))],
            ready().feed(encode("attribute_value", attribute="displayDimensions", value=[0, 0])),
        )

    def test_unused_client_state_is_accepted_and_ignored(self):
        for attribute, value in (
            ("gestureMap", ["GlobalGestureMap", {}]),
            ("gestureMap", ["GlobalGestureMap", {"globalCommands.GlobalCommands": SCRIPTS}]),
            ("gestureMap", None),
            ("supportedSettings", []),
            ("supportedSettings", [FIRMNESS, TETHER, ["BooleanDriverSetting", {**COMMON, "id": "flag", "defaultVal": True}]]),
        ):
            with self.subTest(attribute=attribute):
                self.assertEqual(
                    [], ready().feed(encode("attribute_value", attribute=attribute, value=value))
                )

    def test_invalid_client_state_is_rejected(self):
        kind, fields = FIRMNESS
        for attribute, value in (
            ("gestureMap", []),
            ("gestureMap", ["OtherMap", {}]),
            ("gestureMap", ["GlobalGestureMap", {"module.Class": []}]),
            ("gestureMap", ["GlobalGestureMap", {"module.Class": {"script": [1]}}]),
            ("supportedSettings", None),
            ("supportedSettings", [[kind, {**fields, "more": 1}]]),
            ("supportedSettings", [[kind, {**fields, "maxVal": "2"}]]),
            ("supportedSettings", [[kind, {**fields, "defaultVal": 9}]]),
            ("supportedSettings", [[kind, {**fields, "id": "_private"}]]),
            ("supportedSettings", [["BooleanDriverSetting", {**COMMON, "defaultVal": 1}]]),
            ("supportedSettings", [["Other", {**COMMON, "defaultVal": None}]]),
            ("supportedSettings", [FIRMNESS, FIRMNESS]),
        ):
            with self.subTest(attribute=attribute, value=value), self.assertRaises(ProtocolError):
                ready().feed(encode("attribute_value", attribute=attribute, value=value))

    def test_missing_and_unknown_fields_are_rejected(self):
        for data in (
            encode("attribute_value", attribute="gestureMap"),
            encode("attribute_value", attribute="displayDimensions", value=[40, 1], more=1),
            encode("attribute_request", attribute="timeSinceInput", more=1),
        ):
            with self.subTest(data=data), self.assertRaises(ProtocolError):
                ready().feed(data)

    def test_retired_and_unknown_attributes_are_rejected(self):
        for attribute in (
            "numCells",
            "numCols",
            "numRows",
            "orcaBrailleInput",
            "orcaBrailleDimensions",
            "protocolVersion",
            "unknown",
        ):
            with self.subTest(attribute=attribute), self.assertRaises(ProtocolError):
                ready().feed(encode("attribute_value", attribute=attribute, value=40))

    def test_attribute_request_is_decoded(self):
        self.assertEqual(
            [Message("request", "brailleInputForms")],
            ready().feed(encode("attribute_request", attribute="brailleInputForms")),
        )
        for attribute in (3, "x" * 65):
            with self.subTest(attribute=attribute), self.assertRaises(ProtocolError):
                ready().feed(encode("attribute_request", attribute=attribute))

    def test_hello_is_required_first(self):
        for wire in (
            encode("attribute_value", attribute="displayDimensions", value=[40, 1]),
            encode("attribute_request", attribute="timeSinceInput"),
            encode("braille_input", action="route", argument=1),
        ):
            with self.subTest(wire=wire[:30]), self.assertRaises(ProtocolError):
                Decoder().feed(wire)

    def test_hello_is_required_again_after_every_xon(self):
        decoder = ready()
        decoder.feed(b"\x13\x11")
        with self.assertRaises(ProtocolError):
            decoder.feed(encode("attribute_request", attribute="timeSinceInput"))
        decoder = ready()
        decoder.feed(b"\x13\x11")
        self.assertEqual([Message("version", "NVDA test 1")], decoder.feed(HELLO))

    def test_version_mismatch_names_both_versions_and_software(self):
        wire = encode(
            "protocol_version", version=3, channel="NVDA-BRAILLE", software="rdAccess 2.0"
        )
        with self.assertRaises(VersionMismatch) as caught:
            Decoder().feed(wire)
        text = str(caught.exception)
        self.assertIsInstance(caught.exception, ProtocolError)
        self.assertIn("rdAccess 2.0", text)
        self.assertIn("protocol 3", text)
        self.assertIn("expects 4", text)
        self.assertIn(software(), text)

    def test_invalid_hello_is_rejected(self):
        for fields in (
            {"version": 3, "channel": "NVDA-SPEECH", "software": "x"},
            {"version": 3, "software": "x"},
            {"version": 3, "channel": "NVDA-BRAILLE"},
            {"version": 3, "channel": "NVDA-BRAILLE", "software": ""},
            {"version": 3, "channel": "NVDA-BRAILLE", "software": "x" * 129},
            {"version": 3, "channel": "NVDA-BRAILLE", "software": "a\nb"},
            {"version": 3, "channel": "NVDA-BRAILLE", "software": 3},
            {"version": True, "channel": "NVDA-BRAILLE", "software": "x"},
            {"channel": "NVDA-BRAILLE", "software": "x"},
        ):
            with self.subTest(fields=fields), self.assertRaises(ProtocolError):
                Decoder().feed(encode("protocol_version", **fields))

    def test_legacy_frames_and_stray_bytes_are_rejected(self):
        for wire in (b"B@\x00\x00", b"S@\x00\x00", b"\n", b"\r", b"x"):
            with self.subTest(wire=wire), self.assertRaises(ProtocolError):
                Decoder().feed(wire)

    def test_channels_cannot_cross(self):
        with self.assertRaises(ProtocolError):
            Decoder().feed(
                encode("protocol_version", version=4, channel="NVDA-SPEECH", software="x")
            )

    def test_action_input(self):
        self.assertEqual(
            [Message("input", Input(Action.ROUTE, 7))],
            ready().feed(encode("braille_input", action="route", argument=7)),
        )

    def test_gesture_form_and_other_input_shapes_are_rejected(self):
        gesture = {
            "source": "br(test)",
            "id": "routing",
            "routingIndex": 3,
            "model": None,
            "dots": 0,
            "space": False,
        }
        for fields in (
            {"gesture": gesture},
            {"action": "route", "argument": 1, "gesture": gesture},
            {"action": "route"},
            {"argument": 1},
            {"action": "route", "argument": 1, "extra": 1},
        ):
            with self.subTest(fields=sorted(fields)), self.assertRaises(ProtocolError):
                ready().feed(encode("braille_input", **fields))

    def test_unsupported_input_never_becomes_a_command(self):
        for action, argument in (
            ("execute", 0),
            ("route", True),
            ("route", None),
            ("dots", 256),
            ("key", 9),
            ("pan_left", 1),
            (None, 0),
        ):
            with self.subTest(action=action), self.assertRaises(ProtocolError):
                ready().feed(encode("braille_input", action=action, argument=argument))

    def test_native_command_ids_match_driver_contract(self):
        arguments = {Action.ROUTE: 39, Action.DOTS: 255, Action.KEY: 3}
        for opcode, action in enumerate(Action, 1):
            argument = arguments.get(action, 0)
            self.assertEqual(
                b"K" + struct.pack("<BH", opcode, argument), Input(action, argument).native(40)
            )
        for invalid in (Input(Action.ROUTE, 40), Input(Action.KEY, 2)):
            with self.subTest(invalid=invalid), self.assertRaises(ProtocolError):
                invalid.native(40)

    def test_cell_frames_fragmentation_and_latest_wins(self):
        decoder = CellDecoder(2)
        self.assertIsNone(decoder.feed(b"D\x02"))
        self.assertIsNone(decoder.feed(b"\x00\x01"))
        self.assertEqual(b"\x03\x04", decoder.feed(b"\x02D\x02\x00\x03\x04"))

    def test_native_frames_cannot_resize_or_overrun(self):
        for data in (b"D\x03\x00", b"X\x02\x00", b"x" * 8193):
            with self.subTest(data=data[:3]), self.assertRaises(ProtocolError):
                CellDecoder(2).feed(data)

    def test_json_duplicate_nonfinite_and_oversized(self):
        for data in (
            b'{"type":"attribute_request","type":"attribute_request"}\n',
            b'{"type":"attribute_request","x":NaN}\n',
            b"{" + b" " * MAX_FRAME,
        ):
            with self.subTest(data=data[:20]), self.assertRaises(ProtocolError):
                ready().feed(data)

    def test_inbound_speech_and_display_are_rejected(self):
        for kind in ("speak", "wave", "display"):
            with self.subTest(kind=kind), self.assertRaises(ProtocolError):
                ready().feed(encode(kind))


if __name__ == "__main__":
    unittest.main()
