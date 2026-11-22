from __future__ import annotations

import json
import queue
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from subprocess import TimeoutExpired
from unittest.mock import patch

from orca_remote.braille_engine import BrailleEngine
from orca_remote.native_braille import NativeEndpoint
from orca_remote.wire import encode


class CleanupPeer:
    def __init__(self, fail_close=False):
        self.input = queue.Queue()
        self.sent = []
        self.closed = threading.Event()
        self.fail_close = fail_close

    def read(self, timeout):
        try:
            return self.input.get(timeout=timeout)
        except queue.Empty:
            return None

    def write(self, data):
        self.sent.append(json.loads(data))

    def close(self):
        self.closed.set()
        if self.fail_close:
            raise OSError("controlled close failure")

    def negotiate(self):
        self.input.put(
            b"\x11"
            + encode("protocol_version", version=2, channel="NVDA-BRAILLE")
            + encode("attribute_value", attribute="orcaBrailleInput", value=True)
            + encode("attribute_value", attribute="orcaBrailleDimensions", value=[40, 1])
        )


class BrailleEngineCleanupTests(unittest.TestCase):
    def wait(self, predicate):
        deadline = time.monotonic() + 2
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("Cleanup/reconnect deadline exceeded")
            time.sleep(0.005)

    def test_reset_retires_state_and_runs_independent_cleanup_after_expected_errors(self):
        errors = (
            OSError("controlled"),
            ValueError("controlled"),
            RuntimeError("controlled"),
            TimeoutExpired("controlled probe", 1),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as work:
                endpoint = NativeEndpoint(Path(work), ":99")
                self.addCleanup(endpoint.shutdown)
                observed = []

                def service(geometry, connected, observed=observed, error=error):
                    observed.append(("service", geometry, connected))
                    raise error

                def status(ready, observed=observed, error=error):
                    observed.append(("status", ready))
                    raise error

                engine = BrailleEngine(
                    lambda: CleanupPeer(), endpoint, service=service, status=status
                )
                engine.version_seen = engine.capable = engine.requested = engine.peer_seen = True
                engine.dimensions = engine.geometry = (40, 1)
                engine.last_cells = bytes(40)
                engine.last_reply = 123.0
                engine.ready.set()
                engine.peer_ready.set()

                def close(engine=engine, observed=observed, error=error):
                    self.assertFalse(engine.negotiated)
                    self.assertFalse(engine.ready.is_set())
                    self.assertFalse(engine.peer_ready.is_set())
                    self.assertIsNone(engine.geometry)
                    self.assertIsNone(engine.last_cells)
                    self.assertFalse(engine.requested)
                    self.assertFalse(engine.peer_seen)
                    self.assertEqual(0.0, engine.last_reply)
                    observed.append(("endpoint",))
                    raise error

                with patch.object(endpoint, "close", side_effect=close):
                    engine._reset()
                self.assertEqual(
                    [("endpoint",), ("service", None, False), ("status", False)], observed
                )

    def test_probe_timeout_during_tick_closes_peer_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as work:
            endpoint = NativeEndpoint(Path(work), ":99")
            first, second = CleanupPeer(), CleanupPeer()
            attempts = []
            timed_out = False

            def service(geometry, connected):
                nonlocal timed_out
                if not timed_out:
                    timed_out = True
                    raise TimeoutExpired("controlled private probe", 1)
                return True

            def factory():
                attempts.append(True)
                if len(attempts) == 1:
                    return first
                engine.stopping.set()
                return second

            engine = BrailleEngine(factory, endpoint, service=service)
            engine._run()
            self.assertEqual(2, len(attempts))
            self.assertTrue(first.closed.is_set())
            self.assertTrue(second.closed.is_set())
            self.assertEqual(-1, endpoint.lock_fd)

    def test_cleanup_failures_still_close_old_peer_and_reconnect_with_fresh_cells_and_input(self):
        with tempfile.TemporaryDirectory() as work:
            endpoint = NativeEndpoint(Path(work), ":99")
            first, second = CleanupPeer(fail_close=True), CleanupPeer()
            peers = queue.Queue()
            peers.put(first)
            peers.put(second)
            cleanup = []
            armed = {"service": False, "status": False}
            snapshots = []

            def service(geometry, connected):
                if geometry is None and armed["service"]:
                    armed["service"] = False
                    cleanup.append("service")
                    raise TimeoutExpired("controlled private probe", 1)
                return True

            def status(ready):
                if not ready and armed["status"]:
                    armed["status"] = False
                    cleanup.append("status")
                    raise OSError("controlled private publication")

            def factory():
                snapshots.append(
                    (
                        engine.negotiated,
                        engine.geometry,
                        engine.requested,
                        engine.ready.is_set(),
                        engine.peer_ready.is_set(),
                    )
                )
                return peers.get_nowait()

            engine = BrailleEngine(factory, endpoint, service=service, status=status)
            first.negotiate()
            engine.start()
            native = None
            replacement = None
            try:
                self.assertTrue(engine.peer_ready.wait(2))
                native = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                native.settimeout(2)
                native.connect(str(endpoint.path))
                self.assertEqual(b"ORB1\x28\x00\x01\x00", native.recv(8))
                self.assertTrue(engine.ready.wait(2))
                pattern = bytes(range(40))
                native.sendall(b"D\x28\x00" + pattern)
                self.wait(lambda: any(msg["type"] == "display" for msg in first.sent))
                armed.update(service=True, status=True)
                first.input.put(b"\x13")
                self.assertTrue(first.closed.wait(2))
                self.assertEqual(b"", native.recv(4))
                self.wait(lambda: len(snapshots) == 2)
                self.assertEqual(["service", "status"], cleanup)
                self.assertEqual((False, None, False, False, False), snapshots[1])
                self.assertTrue(engine.thread.is_alive())
                # Old readiness cannot make dimensions/input alone a fresh negotiation.
                second.input.put(
                    encode("attribute_value", attribute="orcaBrailleDimensions", value=[40, 1])
                    + encode("braille_input", action="route", argument=7)
                )
                self.wait(lambda: engine.dimensions == (40, 1))
                self.assertFalse(engine.ready.is_set())
                self.assertFalse(endpoint.path.exists())
                second.negotiate()
                self.assertTrue(engine.peer_ready.wait(2))
                replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                replacement.settimeout(2)
                replacement.connect(str(endpoint.path))
                self.assertEqual(b"ORB1\x28\x00\x01\x00", replacement.recv(8))
                self.assertTrue(engine.ready.wait(2))
                # Identical cells must be sent to the new RDP peer despite old dedup state.
                replacement.sendall(b"D\x28\x00" + pattern)
                self.wait(lambda: any(msg["type"] == "display" for msg in second.sent))
                frame = next(msg for msg in second.sent if msg["type"] == "display")
                self.assertEqual(list(pattern), frame["cells"])
                second.input.put(encode("braille_input", action="route", argument=7))
                self.assertEqual(b"K\x05\x07\x00", replacement.recv(4))
            finally:
                engine.close()
                if native is not None:
                    native.close()
                if replacement is not None:
                    replacement.close()
            self.assertFalse(engine.thread.is_alive())
            self.assertTrue(second.closed.is_set())
            self.assertFalse(endpoint.path.exists())
            self.assertEqual(-1, endpoint.lock_fd)


if __name__ == "__main__":
    unittest.main()
