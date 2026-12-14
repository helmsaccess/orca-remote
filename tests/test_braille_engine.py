from __future__ import annotations

import json
import queue
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from orca_remote.braille_engine import BrailleEngine
from orca_remote.native_braille import NativeEndpoint
from orca_remote.wire import encode


class Peer:
    def __init__(self):
        self.input = queue.Queue()
        self.sent = []
        self.closed = False

    def read(self, timeout):
        try:
            return self.input.get(timeout=timeout)
        except queue.Empty:
            return None

    def write(self, data):
        self.sent.append(json.loads(data))

    def close(self):
        self.closed = True

    def dimensions(self, cells):
        self.input.put(
            encode(
                "attribute_value",
                attribute="orcaBrailleDimensions",
                value=[cells, 1] if cells else [0, 0],
            )
        )


class BrailleEngineTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.endpoint = NativeEndpoint(Path(self.work.name), ":99")
        self.peer = Peer()
        self.engine = BrailleEngine(lambda: self.peer, self.endpoint)
        self.engine.start()
        self.peer.input.put(
            b"\x11"
            + encode("protocol_version", version=2, channel="NVDA-BRAILLE")
            + encode("attribute_value", attribute="orcaBrailleInput", value=True)
        )

    def tearDown(self):
        self.engine.close()
        self.work.cleanup()

    def wait(self, predicate):
        deadline = time.monotonic() + 1
        while not predicate():
            if time.monotonic() > deadline:
                self.fail("Braille state deadline exceeded")
            time.sleep(0.005)

    def connect(self, cells=40):
        self.peer.dimensions(cells)
        self.assertTrue(self.engine.peer_ready.wait(1))
        peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(peer.close)
        peer.settimeout(1)
        peer.connect(str(self.endpoint.path))
        self.assertEqual(b"ORB1", peer.recv(8)[:4])
        self.assertTrue(self.engine.ready.wait(1))
        return peer

    def test_real_native_cells_to_rdp_and_route_back(self):
        native = self.connect()
        pattern = bytes(range(40))
        native.sendall(b"D\x28\x00" + pattern)
        self.wait(lambda: any(msg["type"] == "display" for msg in self.peer.sent))
        display = next(msg for msg in self.peer.sent if msg["type"] == "display")
        self.assertEqual(list(pattern), display["cells"])
        self.peer.input.put(encode("braille_input", action="route", argument=7))
        self.assertEqual(b"K\x05\x07\x00", native.recv(4))

    def test_no_display_keeps_negotiated_channel_idle(self):
        self.peer.dimensions(0)
        self.wait(lambda: self.engine.negotiated)
        self.assertFalse(self.engine.ready.is_set())
        self.assertFalse(self.endpoint.path.exists())
        self.assertFalse(self.peer.closed)

    def test_display_resize_replaces_native_connection(self):
        native = self.connect()
        self.peer.dimensions(80)
        self.wait(lambda: self.endpoint.columns == 80)
        self.assertEqual(b"", native.recv(4))
        self.assertFalse(self.engine.ready.is_set())
        second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(second.close)
        second.settimeout(1)
        second.connect(str(self.endpoint.path))
        self.assertEqual(b"ORB1\x50\x00\x01\x00", second.recv(8))
        self.assertTrue(self.engine.ready.wait(1))

    def test_same_cell_count_reshape_discards_transition_input_and_routes_second_row(self):
        native = self.connect(80)
        # Geometry and a key may arrive in one RDP read. The key must never
        # reach the old one-row device while its replacement is pending.
        self.peer.input.put(
            encode("attribute_value", attribute="orcaBrailleDimensions", value=[40, 2])
            + encode("braille_input", action="route", argument=79)
        )
        self.wait(lambda: self.engine.geometry == (40, 2))
        self.assertEqual(b"", native.recv(4))
        self.assertFalse(self.engine.ready.is_set())
        second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(second.close)
        second.settimeout(1)
        second.connect(str(self.endpoint.path))
        self.assertEqual(b"ORB1\x28\x00\x02\x00", second.recv(8))
        self.assertTrue(self.engine.ready.wait(1))
        pattern = bytes(range(80))
        second.sendall(b"D\x50\x00" + pattern)
        self.wait(
            lambda: any(
                msg.get("type") == "display" and msg.get("cells") == list(pattern)
                for msg in self.peer.sent
            )
        )
        self.peer.input.put(encode("braille_input", action="route", argument=79))
        self.assertEqual(b"K\x05\x4f\x00", second.recv(4))
        self.assertFalse(self.peer.closed)

    def test_fragmented_legacy_size_attributes_do_not_override_atomic_geometry(self):
        self.connect()
        self.peer.input.put(encode("attribute_value", attribute="numCells", value=80))
        self.peer.input.put(encode("attribute_value", attribute="numCols", value=80))
        self.wait(lambda: self.peer.input.empty())
        self.assertEqual((40, 1), self.engine.geometry)
        self.assertEqual(40, self.endpoint.columns)
        self.assertTrue(self.engine.ready.is_set())

    def test_legacy_framed_request_is_answered_in_json(self):
        answer = {"type": "attribute_value", "attribute": "timeSinceInput", "value": 0}
        self.peer.input.put(b"B@\x10\x00`timeSinceInput`")
        self.wait(lambda: answer in self.peer.sent)
        self.assertFalse(self.peer.closed)

    def test_disconnect_closes_native_device_and_discards_readiness(self):
        native = self.connect()
        self.peer.input.put(b"\x13")
        self.wait(lambda: self.peer.closed)
        self.assertEqual(b"", native.recv(4))
        self.assertFalse(self.engine.ready.is_set())
        self.assertFalse(self.endpoint.path.exists())

    def test_out_of_bounds_route_cannot_reach_native_driver(self):
        native = self.connect()
        self.peer.input.put(encode("braille_input", action="route", argument=40))
        self.wait(lambda: self.peer.closed)
        self.assertEqual(b"", native.recv(4))

    def test_heartbeat_expiry_releases_ownership(self):
        native = self.connect()
        self.engine.peer_timeout = 0.15
        self.wait(lambda: self.peer.closed)
        self.assertEqual(b"", native.recv(4))
        self.assertFalse(self.engine.ready.is_set())


