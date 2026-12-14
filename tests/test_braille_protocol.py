from __future__ import annotations

import struct
import unittest

from orca_remote.braille_protocol import Action, CellDecoder, Decoder, Input, Message
from orca_remote.protocol import Decoder as SpeechDecoder
from orca_remote.wire import MAX_FRAME, ProtocolError, encode


class BrailleProtocolTests(unittest.TestCase):
    def test_fragmented_version_and_capabilities(self):
        payload = b"`protocolVersion`\x02"
        wire = (
            b"\x11B@"
            + len(payload).to_bytes(2, "little")
            + payload
            + encode("protocol_version", version=2, channel="NVDA-BRAILLE")
            + encode("attribute_value", attribute="numCells", value=40)
            + encode("attribute_value", attribute="orcaBrailleInput", value=True)
        )
        decoder = Decoder()
        messages = []
        for byte in wire:
            messages.extend(decoder.feed(bytes([byte])))
        self.assertEqual(
            [
                Message("connected"),
                Message("version", 2),
                Message("version", 2),
                Message("numCells", 40),
                Message("capability", True),
            ],
            messages,
        )

    def test_atomic_geometry_is_one_validated_snapshot(self):
        self.assertEqual(
            [Message("dimensions", (80, 1))],
            Decoder().feed(
                encode("attribute_value", attribute="orcaBrailleDimensions", value=[80, 1])
            ),
        )
        self.assertEqual(
            [Message("dimensions", (0, 0))],
            Decoder().feed(
                encode("attribute_value", attribute="orcaBrailleDimensions", value=[0, 0])
            ),
        )
        for value in ([40, True], [0, 1], [513, 1], [20, 17], [40], "40,1"):
            with self.subTest(value=value), self.assertRaises(ProtocolError):
                Decoder().feed(
                    encode("attribute_value", attribute="orcaBrailleDimensions", value=value)
                )

    def test_old_gesture_map_is_discarded_without_unpickling(self):
        payload = b"`gestureMap`cos\nsystem\n(S'not executed'\ntR."
        self.assertEqual([], Decoder().feed(b"B@" + len(payload).to_bytes(2, "little") + payload))

    def test_legacy_attribute_request_matches_the_json_request(self):
        # Sent by rdAccess before it has seen our JSON; it is never repeated.
        payload = b"`timeSinceInput`"
        legacy = b"B@" + len(payload).to_bytes(2, "little") + payload
        self.assertEqual(
            Decoder().feed(encode("attribute_request", attribute="timeSinceInput")),
            Decoder().feed(legacy),
        )
        self.assertEqual([Message("request", "timeSinceInput")], Decoder().feed(legacy))
        self.assertEqual(
            [Message("request", "protocolVersion")], Decoder().feed(b"B@\x11\x00`protocolVersion`")
        )
        for payload in (b"`" + b"x" * 65 + b"`", b"`gesture\xffMap`"):
            with self.subTest(payload=payload), self.assertRaises(ProtocolError):
                Decoder().feed(b"B@" + len(payload).to_bytes(2, "little") + payload)

    def test_channels_cannot_cross(self):
        for decoder, channel, legacy in (
            (Decoder(), "NVDA-SPEECH", b"S@\x00\x00"),
            (SpeechDecoder(), "NVDA-BRAILLE", b"B@\x00\x00"),
        ):
            with self.subTest(channel=channel):
                with self.assertRaises(ProtocolError):
                    decoder.feed(encode("protocol_version", version=2, channel=channel))
                with self.assertRaises(ProtocolError):
                    type(decoder)().feed(legacy)

    def test_rejects_invalid_dimensions_and_types(self):
        for attribute, data in (
            ("numCells", True),
            ("numCols", 513),
            ("numRows", 17),
            ("numCells", -1),
            ("numCells", "40"),
            ("orcaBrailleInput", 1),
        ):
            with self.subTest(attribute=attribute, data=data), self.assertRaises(ProtocolError):
                Decoder().feed(encode("attribute_value", attribute=attribute, value=data))

    def test_no_display_is_a_valid_capability_state(self):
        self.assertEqual(
            [Message("numCells", 0)],
            Decoder().feed(encode("attribute_value", attribute="numCells", value=0)),
        )

    def test_primitive_route_input(self):
        self.assertEqual(
            [Message("input", Input(Action.ROUTE, 7))],
            Decoder().feed(encode("braille_input", action="route", argument=7)),
        )

    def test_unsupported_input_never_becomes_a_command(self):
        for action, argument in (
            ("execute", 0),
            ("route", True),
            ("dots", 256),
            ("key", 9),
            ("pan_left", 1),
            (None, 0),
        ):
            with self.subTest(action=action), self.assertRaises(ProtocolError):
                Decoder().feed(encode("braille_input", action=action, argument=argument))

    def test_native_command_ids_match_driver_contract(self):
        arguments = {Action.ROUTE: 39, Action.DOTS: 255, Action.KEY: 8}
        for opcode, action in enumerate(Action, 1):
            argument = arguments.get(action, 0)
            self.assertEqual(
                b"K" + struct.pack("<BH", opcode, argument), Input(action, argument).native(40)
            )
        with self.assertRaises(ProtocolError):
            Input(Action.ROUTE, 40).native(40)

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
            b'{"type":"ping","type":"ping"}\n',
            b'{"type":"ping","x":NaN}\n',
            b"{" + b" " * MAX_FRAME,
        ):
            with self.subTest(data=data[:20]), self.assertRaises(ProtocolError):
                Decoder().feed(data)

    def test_inbound_speech_and_display_are_rejected(self):
        for kind in ("speak", "wave", "display"):
            with self.subTest(kind=kind), self.assertRaises(ProtocolError):
                Decoder().feed(encode(kind))


if __name__ == "__main__":
    unittest.main()
