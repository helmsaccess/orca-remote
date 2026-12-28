"""The shared examples of the course of an utterance (tests/protocol/lifecycle.json)."""

from __future__ import annotations

import json
import re
import unittest

from orca_remote.client_protocol import SpeechClient
from orca_remote.client_voice import Catalog, Group, Planner
from orca_remote.engine import Engine
from orca_remote.host_speech import request
from orca_remote.runtime import GlobalValues
from orca_remote.speech_messages import Output, parse_client_message
from orca_remote.speech_settings import SpeechSettings, VoiceSet
from orca_remote.utterance import Part
from orca_remote.wire import SPEECH_CHANNEL, Framer, ProtocolError, hello
from tests.protocol import examples

LIFECYCLE = examples.load("lifecycle")


class Synthesizer:
    """A speaker that keeps every order until the test reports something about it."""

    def __init__(self) -> None:
        self.orders: list[tuple[str, Group, object, object]] = []
        self.cancels = 0
        self.described = Output(("de",), (), frozenset())
        self.catalog = Catalog((("Anna", "de", None), ("Tom", "en", None)))

    def output(self) -> Output:
        return self.described

    def refresh(self) -> None:
        pass

    def planner(self) -> Planner:
        return Planner(SpeechSettings(primary=VoiceSet("de")), self.catalog, "de")

    def speak(self, group, on_mark, on_end) -> None:
        self.orders.append((re.sub("<[^>]*>", "", group.text), group, on_mark, on_end))

    def cancel(self) -> None:
        self.cancels += 1

    def event(self, step: dict) -> None:
        on_mark, on_end = next(o[2:] for o in reversed(self.orders) if o[0] == step["text"])
        if "mark" in step:
            on_mark(step["mark"])
        else:
            on_end(step["event"] == "stopped")


class ClientTests(unittest.TestCase):
    def test_examples(self):
        for example in LIFECYCLE["client"]:
            with self.subTest(example["name"]):
                self.run_example(example["steps"])

    def run_example(self, steps: list[dict]) -> None:
        sent: list[dict] = []
        synthesizer = Synthesizer()
        client = SpeechClient(lambda data: sent.append(json.loads(data)), synthesizer)
        client.start()
        client.feed(hello(SPEECH_CHANNEL))
        self.assertEqual(["protocol_version", "output"], [message["type"] for message in sent])
        for step in steps:
            for number in range(1, step.get("repeat", 1) + 1):
                self.run_step(client, synthesizer, sent, examples.numbered(step, number))

    def run_step(self, client, synthesizer, sent, step) -> None:
        sent.clear()
        orders, cancels = len(synthesizer.orders), synthesizer.cancels
        if "host" in step:
            data = json.dumps(step["host"]).encode() + b"\n"
            if step.get("protocol_error"):
                with self.assertRaises(ProtocolError):
                    client.feed(data)
                return
            client.feed(data)
        elif "synthesizer" in step:
            synthesizer.event(step["synthesizer"])
        elif "output" in step:
            # Found when the host asks the next time.
            synthesizer.described = parse_client_message(step["output"])
            client.feed(b'{"type": "ping"}\n')
            self.assertEqual({"type": "pong"}, sent.pop(0))
        else:
            client.close()
        self.assertEqual(step.get("client", []), sent, step)
        spoken = [order[0] for order in synthesizer.orders[orders:]]
        self.assertEqual(step.get("speaks_again", step.get("speaks", [])), spoken, step)
        if step.get("silenced"):
            self.assertGreater(synthesizer.cancels, cancels, step)


class Channel:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    def write(self, data: bytes) -> None:
        self.messages.append(json.loads(data))


REPORTS = {
    "701 BEGIN": "begin",
    "702 END": "end",
    "703 STOP": "stopped",
    "704 PAUSE": "paused",
}


