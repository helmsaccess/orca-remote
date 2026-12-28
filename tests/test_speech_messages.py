"""The shared examples of messages, lines and calculations (tests/protocol)."""

from __future__ import annotations

import json
import unittest

from orca_remote.client_voice import FEATURES, Catalog, Planner, describe
from orca_remote.host_speech import request
from orca_remote.runtime import GlobalValues
from orca_remote.speech_messages import (
    MAX_VOICES,
    Break,
    Mark,
    Offsets,
    Output,
    Phonemes,
    Speak,
    Text,
    encode_message,
    parse_client_message,
    parse_host_message,
)
from orca_remote.speech_rules import find_language, heard, percent, ssip
from orca_remote.speech_settings import SpeechSettings, VoiceSet
from orca_remote.utterance import Part
from orca_remote.wire import (
    SPEECH_CHANNEL,
    Framer,
    JsonFrame,
    ProtocolError,
    VersionMismatch,
    parse_hello,
)
from tests.protocol import examples

MESSAGES = examples.load("messages")
CALCULATION = examples.load("calculation")
PARSERS = {"client": parse_client_message, "host": parse_host_message}


def read(example: dict) -> dict:
    """The object of an example, which is not the first of its connection."""
    (_first, frame) = Framer().feed(b"{}\n" + examples.line(example))
    assert isinstance(frame, JsonFrame)
    return frame.fields


class MessageTests(unittest.TestCase):
    def test_valid_messages_are_read_and_written_back(self):
        for side, parse in PARSERS.items():
            for example in MESSAGES[side]["valid"]:
                with self.subTest(side=side, name=example["name"]):
                    message = parse(read(example))
                    written = json.loads(encode_message(message))
                    self.assertEqual(example.get("canonical", example["message"]), written)
                    self.assertEqual(message, parse(written))

    def test_invalid_messages_are_refused(self):
        for side, group in (
            ("client", "invalid"),
            ("host", "invalid"),
            ("host", "invalid_without_attributes"),
        ):
            for example in MESSAGES[side][group]:
                with (
                    self.subTest(side=side, name=example["name"]),
                    self.assertRaises(ProtocolError),
                ):
                    PARSERS[side](read(example))

    def test_first_message(self):
        for example in MESSAGES["hello"]:
            with self.subTest(name=example["name"]):
                try:
                    (frame,) = Framer().feed(examples.line(example))
                    parse_hello(frame.fields, SPEECH_CHANNEL)
                    result = "accepted"
                except VersionMismatch as error:
                    result = "peer is newer" if error.peer_is_newer else "peer is older"
                except ProtocolError:
                    result = "protocol error"
                self.assertEqual(example["result"], result)

    def test_errors_do_not_contain_the_message(self):
        with self.assertRaises(ProtocolError) as caught:
            parse_host_message({"type": "secret text"})
        self.assertNotIn("secret", str(caught.exception))


class CalculationTests(unittest.TestCase):
    def test_scales(self):
        for value, result in CALCULATION["percent"]:
            self.assertEqual(result, percent(value), value)
        for value, result in CALCULATION["ssip"]:
            self.assertEqual(result, ssip(value), value)
        for value in range(101):
            self.assertEqual(value, percent(ssip(value)))

    def test_offset_that_the_host_sends(self):
        nothing = Output((), (), frozenset())
        for case in CALCULATION["host_offsets"]:
            for setting, name in (
                ("rate", "rate"),
                ("pitch", "pitch"),
                ("pitch_range", "range"),
                ("volume", "volume"),
            ):
                with self.subTest(case["name"], value=name):
                    saved = GlobalValues(**{name: case["saved"]})
                    sent = {"volume": "100", setting: str(case["sent"])}
                    by = request("SPEAK", [Part(text="x")], sent, nothing, saved).message.by
                    self.assertEqual(Offsets(**{name: case["by"]}), by)

    def test_value_that_is_heard(self):
        for case in CALCULATION["heard"]:
            with self.subTest(case):
                self.assertEqual(case["result"], heard(case["local"], *case["offsets"]))

    def test_languages(self):
        for case in CALCULATION["languages"]:
            with self.subTest(case):
                self.assertEqual(case["used"], find_language(case["wanted"], case["known"]))

    def test_choice_of_voice_and_values(self):
        choice = CALCULATION["voice_choice"]
        catalog = Catalog(tuple((name, language, "none") for name, language in choice["voices"]))
        for case in choice["cases"]:
            with self.subTest(case["name"]):
                settings = SpeechSettings(
                    "synthesizer",
                    VoiceSet(**case["primary"]),
                    {name: VoiceSet(**values) for name, values in case.get("sets", {}).items()},
                    case.get("chosen"),
                )
                message = Speak(1, (Text("text"),), case["lang"], case.get("voice"))
                (group,) = Planner(settings, catalog, "de").plan(message)
                used = group.setting
                self.assertEqual(case["used"], [used.language, used.voice, used.rate])


