"""Virtual-time worker regressions for legal long speech and bounded peer loss."""

from __future__ import annotations

import json
import unittest
from collections.abc import Callable
from unittest.mock import patch

from orca_remote.engine import Engine
from orca_remote.host_speech import request
from orca_remote.runtime import GlobalValues
from orca_remote.utterance import Part
from orca_remote.wire import encode


class ClockPeer:
    def __init__(self) -> None:
        self.now = 0.0
        self.steps: list[Callable[[], bytes | None]] = []
        self.sent: list[dict[str, object]] = []
        self.closed = False
        self.events: list[str] = []
        self.engine = Engine(lambda: self, self.events.append)
        self.cancel_ack_reads = 0

    def write(self, data: bytes) -> None:
        self.sent.append(json.loads(data))

    def read(self, timeout: float) -> bytes | None:
        if self.steps:
            return self.steps.pop(0)()
        # The failure/shutdown path must acknowledge cancellation before close.
        self.cancel_ack_reads += 1
        self.engine.stopping.set()
        assert self.sent[-1] == {"type": "cancel"}
        return encode("done", utterance=self.engine.last_utterance, reason="cancelled")

    def close(self) -> None:
        self.closed = True

    def heartbeat(self, at: float) -> bytes:
        self.now = at
        return encode("pong")

    def negotiate(self) -> bytes:
        return (
            encode("protocol_version", version=4, channel="NVDA-SPEECH", software="NVDA test 1")
            + encode("output", languages=[], voices=[], features=[])
            + self.heartbeat(0)
        )

    def begin(self, parts: list[Part]) -> bytes:
        assert self.engine.output is not None
        assert self.engine.speak(request("SPEAK", parts, {}, self.engine.output, GlobalValues()))
        return self.heartbeat(self.now)

    def progress(self, at: float, mark: int) -> bytes:
        utterance = self.engine.last_utterance
        return self.heartbeat(at) + encode("progress", utterance=utterance, mark=mark)

    def end(self, at: float) -> bytes:
        self.engine.stopping.set()
        utterance = self.engine.last_utterance
        return self.heartbeat(at) + encode("done", utterance=utterance, reason="end")

    def run(self) -> None:
        with patch("orca_remote.engine.time.monotonic", side_effect=lambda: self.now):
            self.engine._run()


class SpeechLifetimeTests(unittest.TestCase):
    def test_markless_text_can_finish_after_120_seconds(self) -> None:
        peer = ClockPeer()
        peer.steps = [
            peer.negotiate,
            lambda: peer.begin([Part(text="one unbroken text part")]),
            lambda: peer.progress(1, 1),
            lambda: peer.heartbeat(130),
            lambda: peer.end(250),
        ]
        peer.run()
        self.assertEqual(["701 BEGIN", "702 END"], peer.events)
        self.assertFalse(any(message["type"] == "cancel" for message in peer.sent))
        self.assertTrue(peer.closed)

    def test_marked_progress_and_end_can_span_multiple_minutes(self) -> None:
        peer = ClockPeer()

        peer.steps = [
            peer.negotiate,
            lambda: peer.begin(
                [
                    Part(text="first"),
                    Part(mark="one"),
                    Part(text="second"),
                    Part(mark="two"),
                    Part(text="last"),
                ]
            ),
            lambda: peer.progress(1, 1),
            lambda: peer.progress(110, 2),
            lambda: peer.progress(220, 3),
            lambda: peer.end(330),
        ]
        peer.run()
        self.assertEqual(
            ["701 BEGIN", "700-one\n700 INDEX MARK", "700-two\n700 INDEX MARK", "702 END"],
            peer.events,
        )

    def test_live_peer_without_completion_remains_cancellable(self) -> None:
        peer = ClockPeer()
        active = []

        def stop() -> bytes:
            active.append(peer.engine.open is not None)
            with self.assertRaises(AssertionError):
                peer.begin([Part(text="cannot overtake active speech")])
            peer.engine.stop()
            return peer.heartbeat(601)

        peer.steps = [
            peer.negotiate,
            lambda: peer.begin([Part(text="stalled or long")]),
            lambda: peer.progress(1, 1),
            lambda: peer.heartbeat(600),
            stop,
            lambda: peer.engine.stopping.set() or peer.heartbeat(602),
        ]
        peer.run()
        self.assertEqual([True], active)
        self.assertEqual(["701 BEGIN", "703 STOP"], peer.events)
        self.assertTrue(any(message["type"] == "cancel" for message in peer.sent))

    def test_pause_can_outlast_old_limit_then_resume_as_new_request(self) -> None:
        peer = ClockPeer()
        old = []

        def pause() -> bytes:
            old.append(peer.engine.last_utterance)
            peer.engine.stop(paused=True)
            return peer.heartbeat(130)

        def resume() -> bytes:
            self.assertIsNone(peer.engine.open)
            return peer.begin(
                [Part(text="dispatcher replays remaining context"), Part(mark="resumed")]
            )

        def resumed_end() -> bytes:
            return (
                peer.progress(701, 2)
                + encode("done", utterance=old[0], reason="cancelled")
                + peer.end(701)
            )

        peer.steps = [
            peer.negotiate,
            lambda: peer.begin([Part(text="before pause")]),
            lambda: peer.progress(1, 1),
            pause,
            lambda: peer.heartbeat(600),
            resume,
            lambda: peer.progress(700, 1),
            resumed_end,
        ]
        peer.run()
        self.assertEqual(
            ["701 BEGIN", "704 PAUSE", "701 BEGIN", "700-resumed\n700 INDEX MARK", "702 END"],
            peer.events,
        )

    def test_dead_peer_still_stops_and_closes_after_five_seconds(self) -> None:
        peer = ClockPeer()

        def lose_peer() -> None:
            peer.now = 7
            peer.engine.stopping.set()

        peer.steps = [
            peer.negotiate,
            lambda: peer.begin([Part(text="before transport loss")]),
            lambda: peer.progress(1, 1),
            lose_peer,
        ]
        peer.run()
        self.assertEqual(["701 BEGIN", "703 STOP"], peer.events)
        self.assertTrue(peer.closed)
        self.assertFalse(peer.engine.ready.is_set())
        # CANCEL stays queued for a restored peer; a silent one cannot acknowledge it.
        self.assertEqual(0, peer.cancel_ack_reads)
        self.assertTrue(any(message["type"] == "cancel" for message in peer.sent))


if __name__ == "__main__":
    unittest.main()