class SocketPeer:
    """Socket-backed channel like XrdpChannel: exposes fileno() for the worker's select()."""

    def __init__(self):
        self.sock, self.remote = socket.socketpair()
        self.remote.settimeout(1)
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

    def display(self):
        while True:
            while b"\n" in self.buffer:
                line, _, self.buffer = self.buffer.partition(b"\n")
                message = json.loads(line)
                if message["type"] == "display":
                    return message["cells"]
            self.buffer += self.remote.recv(65536)


class NativeWakeTests(unittest.TestCase):
    def test_native_driver_activity_ends_the_channel_wait(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        endpoint = NativeEndpoint(Path(work.name), ":99")
        peer = SocketPeer()
        self.addCleanup(peer.remote.close)
        # A pass that long is only fast enough when the driver's descriptors are watched.
        with patch("orca_remote.braille_engine.TICK", 1.5):
            engine = BrailleEngine(lambda: peer, endpoint, peer_timeout=3600)
            engine.start()
            self.addCleanup(engine.close)
            started = time.monotonic()
            peer.remote.sendall(
                b"\x11"
                + encode("protocol_version", version=2, channel="NVDA-BRAILLE")
                + encode("attribute_value", attribute="orcaBrailleInput", value=True)
                + encode("attribute_value", attribute="orcaBrailleDimensions", value=[2, 1])
            )
            self.assertTrue(engine.peer_ready.wait(1))
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as native:
                native.settimeout(1)
                native.connect(str(endpoint.path))
                self.assertEqual(b"ORB1", native.recv(8)[:4])
                self.assertTrue(engine.ready.wait(1))
                for cells in (b"\x01\x02", b"\x03\x04"):
                    native.sendall(b"D\x02\x00" + cells)
                    self.assertEqual(list(cells), peer.display())
                peer.remote.sendall(encode("braille_input", action="route", argument=1))
                self.assertEqual(b"K\x05\x01\x00", native.recv(4))
            self.assertLess(time.monotonic() - started, 1)
            engine.stopping.set()
            peer.remote.sendall(b"\n")
            engine.thread.join(2)
        self.assertFalse(engine.thread.is_alive())


if __name__ == "__main__":
    unittest.main()
