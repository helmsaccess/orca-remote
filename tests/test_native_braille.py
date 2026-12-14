from __future__ import annotations

import os
import socket
import struct
import tempfile
import unittest
from pathlib import Path

from orca_remote.braille_protocol import Action, Input
from orca_remote.native_braille import NativeEndpoint


class NativeEndpointTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.directory = Path(self.work.name)
        self.endpoint = NativeEndpoint(self.directory, ":99")

    def tearDown(self):
        self.endpoint.shutdown()
        self.work.cleanup()

    def test_real_same_uid_driver_handshake_cells_and_keys(self):
        self.endpoint.open(2, 1)
        self.assertEqual(0o600, self.endpoint.path.stat().st_mode & 0o777)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(1)
            peer.connect(str(self.endpoint.path))
            self.assertIsNone(self.endpoint.poll())
            self.assertEqual(b"ORB1" + struct.pack("<HH", 2, 1), peer.recv(8))
            peer.sendall(b"D\x02\x00\x01\x80")
            self.assertEqual(b"\x01\x80", self.endpoint.poll())
            self.assertTrue(self.endpoint.send_input(Input(Action.ROUTE, 1)))
            self.assertEqual(b"K\x05\x01\x00", peer.recv(4))
        self.endpoint.poll()
        self.assertFalse(self.endpoint.connected)

    def test_poll_drains_to_the_newest_complete_frame_and_exposes_descriptors(self):
        self.assertEqual([], self.endpoint.descriptors())
        self.endpoint.open(2, 1)
        self.assertEqual([self.endpoint.listener.fileno()], self.endpoint.descriptors())
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(1)
            peer.connect(str(self.endpoint.path))
            self.assertIsNone(self.endpoint.poll())
            self.assertEqual([self.endpoint.client.fileno()], self.endpoint.descriptors())
            # More than one recv() worth of frames plus the start of the next one.
            peer.sendall(b"".join(b"D\x02\x00" + bytes([i % 250 + 1, 0]) for i in range(2000)))
            peer.sendall(b"D\x02\x00\xff")
            self.assertEqual(bytes([1999 % 250 + 1, 0]), self.endpoint.poll())
            self.assertIsNone(self.endpoint.poll())
            peer.sendall(b"\x80D\x02\x00\x01\x02")
        # The newest frame is still delivered when the driver has already gone.
        self.assertEqual(b"\x01\x02", self.endpoint.poll())
        self.assertFalse(self.endpoint.connected)
        self.assertEqual([self.endpoint.listener.fileno()], self.endpoint.descriptors())

    def test_one_bridge_per_display_and_new_client_after_drop(self):
        with self.assertRaises(BlockingIOError):
            NativeEndpoint(self.directory, ":99.0")
        second = NativeEndpoint(self.directory, ":100")
        second.shutdown()
        self.endpoint.open(40, 1)
        self.endpoint.close()
        self.assertFalse(self.endpoint.path.exists())
        self.endpoint.open(80, 1)
        self.assertEqual(80, self.endpoint.columns)

    def test_no_follow_of_stale_symlink(self):
        target = self.directory / "unrelated"
        target.write_text("preserve")
        self.endpoint.path.symlink_to(target)
        with self.assertRaises(PermissionError):
            self.endpoint.open(40, 1)
        self.assertEqual("preserve", target.read_text())

    def test_cleanup_does_not_unlink_a_replacement(self):
        self.endpoint.open(40, 1)
        os.unlink(self.endpoint.path)
        self.endpoint.path.write_text("preserve")
        self.endpoint.close()
        self.assertEqual("preserve", self.endpoint.path.read_text())


if __name__ == "__main__":
    unittest.main()