SETTINGS = SpeechSettings(
    "synthesizer",
    VoiceSet("de", None, 75, 40, 45, 80),
    {"en": VoiceSet("en", "Tom", 73, 40, 45, 80)},
)
CATALOG = Catalog((("Anna", "de-DE", None), ("Tom", "en-US", None)))


def plan(*parts, **fields):
    return Planner(SETTINGS, CATALOG, "de").plan(Speak(1, parts, **fields))


class GroupTests(unittest.TestCase):
    def test_parts_with_the_same_result_share_a_group(self):
        groups = plan(
            Mark(1),
            Text("Das Wort "),
            Text("house", "en"),
            Mark(2),
            Text(" bedeutet "),
            Text("Haus.", "de"),
            language="de",
            by=Offsets(rate=10),
        )
        self.assertEqual(
            [
                ('<speak><mark name="1"/>Das Wort </speak>', "de-DE", None, 85, (1,)),
                ('<speak>house<mark name="2"/></speak>', "en-US", "Tom", 83, (2,)),
                ("<speak> bedeutet Haus.</speak>", "de-DE", None, 85, ()),
            ],
            [(g.text, g.setting.language, g.setting.voice, g.setting.rate, g.marks) for g in groups],
        )

    def test_offset_of_a_part_adds_to_the_one_of_the_utterance(self):
        groups = plan(Text("a", by=Offsets(pitch=30)), Text("b"), by=Offsets(pitch=-50, volume=30))
        self.assertEqual([20, 0], [group.setting.pitch for group in groups])
        self.assertEqual([100, 100], [group.setting.volume for group in groups])

    def test_ssml_only_marks_pauses_and_spelling(self):
        (group,) = plan(
            Text("<a & b>"), Break(200), Text("abc", characters=True), Phonemes("haʊs", "house")
        )
        self.assertEqual(
            '<speak>&lt;a &amp; b&gt;<break time="200ms"/>'
            '<say-as interpret-as="characters">abc</say-as>house</speak>',
            group.text,
        )

    def test_nothing_audible_gives_no_group(self):
        self.assertEqual([], plan(Mark(1), Text(" \n"), Break(10), Phonemes("a", ""), Mark(2)))

    def test_character_is_plain_text_and_may_be_a_space(self):
        (group,) = plan(Text(" "), kind="character", capitals="icon", punctuation="all")
        self.assertEqual((" ", "character"), (group.text, group.kind))
        self.assertEqual(("icon", "all"), (group.setting.capitals, group.setting.punctuation))

    def test_only_the_parts_after_a_mark(self):
        message = Speak(1, (Text("a"), Mark(3), Text("b"), Mark(4)))
        (group,) = Planner(SETTINGS, CATALOG, "de").plan(message, after=3)
        self.assertEqual(('<speak>b<mark name="4"/></speak>', (4,)), (group.text, group.marks))

    def test_log_names_values_and_replacements_but_no_text(self):
        message = Speak(1, (Text("secret"),), "en", "Samantha", Offsets(rate=-10))
        line = Planner(SETTINGS, CATALOG, "de").explain(message)
        self.assertIn("lang en: en-US, voice Tom, rate 73-10=63", line)
        self.assertIn("voice Samantha not used", line)
        self.assertNotIn("secret", line)


class OutputTests(unittest.TestCase):
    def test_language_of_the_global_voice_comes_first(self):
        catalog = Catalog((("Tom", "en_US", None), ("Anna", "de-DE", None), ("X", None, None)))
        output = describe(catalog, "de")
        self.assertEqual(("de-DE", "en-US"), output.languages)
        self.assertEqual(["Tom", "Anna"], [voice.identifier for voice in output.voices])
        self.assertEqual(FEATURES, output.features)
        self.assertEqual(output, parse_client_message(json.loads(encode_message(output))))

    def test_synthesizer_without_voices(self):
        self.assertEqual(((), ()), (describe(Catalog(), "de").languages, describe(Catalog(), "de").voices))

    def test_long_list_loses_its_sound_variants_first_and_no_language(self):
        listed = tuple(
            (name, f"l{number}", variant)
            for number in range(100)
            for name, variant in ((f"v{number}", "none"), *((f"v{number}+{n}", str(n)) for n in range(11)))
        )
        output = describe(Catalog(listed), "l5")
        self.assertEqual([f"v{number}" for number in range(100)], [v.name for v in output.voices])
        self.assertEqual(100, len(output.languages))
        output = describe(Catalog(tuple((f"v{n}", f"l{n % 300}", None) for n in range(2000))), "l5")
        self.assertEqual((MAX_VOICES, 300), (len(output.voices), len(output.languages)))


if __name__ == "__main__":
    unittest.main()