class HostTests(unittest.TestCase):
    """The module's engine without its thread: each step is written and read at once."""

    def setUp(self) -> None:
        self.events: list[str] = []
        self.engine = Engine(lambda: self.channel, self.events.append)
        self.channel = Channel()
        self.framer = Framer()
        self.numbers: dict[str, int] = {}
        self.receive(b"\x11" + hello(SPEECH_CHANNEL))
        self.receive({"type": "output", "languages": ["de"], "voices": [], "features": []})
        self.channel.messages.clear()

    def receive(self, message: dict | bytes) -> None:
        data = message if isinstance(message, bytes) else json.dumps(message).encode() + b"\n"
        self.engine._feed(self.channel, self.framer, data)

    def speak(self, marks: list[str], kind: str = "SPEAK") -> None:
        parts = [Part(text="text")]
        for mark in marks:
            parts += [Part(mark=mark), Part(text="text")]
        wanted = request(kind, parts, {}, self.engine.output, GlobalValues())
        self.assertIsNotNone(self.engine.speak(wanted))
        self.engine._send(self.channel)
        self.numbers.update({name: number for number, name in wanted.marks})

    def test_examples(self):
        for example in LIFECYCLE["host"]:
            with self.subTest(example["name"]):
                self.setUp()
                for step in example["steps"]:
                    self.run_step(step)

    def run_step(self, step: dict) -> None:
        self.events.clear()
        if "speak" in step:
            self.speak(step["speak"]["marks"])
            self.assertEqual(step["speak"]["utterance"], self.channel.messages[-1]["utterance"])
        elif "cancel" in step:
            self.engine.stop()
            self.engine._send(self.channel)
            self.assertEqual({"type": "cancel"}, self.channel.messages[-1])
        elif "closed" in step:
            self.engine._disconnect()
        else:
            message = dict(step["client"])
            if "mark" in message:
                message["mark"] = self.numbers.get(message["mark"], message["mark"])
            if step.get("protocol_error"):
                with self.assertRaises(ProtocolError):
                    self.receive(message)
                return
            self.receive(message)
        self.assertEqual(step.get("reports", []), [self.report(event) for event in self.events])

    def report(self, event: str) -> str:
        if event.startswith("700-"):
            return "mark " + event.split("\n")[0][4:]
        return REPORTS[event]

    def test_own_first_mark_reports_only_the_beginning(self):
        self.speak(["a"])
        self.assertEqual({"mark": 1}, self.channel.messages[-1]["parts"][0])
        self.receive({"type": "progress", "utterance": 1, "mark": 1})
        self.assertEqual(["701 BEGIN"], self.events)

    def test_long_text_is_one_utterance_for_speech_dispatcher(self):
        long = "Wort " * 20000
        parts = [Part(text="x"), Part(mark="a"), Part(text=long), Part(mark="b"), Part(text="y")]
        wanted = request("SPEAK", parts, {}, self.engine.output, GlobalValues())
        self.engine.speak(wanted)
        self.engine._send(self.channel)
        self.assertEqual([1], [m["utterance"] for m in self.channel.messages])
        self.receive({"type": "done", "utterance": 1, "reason": "end"})
        self.engine._send(self.channel)
        self.assertEqual([1, 2], [m["utterance"] for m in self.channel.messages])
        self.assertEqual(["begin", "mark a"], [self.report(event) for event in self.events])
        self.receive({"type": "done", "utterance": 2, "reason": "end"})
        self.assertEqual(["mark b", "end"], [self.report(event) for event in self.events[2:]])

    def test_character_has_no_mark(self):
        self.speak([], "CHAR")
        self.assertEqual([{"text": "text"}], self.channel.messages[-1]["parts"])
        self.receive({"type": "done", "utterance": 1, "reason": "end"})
        self.assertEqual(["701 BEGIN", "702 END"], self.events)

    def test_pause_of_speech_dispatcher_is_a_cancel(self):
        self.speak(["a"])
        self.engine.stop(paused=True)
        self.engine._send(self.channel)
        self.assertEqual({"type": "cancel"}, self.channel.messages[-1])
        self.assertEqual(["701 BEGIN", "704 PAUSE"], self.events)

    def test_stop_also_silences_a_character_that_is_done(self):
        self.speak([], "KEY")
        self.receive({"type": "done", "utterance": 1, "reason": "end"})
        self.events.clear()
        self.engine.stop()
        self.engine._send(self.channel)
        self.assertEqual({"type": "cancel"}, self.channel.messages[-1])
        self.assertEqual([], self.events)


if __name__ == "__main__":
    unittest.main()
