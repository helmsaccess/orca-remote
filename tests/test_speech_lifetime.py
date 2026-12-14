"""Virtual-time worker regressions for legal long speech and bounded peer loss."""

from __future__ import annotations

import json
import unittest
from collections.abc import Callable
from unittest.mock import patch

from orca_remote.engine import Engine
from orca_remote.protocol import encode
from orca_remote.utterance import Part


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
        cancels = [message for message in self.sent if message["type"] == "cancel"]
        assert cancels and type(cancels[-1]["utterance"]) is int
        return encode("index", index=0, utterance=cancels[-1]["utterance"])

    def close(self) -> None:
        self.closed = True

    def heartbeat(self, at: float) -> bytes:
        self.now = at
        return encode("attribute_value", attribute="speechSessionReady", value=True)

    def negotiate(self) -> bytes:
        return (
            encode("protocol_version", version=2, channel="NVDA-SPEECH")
            + encode("attribute_value", attribute="speechUtteranceIds", value=True)
            + encode("attribute_value", attribute="supportedCommands", value=[])
            + self.heartbeat(0)
        )

    def begin(self, parts: list[Part]) -> bytes:
        assert self.engine.speak(parts)
        return self.heartbeat(self.now)

    def index(self, at: float, value: int, *, finish: bool = False) -> bytes:
        data = self.heartbeat(at) + encode("index", index=value, utterance=self.engine.utterance_id)
        if finish:
            self.engine.stopping.set()
        return data

    def run(self) -> None:
        with patch("orca_remote.engine.time.monotonic", side_effect=lambda: self.now):
            self.engine._run()


class SpeechLifetimeTests(unittest.TestCase):
    def test_markless_text_can_finish_after_120_seconds(self) -> None:
        peer = ClockPeer()
        peer.steps = [
            peer.negotiate,
            lambda: peer.begin([Part(text="one unbroken text part")]),
            lambda: peer.index(1, peer.engine.utterance_id),
            lambda: peer.heartbeat(130),
            lambda: peer.index(250, peer.engine.end_index, finish=True),
        ]
        peer.run()
        self.assertEqual(["701 BEGIN", "702 END"], peer.events)
        self.assertFalse(any(message["type"] == "cancel" for message in peer.sent))
        self.assertTrue(peer.closed)

    def test_marked_progress_and_end_can_span_multiple_minutes(self) -> None:
        peer = ClockPeer()

        def mark(name: str, at: float) -> bytes:
            index = next(index for index, value in peer.engine.active.items() if value == name)
            return peer.index(at, index)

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
            lambda: peer.index(1, peer.engine.utterance_id),
            lambda: mark("one", 110),
            lambda: mark("two", 220),
            lambda: peer.index(330, peer.engine.end_index, finish=True),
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
            active.append(bool(peer.engine.end_index))
            self.assertFalse(peer.engine.speak([Part(text="cannot overtake active speech")]))
            peer.engine.stop()
            return peer.heartbeat(601)

        peer.steps = [
            peer.negotiate,
            lambda: peer.begin([Part(text="stalled or long")]),
            lambda: peer.index(1, peer.engine.utterance_id),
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
            old.append(peer.engine.utterance_id)
            peer.engine.stop(paused=True)
            return peer.heartbeat(130)

        def resume() -> bytes:
            self.assertEqual(0, peer.engine.end_index)
            return peer.begin(
                [Part(text="dispatcher replays remaining context"), Part(mark="resumed")]
            )

        def resumed_end() -> bytes:
            mark = next(i for i, name in peer.engine.active.items() if name == "resumed")
            return (
                peer.index(701, mark)
                + encode("index", index=0, utterance=old[0])
                + peer.index(701, peer.engine.end_index, finish=True)
            )

        peer.steps = [
            peer.negotiate,
            lambda: peer.begin([Part(text="before pause")]),
            lambda: peer.index(1, peer.engine.utterance_id),
            pause,
            lambda: peer.heartbeat(600),
            resume,
            lambda: peer.index(700, peer.engine.utterance_id),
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
            lambda: peer.index(1, peer.engine.utterance_id),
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
