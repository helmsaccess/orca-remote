from __future__ import annotations

import contextlib
import io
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
from orca_remote.wire import PROTOCOL_VERSION, encode, software

HELLO = encode("protocol_version", version=4, channel="NVDA-BRAILLE", software="NVDA test 1")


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
                attribute="displayDimensions",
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
        self.peer.input.put(b"\x11" + HELLO)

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
            encode("attribute_value", attribute="displayDimensions", value=[40, 2])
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

    def test_xon_is_answered_with_hello_and_the_state_of_the_client_is_awaited(self):
        self.wait(lambda: self.engine.version_seen)
        time.sleep(0.1)
        self.assertEqual(1, len(self.peer.sent))
        self.assertEqual(
            {
                "type": "protocol_version",
                "version": PROTOCOL_VERSION,
                "channel": "NVDA-BRAILLE",
                "software": software(),
            },
            self.peer.sent[0],
        )

    def test_dimensions_request_is_repeated_as_heartbeat(self):
        request = {"type": "attribute_request", "attribute": "displayDimensions"}
        self.peer.dimensions(0)
        self.wait(lambda: self.peer.sent.count(request) >= 2)

    def test_only_the_server_hello_is_sent_before_the_client_hello(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        peer = Peer()
        engine = BrailleEngine(lambda: peer, NativeEndpoint(Path(work.name), ":99"))
        engine.start()
        self.addCleanup(engine.close)
        peer.input.put(b"\x11")
        self.wait(lambda: len(peer.sent) >= 1)
        time.sleep(0.1)
        self.assertEqual(["protocol_version"], [msg["type"] for msg in peer.sent])

    def test_requests_are_answered_in_json(self):
        for attribute, value in (
            ("brailleInputForms", ["action"]),
            ("timeSinceInput", 0),
            ("capsLockToggle", None),
        ):
            with self.subTest(attribute=attribute):
                answer = {"type": "attribute_value", "attribute": attribute, "value": value}
                self.peer.input.put(encode("attribute_request", attribute=attribute))
                self.wait(lambda answer=answer: answer in self.peer.sent)
        self.assertFalse(self.peer.closed)

    def test_unknown_attribute_request_closes_the_peer(self):
        self.peer.input.put(encode("attribute_request", attribute="supportedSettings"))
        self.wait(lambda: self.peer.closed)

    def test_client_state_is_accepted_and_unknown_or_retired_attributes_are_rejected(self):
        self.connect()
        for attribute, value in (
            ("gestureMap", ["GlobalGestureMap", {}]),
            ("supportedSettings", []),
        ):
            self.peer.input.put(encode("attribute_value", attribute=attribute, value=value))
        self.wait(lambda: self.peer.input.empty())
        time.sleep(0.05)
        self.assertFalse(self.peer.closed)
        self.assertTrue(self.engine.ready.is_set())
        self.peer.input.put(encode("attribute_value", attribute="numCells", value=80))
        self.wait(lambda: self.peer.closed)

    def test_gesture_form_closes_the_peer_and_never_reaches_the_driver(self):
        native = self.connect()
        gesture = {
            "source": "br(test)",
            "id": "routing",
            "routingIndex": 3,
            "model": None,
            "dots": 0,
            "space": False,
        }
        self.peer.input.put(encode("braille_input", gesture=gesture))
        self.wait(lambda: self.peer.closed)
        self.assertEqual(b"", native.recv(4))

    def test_message_before_the_client_hello_closes_the_peer(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        peer = Peer()
        engine = BrailleEngine(lambda: peer, NativeEndpoint(Path(work.name), ":99"))
        engine.start()
        self.addCleanup(engine.close)
        peer.input.put(
            b"\x11" + encode("attribute_value", attribute="displayDimensions", value=[40, 1])
        )
        self.wait(lambda: peer.closed)
        self.assertFalse(engine.negotiated)

    def test_hello_for_another_channel_closes_the_peer(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        peer = Peer()
        engine = BrailleEngine(lambda: peer, NativeEndpoint(Path(work.name), ":99"))
        engine.start()
        self.addCleanup(engine.close)
        peer.input.put(
            b"\x11" + encode("protocol_version", version=4, channel="NVDA-SPEECH", software="x")
        )
        self.wait(lambda: peer.closed)
        self.assertFalse(engine.version_seen)

    def test_version_mismatch_closes_the_peer_and_reports_both_versions(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        peer = Peer()
        engine = BrailleEngine(lambda: peer, NativeEndpoint(Path(work.name), ":99"))
        engine.start()
        self.addCleanup(engine.close)
        error = io.StringIO()
        with contextlib.redirect_stderr(error):
            peer.input.put(
                b"\x11"
                + encode(
                    "protocol_version", version=3, channel="NVDA-BRAILLE", software="rdAccess 2.0"
                )
            )
            self.wait(lambda: peer.closed)
        self.assertFalse(engine.negotiated)
        self.assertIn("rdAccess 2.0", error.getvalue())
        self.assertIn("protocol 3", error.getvalue())
        self.assertIn("expects 4", error.getvalue())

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
                + HELLO
                + encode("attribute_value", attribute="displayDimensions", value=[2, 1])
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
