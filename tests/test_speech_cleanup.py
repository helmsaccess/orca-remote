from __future__ import annotations

import io
import json
import os
import queue
import threading
import time
import unittest

from orca_remote.engine import Engine
from orca_remote.module import Module
from orca_remote.protocol import Decoder, encode
from orca_remote.utterance import Part


class CleanupSpeechPeer:
    def __init__(self):
        self.incoming = queue.Queue()
        self.sent = []
        self.trace = []
        self.closed = threading.Event()

    def read(self, timeout):
        try:
            data = self.incoming.get(timeout=timeout)
        except queue.Empty:
            return None
        if any(message.kind == "index" and message.value == 0 for message in Decoder().feed(data)):
            self.trace.append("ack")
        return data

    def write(self, data):
        message = json.loads(data)
        self.sent.append(message)
        if message["type"] == "cancel":
            self.trace.append("cancel")
            self.incoming.put(encode("index", index=0, utterance=message["utterance"]))

    def close(self):
        self.trace.append("close")
        self.closed.set()

    def negotiate(self):
        self.incoming.put(
            encode("protocol_version", version=2, channel="NVDA-SPEECH")
            + encode("attribute_value", attribute="speechUtteranceIds", value=True)
            + encode("attribute_value", attribute="supportedCommands", value=[])
            + encode("attribute_value", attribute="speechSessionReady", value=True)
        )


class StubEngine:
    def __init__(self):
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def close(self):
        self.closed = True


