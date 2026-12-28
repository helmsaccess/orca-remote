from __future__ import annotations

import os
import unittest
from unittest import mock

from orca_remote.speech_messages import Output, Voice
from orca_remote.voices import entries, find_voice, list_response, voice_labels

ANNA = Voice("anna-id", "Anna", "de-DE")
TOM = Voice("tom-id", "Tom", "en-US")


def output(*voices: Voice, languages: tuple[str, ...] = ("de-DE", "en-US")) -> Output:
    return Output(languages, voices, frozenset())


class _GermanTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {"LC_ALL": "de_DE.UTF-8"})
        patcher.start()
        self.addCleanup(patcher.stop)


class VoiceLabelTests(_GermanTests):
    def test_unique_names_have_no_technical_suffix(self) -> None:
        self.assertEqual(("Anna", "Tom"), voice_labels((ANNA, TOM)))

    def test_language_disambiguates_names_when_possible(self) -> None:
        voices = (Voice("one", "Anna", "de"), Voice("two", "Anna", "en"))
        self.assertEqual(("Anna (de)", "Anna (en)"), voice_labels(voices))

    def test_every_label_finds_its_own_voice(self) -> None:
        voices = (
            Voice("first", "Anna", "de"),
            Voice("second", "Anna", "de"),
            Voice("third", "Anna (de)", "de"),
            Voice("fourth", "Standardstimme", "de"),
            Voice("fifth", "NULL", "de"),
            Voice("id" * 256, "ä" * 256, "de"),
        )
        labels = voice_labels(voices)
        self.assertEqual(len(voices), len(set(labels)))
        self.assertFalse({"Standardstimme", "NULL"} & set(labels))
        for voice, label in zip(voices, labels, strict=True):
            self.assertLessEqual(len(label), 256)
            self.assertEqual(voice, find_voice(output(*voices), label, "de"))


class VoiceListTests(_GermanTests):
    def test_default_voice_comes_first_for_each_language(self) -> None:
        self.assertEqual(
            [
                ("Standardstimme", "de-DE", None),
                ("Anna", "de-DE", ANNA),
                ("Standardstimme", "en-US", None),
                ("Tom", "en-US", TOM),
            ],
            [(e.label, e.language, e.voice) for e in entries(output(TOM, ANNA))],
        )

    def test_region_that_only_a_voice_names_gets_its_default_voice_too(self) -> None:
        self.assertEqual(
            [("Standardstimme", "en"), ("Standardstimme", "en-US"), ("Tom", "en-US")],
            [(e.label, e.language) for e in entries(output(TOM, languages=("en",)))],
        )

    def test_without_languages_there_is_one_entry(self) -> None:
        for offered in (None, output(languages=())):
            self.assertEqual(
                "200-Standardstimme\tde\tnone\n200 OK VOICE LIST SENT",
                list_response(offered, "LIST VOICES"),
            )

    def test_name_of_the_default_voice_follows_the_language_of_the_computer(self) -> None:
        with mock.patch.dict(os.environ, {"LC_ALL": "en_US.UTF-8"}):
            self.assertIn("200-Default voice\ten\tnone", list_response(None, "LIST VOICES"))

    def test_language_filter_matches_region_and_underscore(self) -> None:
        result = list_response(output(ANNA, TOM), "LIST VOICES DE")
        self.assertIn("200-Anna\tde-DE\tnone", result)
        self.assertNotIn("Tom", result)
        self.assertEqual(result, list_response(output(ANNA, TOM), "LIST VOICES de_DE none"))

    def test_missing_locale_or_variant_reports_no_matching_voices(self) -> None:
        for command in ("LIST VOICES de-AT", "LIST VOICES de female", "LIST VOICES fr"):
            self.assertEqual("304 CANT LIST VOICES", list_response(output(ANNA), command))

    def test_malformed_commands_are_not_voice_queries(self) -> None:
        for command in ("LIST VOICESbogus", "LIST VOICES en none extra"):
            self.assertEqual("300 UNKNOWN COMMAND", list_response(None, command))


if __name__ == "__main__":
    unittest.main()
