from __future__ import annotations

import sys
import threading
import time
import types
import unittest
from unittest import mock

from orca_remote.client_output import SpeechdSpeaker, key_action
from orca_remote.client_voice import Group, Setting
from orca_remote.speech_settings import SpeechSettings, VoiceSet

CMD = 0x20000000


class KeyActionTests(unittest.TestCase):
    def test_brlapi_keys_map_to_braille_actions(self):
        for key, expected in (
            ({"type": CMD, "command": 0x17, "argument": 0}, ("pan_left", 0)),
            ({"type": CMD, "command": 0x18, "argument": 0}, ("pan_right", 0)),
            ({"type": CMD, "command": 0x01, "argument": 0}, ("line_up", 0)),
            ({"type": CMD, "command": 0x02, "argument": 0}, ("line_down", 0)),
            ({"type": CMD, "command": 0x1D, "argument": 0}, ("focus", 0)),
            ({"type": CMD, "command": 0x10000, "argument": 12}, ("route", 12)),
            ({"type": CMD, "command": 0x220000, "argument": 0x13}, ("dots", 0x13)),
            ({"type": CMD, "command": 0x220000, "argument": 0x100}, ("dots", 0)),
            ({"type": 0, "command": 0xFF00, "argument": 0x0D}, ("key", 1)),
            ({"type": 0, "command": 0xFF00, "argument": 0x08}, ("key", 3)),
        ):
            with self.subTest(key=key):
                self.assertEqual(expected, key_action(key))

    def test_other_keys_are_ignored(self):
        for key in (
            {"type": CMD, "command": 0x1F, "argument": 0},
            {"type": CMD, "command": 0x17, "argument": 1},
            {"type": 0, "command": 0, "argument": 0x61},
            {"type": 0x40000000, "command": 0, "argument": 0},
        ):
            with self.subTest(key=key):
                self.assertIsNone(key_action(key))


class _CommandError(Exception):
    pass


class _CommunicationError(Exception):
    pass


class _Client:
    """Records the SSIP commands and who sent them; one test speaks through it at a time."""

    voices = (("German", "de", None), ("English", "en", None))
    refused: frozenset[str] = frozenset()

    def __init__(self, name: str, component: str, user: str) -> None:
        self.calls: list[tuple[str, object]] = []
        self.threads: set[threading.Thread] = set()
        self.callbacks: list[object] = []
        self.gate = threading.Event()
        self.gate.set()
        self.lost = False

    def get_output_module(self) -> str:
        if self.lost:
            raise _CommunicationError
        return "default-module"

    def list_synthesis_voices(self) -> tuple[tuple[str, str, None], ...]:
        return self.voices

    def speak(self, text: str, callback: object, event_types: object) -> None:
        self._command("speak", text)
        self.callbacks.append(callback)

    def _command(self, name: str, value: object) -> None:
        self.threads.add(threading.current_thread())
        self.gate.wait(5)
        if self.lost:
            raise _CommunicationError
        self.calls.append((name, value))
        if name in self.refused:
            raise _CommandError(name)

    def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
        return lambda *args: self._command(name, args[0] if args else None)


def _speechd(client: type) -> types.ModuleType:
    module = types.ModuleType("speechd")
    module.SSIPClient = client
    module.SSIPCommandError = _CommandError
    module.SSIPDataError = type("SSIPDataError", (Exception,), {})
    module.SSIPCommunicationError = _CommunicationError
    module.SpawnError = type("SpawnError", (Exception,), {})
    module.Priority = types.SimpleNamespace(MESSAGE="message")
    module.DataMode = types.SimpleNamespace(SSML="ssml")
    module.CallbackType = types.SimpleNamespace(INDEX_MARK=1, END=2, CANCEL=3)
    return module


GERMAN = Setting("espeak-ng", "de", None, 75, 40, 45, 80)
TOM = Setting("espeak-ng", "en", "English", 73, 40, 45, 80)


def _wait(condition) -> bool:  # type: ignore[no-untyped-def]
    end = time.monotonic() + 5
    while not condition() and time.monotonic() < end:
        time.sleep(0.002)
    return bool(condition())