class SpeechCleanupTests(unittest.TestCase):
    def wait(self, predicate):
        deadline = time.monotonic() + 2
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("Speech cleanup/reconnect deadline exceeded")
            time.sleep(0.005)

    def broken_output(self):
        reader, writer = os.pipe()
        os.close(reader)
        target = os.fdopen(writer, "w", encoding="utf-8")

        def close():
            try:
                target.close()
            except BrokenPipeError:
                pass

        self.addCleanup(close)
        return target

    def test_initial_module_reply_broken_pipe_closes_started_engine(self):
        engine = StubEngine()
        module = Module(io.StringIO("INIT\n"), self.broken_output(), lambda callback: engine)
        with self.assertRaises(BrokenPipeError):
            module.run()
        self.assertTrue(engine.started)
        self.assertTrue(engine.closed)

    def test_broken_terminal_output_preserves_cancel_ack_and_channel_close(self):
        peer = CleanupSpeechPeer()
        module = Module(io.StringIO(), self.broken_output(), lambda callback: StubEngine())
        attempted = []

        def emit(value):
            attempted.append(value)
            module.emit(value)

        engine = Engine(lambda: peer, emit)
        engine.ready.set()
        engine.correlated = True
        self.assertTrue(engine.speak([Part(text="fixed interrupted request")]))
        engine._send(peer, engine.commands.get_nowait())
        old_id = engine.utterance_id
        engine.last_peer_reply = time.monotonic()
        original_read = peer.read
        first_read = True

        def shutdown_read(timeout):
            nonlocal first_read
            if first_read:
                first_read = False
                engine.stopping.set()
                return None
            return original_read(timeout)

        peer.read = shutdown_read
        # Normal shutdown goes directly into finally with active speech. A
        # disconnect exception would retire it earlier and miss this regression.
        # A dead output sink remains an error; cleanup must not invent delivery
        # or start retrying the failed BEGIN/STOP on another connection.
        with self.assertRaises(BrokenPipeError):
            engine._run()
        self.assertEqual(["701 BEGIN"], attempted)
        self.assertFalse(engine.ready.is_set())
        self.assertFalse(engine.pending)
        self.assertEqual(0, engine.end_index)
        self.assertEqual({}, engine.active)
        self.assertEqual(["cancel", "ack", "close"], peer.trace)
        self.assertIn({"type": "cancel", "utterance": old_id}, peer.sent)
        engine._disconnect()
        self.assertEqual(["701 BEGIN"], attempted)

    def test_optional_status_error_does_not_duplicate_terminal_or_reuse_negotiation(self):
        # Defensive callback-contract coverage: production RuntimeStatus.publish
        # already absorbs its own filesystem OSErrors.
        first, second = CleanupSpeechPeer(), CleanupSpeechPeer()
        peers = queue.Queue()
        peers.put(first)
        peers.put(second)
        events = []
        snapshots = []
        armed = False

        def status(ready):
            nonlocal armed
            if not ready and armed:
                armed = False
                raise OSError("controlled optional callback failure")

        def factory():
            snapshots.append(
                (
                    engine.ready.is_set(),
                    engine.version_seen,
                    engine.commands_seen,
                    engine.correlated,
                    engine.session_ready,
                    engine.requested_capabilities,
                    engine.supported.copy(),
                    engine.voices,
                    engine.pending,
                    engine.end_index,
                )
            )
            return peers.get_nowait()

        engine = Engine(factory, events.append, status=status)
        first.negotiate()
        engine.start()
        try:
            self.assertTrue(engine.ready.wait(2))
            self.assertTrue(engine.speak([Part(text="fixed first request")]))
            self.wait(lambda: any(msg["type"] == "speak" for msg in first.sent))
            old_id = engine.utterance_id
            old_end = engine.end_index
            self.assertIsNotNone(old_id)
            armed = True
            first.incoming.put(b"\x13")
            self.assertTrue(first.closed.wait(2))
            # rd_pipe reported the client gone: CANCEL is still queued, its ack is not awaited.
            self.assertEqual(["cancel", "close"], first.trace)
            self.assertEqual(["701 BEGIN", "703 STOP"], events)
            self.wait(lambda: len(snapshots) == 2)
            self.assertEqual(
                (False, False, False, False, False, False, set(), None, False, 0), snapshots[1]
            )
            self.assertFalse(engine.speak([Part(text="must not enter before negotiation")]))
            # Old callbacks cannot complete a request after reconnect.
            second.incoming.put(encode("index", index=old_end, utterance=old_id))
            second.negotiate()
            self.assertTrue(engine.ready.wait(2))
            self.assertTrue(engine.speak([Part(text="fixed replacement request")]))
            self.wait(lambda: any(msg["type"] == "speak" for msg in second.sent))
            current_id = engine.utterance_id
            self.assertNotEqual(old_id, current_id)
            second.incoming.put(
                encode("index", index=0, utterance=old_id)
                + encode("index", index=current_id, utterance=current_id)
                + encode("index", index=engine.end_index, utterance=current_id)
            )
            self.wait(lambda: "702 END" in events)
            self.assertEqual(["701 BEGIN", "703 STOP", "701 BEGIN", "702 END"], events)
        finally:
            engine.close()
        self.assertFalse(engine.thread.is_alive())
        self.assertTrue(second.closed.is_set())

    def abandon(self, failure):
        peer = CleanupSpeechPeer()
        engine = Engine(lambda: peer, lambda _event: None)
        peer.negotiate()
        engine.start()
        try:
            self.assertTrue(engine.ready.wait(2))
            self.assertTrue(engine.speak([Part(text="fixed abandoned request")]))
            self.wait(lambda: any(msg["type"] == "speak" for msg in peer.sent))
            if callable(failure):
                peer.read = failure
            else:
                peer.incoming.put(failure)
            self.assertTrue(peer.closed.wait(2))
            return list(peer.trace)
        finally:
            engine.close()

    def test_cancel_ack_is_awaited_unless_the_peer_is_known_to_be_gone(self):
        def lost(timeout):
            raise ConnectionError("controlled end of stream")

        for name, failure, trace in (
            ("protocol error", b'{"type":"unsupported"}\n', ["cancel", "ack", "close"]),
            ("rd_pipe XOFF", b"\x13", ["cancel", "close"]),
            ("end of stream", lost, ["cancel", "close"]),
        ):
            with self.subTest(cause=name):
                self.assertEqual(trace, self.abandon(failure))


if __name__ == "__main__":
    unittest.main()
