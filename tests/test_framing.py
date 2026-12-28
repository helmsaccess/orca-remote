"""The shared examples of lines (tests/protocol/framing.json)."""

from __future__ import annotations

import unittest

from orca_remote.wire import Framer, ProtocolError, VersionMismatch
from tests.protocol import examples


class FramingTests(unittest.TestCase):
    def test_lines(self):
        for example in examples.load("framing"):
            with self.subTest(name=example["name"]):
                if "hex" in example:
                    data = bytes.fromhex(example["hex"])
                else:
                    data = "".join(example["pieces"]).encode()
                block = example.get("block", len(data))
                framer = Framer()
                types = []
                try:
                    for start in range(0, len(data), block):
                        for frame in framer.feed(data[start : start + block]):
                            types.append(frame.fields["type"])
                except ProtocolError:
                    types = "protocol error"
                expected = example["types"]
                self.assertEqual(expected, len(types) if isinstance(expected, int) else types)

    def test_invalid_line_does_not_hide_the_one_before(self):
        frames = Framer().feed(b'{"type":"protocol_version"}\nbroken\n')
        self.assertEqual("protocol_version", next(frames).fields["type"])
        with self.assertRaises(ProtocolError) as caught:
            next(frames)
        self.assertNotIsInstance(caught.exception, VersionMismatch)


if __name__ == "__main__":
    unittest.main()
