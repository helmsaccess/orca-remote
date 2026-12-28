from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from orca_remote.speech_settings import (
    SettingsFile,
    SpeechOptions,
    SpeechSettings,
    VoiceSet,
    module_from_orca,
    parse_settings,
    voice_from_orca,
    write_settings,
)

SLOW = SpeechSettings(primary=VoiceSet(rate=10))
FAST = SpeechSettings(primary=VoiceSet(rate=20))


class FromOrcaTests(unittest.TestCase):
    def test_orcas_scales_become_those_of_the_protocol(self):
        voice = {
            "rate": 73,
            "average-pitch": 4.0,
            "pitch-range": 4.5,
            "gain": 8.0,
            "family": {"name": "Tom", "lang": "en", "dialect": "US"},
        }
        self.assertEqual(
            VoiceSet("en-US", "Tom", 73, 40, 45, 80), voice_from_orca(voice, VoiceSet(), True)
        )

    def test_missing_values_come_from_the_base_but_no_voice(self):
        base = VoiceSet("de", "Anna", 75, 40, 45, 80)
        self.assertEqual(
            VoiceSet("de", None, 30, 40, 45, 80), voice_from_orca({"rate": 30}, base, True)
        )

    def test_values_outside_orcas_scales_are_limited(self):
        voice = voice_from_orca({"rate": 250, "average-pitch": -3.0}, VoiceSet(), True)
        self.assertEqual((100, 0), (voice.rate, voice.pitch))

    def test_a_voice_of_another_speech_server_is_not_named(self):
        self.assertIsNone(module_from_orca("Spiel", "org.espeak.Speech.Provider"))
        voice = voice_from_orca({"family": {"name": "x", "lang": "de"}}, VoiceSet(), False)
        self.assertEqual(("de", None), (voice.language, voice.voice))

    def test_module(self):
        self.assertEqual("espeak-ng", module_from_orca("Speech Dispatcher", "espeak-ng"))
        for synthesizer in ("", None, "a\nb", "orca-remote"):
            with self.subTest(synthesizer=synthesizer):
                self.assertIsNone(module_from_orca("Speech Dispatcher", synthesizer))


class OptionTests(unittest.TestCase):
    SETTINGS = SpeechSettings(
        "espeak-ng", VoiceSet("de", "Anna", 75), {"en": VoiceSet("en", "Tom", 73, 40)}, "en"
    )

    def test_values_replace_those_of_every_set(self):
        self.assertEqual(self.SETTINGS, SpeechOptions().over(self.SETTINGS))
        changed = SpeechOptions(voice="Markus", rate=30).over(self.SETTINGS)
        self.assertEqual(VoiceSet("de", "Markus", 30), changed.primary)
        self.assertEqual({"en": VoiceSet("en", "Tom", 30, 40)}, changed.sets)
        self.assertEqual("en", changed.chosen)

    def test_another_module_does_not_keep_the_voices(self):
        changed = SpeechOptions(module="flite").over(self.SETTINGS)
        self.assertEqual("flite", changed.module)
        self.assertEqual((None, None), (changed.primary.voice, changed.sets["en"].voice))
        changed = SpeechOptions(module="flite", voice="slt").over(self.SETTINGS)
        self.assertEqual("slt", changed.primary.voice)


class SettingsFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "speech.json"

    def test_written_settings_are_read_back_from_a_private_file(self):
        settings = SpeechSettings(
            "espeak-ng",
            VoiceSet("de", "German (Germany)+max", 75, 40, 45, 80),
            {"en": VoiceSet("en", None, 73)},
            "en",
        )
        write_settings(self.path, settings)
        self.assertEqual(0o600, self.path.stat().st_mode & 0o777)
        self.assertEqual([self.path.name], os.listdir(self.path.parent))
        self.assertEqual(settings, SettingsFile(self.path).current())

    def test_a_replaced_file_is_read_again(self):
        source = SettingsFile(self.path)
        self.assertIsNone(source.current())
        write_settings(self.path, SLOW)
        self.assertEqual(SLOW, source.current())
        write_settings(self.path, FAST)
        self.assertEqual(FAST, source.current())
        self.path.unlink()
        self.assertIsNone(source.current())

    def test_an_unchanged_file_is_not_read_again(self):
        write_settings(self.path, SLOW)
        source = SettingsFile(self.path)
        first = source.current()
        self.assertIs(first, source.current())

    def test_a_file_others_can_write_or_read_is_not_used(self):
        write_settings(self.path, SLOW)
        os.chmod(self.path, 0o644)
        self.assertIsNone(SettingsFile(self.path).current())

    def test_a_symbolic_link_is_not_followed(self):
        target = self.path.with_name("target.json")
        write_settings(target, SLOW)
        self.path.symlink_to(target)
        self.assertIsNone(SettingsFile(self.path).current())

    def test_content_that_is_not_a_settings_file_is_not_used(self):
        for text in ("", "[]", "{", '{"module": "x", "other": 1}', "x" * 70000):
            with self.subTest(text=text[:20]):
                self.path.unlink(missing_ok=True)
                fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w") as handle:
                    handle.write(text)
                self.assertIsNone(SettingsFile(self.path).current())

    def test_values_outside_the_scale_and_unsafe_names_are_not_used(self):
        good = json.dumps(asdict(SLOW))
        self.assertEqual(SLOW, parse_settings(good))
        for old, new in (
            ('"rate": 10', '"rate": 500'),
            ('"rate": 10', '"rate": true'),
            ('"voice": null', '"voice": "a\\nb"'),
            ('"sets": {}', '"sets": []'),
        ):
            with self.subTest(new=new):
                self.assertIn(old, good)
                self.assertIsNone(parse_settings(good.replace(old, new)))


if __name__ == "__main__":
    unittest.main()
