"""What the host extension does for the voice of a session, with stand-ins for Orca."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from orca_remote.runtime import GlobalValues, GlobalVoiceFile, RuntimeStatus
from tests.test_session_extension_support import SpeechManager, _NewCommand, _orca_modules

ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = {"rate": 50, "pitch": 5.0, "pitch-range": 5.0, "volume": 10.0}


class _Layer:
    """Gio.Settings of one profile's global voice."""

    def __init__(self, values: dict[str, float]) -> None:
        self.values = values

    def get_user_value(self, key: str) -> object:
        return self.values.get(key)

    def get_value(self, key: str) -> object:
        return types.SimpleNamespace(unpack=lambda: self.values.get(key, DEFAULTS[key]))


class _Manager(SpeechManager):
    def __init__(self) -> None:
        super().__init__()
        self.profile = "default"
        self.stored: dict[str, dict[str, float]] = {"default": {}, "work": {}}
        self.now = [50, 5.0, 5.0, 10.0]
        self.registry = types.SimpleNamespace(
            get_active_profile=lambda: self.profile,
            voice_set_sub_path=lambda kind: f"voice-sets/primary/{kind}",
            get_settings=lambda _schema, profile, _path: _Layer(self.stored[profile]),
        )
        for index, name in enumerate(("rate", "pitch", "pitch_range", "volume")):
            setattr(self, "get_" + name, lambda index=index: self.now[index])


class _Controller:
    def __init__(self, manager: _Manager) -> None:
        self.manager = manager
        self.said: list[str] = []
        self.selected: list[object] = []

    def get_value_internal(self, _module: str, _name: str) -> object:
        return self.manager.synthesizer

    def set_value_internal(self, _module: str, _name: str, value: object) -> bool:
        self.selected.append(value)
        return True

    def present_message_internal(self, text: str) -> None:
        self.said.append(text)


class ControlExtensionTests(unittest.TestCase):
    def setUp(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "orca_package_builder", ROOT / "tools/build-extension.py"
        )
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        package = tempfile.TemporaryDirectory()
        self.addCleanup(package.cleanup)
        builder.copy_gui_adapters(ROOT / "src/orca_remote", Path(package.name))
        self.runtime = tempfile.TemporaryDirectory()
        self.addCleanup(self.runtime.cleanup)
        environment = {"XDG_RUNTIME_DIR": self.runtime.name, "DISPLAY": ":200"}
        name = "orca_user_extension_control_test"
        parent = types.ModuleType(name)
        parent.__path__ = [package.name]
        modules = _orca_modules(_NewCommand)
        self.manager = _Manager()
        self.manager.synthesizer = "orca-remote"
        modules["orca.speech_manager"].manager = self.manager
        modules["orca.keybindings"].ORCA_SHIFT_MODIFIER_MASK = 257
        modules["orca.debug"].LEVEL_WARNING = 1
        modules["orca.debug"].print_message = lambda *args: self.fail(args)
        for patcher in (
            mock.patch.dict(sys.modules, {name: parent, **modules}),
            mock.patch.dict(os.environ, environment),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        spec = importlib.util.spec_from_file_location(
            name + ".control", ROOT / "orca_extension/orca_remote_control.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.GLib.timeout_add = lambda _milliseconds, _function: 1
        module.GLib.source_remove = lambda _source: None
        module.GLib.Error = OSError
        self.extension = module.OrcaRemoteControl()
        self.controller = self.extension.controller = _Controller(self.manager)
        self.extension.settings = types.SimpleNamespace(
            get=lambda name, default=None: False if name == "remote_braille" else default,
            set=lambda _name, _value: True,
        )
        self.status = RuntimeStatus()
        self.status.publish(True, 1)
        self.voice = GlobalVoiceFile()
        self.extension.on_ready()
        self.addCleanup(self.extension.on_shutdown)

    def test_saved_values_are_written_before_the_text_and_removed_at_the_end(self):
        self.manager.stored["default"] = {"rate": 47, "volume": 8.0}
        # A key press changes what Orca speaks with, not what is saved.
        self.manager.now[0] = 57
        self.extension.on_speech_output(None)
        self.assertEqual(GlobalValues(-6, 0, 0, 60), self.voice.read())
        self.manager.profile = "work"
        self.manager.stored["work"] = {"rate": 60}
        self.extension.on_speech_output(None)
        self.assertEqual(GlobalValues(20, 0, 0, 60), self.voice.read())
        self.extension.on_shutdown()
        self.assertIsNone(self.voice.read())

    def test_a_saved_change_is_explained_after_orcas_own_message(self):
        self.extension.on_speech_output(None)
        self.manager.stored["default"] = {"rate": 60}
        self.extension.on_speech_output(None)
        self.assertEqual([], self.controller.said)
        self.extension._tick()
        self.extension._tick()
        notice = "The global voice set of this computer is not used in the session."
        self.assertEqual([notice], self.controller.said)
        self.manager.sets = {"en": {}}
        self.manager.stored["default"] = {"rate": 65}
        self.extension.on_speech_output(None)
        self.extension._tick()
        self.assertEqual(
            notice + " Languages with their own voice set now sound different.",
            self.controller.said[1],
        )

    def test_another_profile_and_local_speech_need_no_explanation(self):
        self.extension.on_speech_output(None)
        self.manager.stored["work"] = {"rate": 60}
        self.manager.profile = "work"
        self.extension.on_speech_output(None)
        self.manager.synthesizer = "espeak-ng"
        self.manager.stored["work"] = {"rate": 70}
        self.extension.on_speech_output(None)
        self.extension._explain_stored_values()
        self.assertEqual([], self.controller.said)

    def test_new_voices_of_the_client_make_orca_ask_for_them(self):
        self.extension._tick()
        self.controller.selected.clear()
        self.extension._tick()
        self.assertEqual([], self.controller.selected)
        self.status.publish(True, 2)
        self.extension._tick()
        self.assertEqual(["orca-remote"], self.controller.selected)

    def test_status_names_the_offsets_and_a_set_with_a_voice_of_another_language(self):
        self.manager.stored["default"] = {"rate": 47}
        self.manager.now = [57, 4.5, 5.0, 10.0]
        self.manager.sets = {
            "en": {"family": {"lang": "de"}},
            "fr": {"family": {"lang": "fr"}},
            "it": {},
        }
        self.extension.report_status()
        self.assertEqual(
            [
                ("Speech: connected computer. "
                    "Rate: plus 10 compared with the connected computer. "
                    "Pitch: minus 5 compared with the connected computer. "
                    "The voice set <en> contains a voice for another language. "
                    "The braille display of the connected computer is turned off.")
            ],
            self.controller.said,
        )


if __name__ == "__main__":
    unittest.main()