class SpeakerTests(unittest.TestCase):
    def speaker(self, client: type = _Client, settings: SpeechSettings | None = None):  # type: ignore[no-untyped-def]
        self.current = settings or SpeechSettings("espeak-ng", VoiceSet("de"))
        self.ends: list[tuple[str, bool]] = []
        self.marks: list[int] = []
        with mock.patch.dict(sys.modules, {"speechd": _speechd(client)}):
            speaker = SpeechdSpeaker(lambda: self.current, "de")
        speaker.client.calls.clear()
        speaker.client.threads.clear()
        return speaker

    def speak(self, speaker, setting: Setting, text: str = "text", kind: str | None = None):  # type: ignore[no-untyped-def]
        """The commands for one group, without the text."""
        commands = speaker.client.calls
        commands.clear()
        group = Group(setting, text, kind=kind)
        speaker.speak(group, self.marks.append, lambda gone: self.ends.append((text, gone)))
        last = {"key": "key", "character": "char"}.get(kind or "", "speak")
        self.assertTrue(_wait(lambda: (last, text) in commands))
        return commands[:-1]

    def test_first_group_sets_everything_language_first(self):
        speaker = self.speaker()
        self.assertEqual(
            [
                ("set_language", "en"),
                ("set_output_module", "espeak-ng"),
                ("set_synthesis_voice", "English"),
                ("set_rate", 46),
                ("set_pitch", -20),
                ("set_pitch_range", -10),
                ("set_volume", 60),
                ("set_punctuation", "none"),
                ("set_cap_let_recogn", "none"),
            ],
            self.speak(speaker, TOM),
        )
        self.assertEqual([], self.speak(speaker, TOM))
        self.assertNotIn(threading.current_thread(), speaker.client.threads)

    def test_module_is_set_after_a_language_and_to_leave_a_named_voice(self):
        speaker = self.speaker()
        self.speak(speaker, TOM)
        self.assertEqual(
            [("set_language", "de"), ("set_output_module", "espeak-ng"), ("set_rate", 50)],
            self.speak(speaker, GERMAN),
        )
        named = Setting("espeak-ng", "de", "German", 75, 40, 45, 80)
        self.assertEqual([("set_synthesis_voice", "German")], self.speak(speaker, named))
        self.assertEqual([("set_output_module", "espeak-ng")], self.speak(speaker, GERMAN))

    def test_without_a_module_the_one_speech_dispatcher_uses_is_kept(self):
        speaker = self.speaker(settings=SpeechSettings())
        self.assertEqual(
            ("set_output_module", "default-module"),
            self.speak(speaker, Setting(None, "de", None, 50, 50, 50, 100))[1],
        )

    def test_refused_value_does_not_stop_speech_and_is_sent_once(self):
        class Refusing(_Client):
            refused = frozenset(("set_synthesis_voice",))

        with mock.patch("sys.stderr"):
            speaker = self.speaker(Refusing)
            self.speak(speaker, TOM)
            self.assertEqual([], self.speak(speaker, TOM))

    def test_marks_and_ends_are_passed_on(self):
        speaker = self.speaker()
        self.speak(speaker, TOM)
        self.assertTrue(_wait(lambda: speaker.client.callbacks))
        callback = speaker.client.callbacks[0]
        callback(1, index_mark="7")
        callback(2)
        self.speak(speaker, TOM, "again")
        self.assertTrue(_wait(lambda: len(speaker.client.callbacks) == 2))
        speaker.client.callbacks[1](3)
        self.assertEqual([7], self.marks)
        self.assertEqual([("text", False), ("again", True)], self.ends)

    def test_character_and_key_end_when_they_are_handed_over(self):
        speaker = self.speaker()
        self.speak(speaker, GERMAN, "a", "character")
        self.speak(speaker, GERMAN, "Tab", "key")
        self.assertTrue(_wait(lambda: self.ends == [("a", False), ("Tab", False)]))

    def test_nobody_waits_for_a_speech_dispatcher_that_hangs_and_no_old_group_follows(self):
        speaker = self.speaker()
        self.speak(speaker, GERMAN)
        speaker.client.gate.clear()
        started = time.monotonic()
        for text in ("one", "two", "three"):
            speaker.speak(Group(GERMAN, text), self.marks.append, lambda _gone: None)
        self.assertTrue(_wait(lambda: len(speaker.orders) == 2))
        speaker.cancel()
        speaker.speak(Group(GERMAN, "new"), self.marks.append, lambda _gone: None)
        self.assertLess(time.monotonic() - started, 1)
        speaker.client.calls.clear()
        speaker.client.gate.set()
        self.assertTrue(_wait(lambda: ("speak", "new") in speaker.client.calls))
        # The group handed over at the moment of the cancel is cancelled with it.
        self.assertEqual(
            [("speak", "one"), ("cancel", None), ("speak", "new")], speaker.client.calls
        )

    def test_another_module_of_the_screen_reader_brings_its_voices(self):
        speaker = self.speaker()
        self.assertEqual(("de", "en"), speaker.output().languages)
        self.assertIs(speaker.output(), speaker.output())
        speaker.refresh()
        speaker.client.voices = (("Audrey", "fr-FR", None),)
        self.current = SpeechSettings("other", VoiceSet("fr"))
        speaker.refresh()
        self.assertTrue(_wait(lambda: speaker.output().languages == ("fr-FR",)))
        self.assertEqual([("set_output_module", "other")], speaker.client.calls)

    def test_lost_connection_ends_the_text_and_the_next_one_speaks_again(self):
        speaker = self.speaker()
        old = speaker.client
        old.lost = True
        with mock.patch("sys.stderr"):
            speaker.speak(
                Group(TOM, "lost"), self.marks.append, lambda gone: self.ends.append(("lost", gone))
            )
            self.assertTrue(_wait(lambda: self.ends == [("lost", True)]))
        self.assertIsNot(old, speaker.client)
        self.assertIn(("set_synthesis_voice", "English"), self.speak(speaker, TOM))

    def test_refresh_finds_a_restart_ends_what_was_spoken_and_brings_the_voices(self):
        speaker = self.speaker()
        self.speak(speaker, GERMAN, "one")
        self.speak(speaker, GERMAN, "two")
        speaker.client.lost = True
        with (
            mock.patch("sys.stderr"),
            mock.patch.object(_Client, "voices", (("Audrey", "fr-FR", None),)),
        ):
            speaker.refresh()
            self.assertTrue(_wait(lambda: speaker.output().languages == ("fr-FR",)))
        self.assertEqual([("one", True), ("two", True)], self.ends)


if __name__ == "__main__":
    unittest.main()
