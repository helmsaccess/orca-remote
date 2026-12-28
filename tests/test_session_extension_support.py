"""The session extension with an Orca that lacks the interface the client role needs."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


class _Extension:
    def __init__(self) -> None:
        self.controller = None


class _Preference:
    @staticmethod
    def info(message: str) -> str:
        return message


class SpeechManager:
    """Orca's speech manager and settings registry as far as the extensions read them."""

    def __init__(self) -> None:
        self.server = "Speech Dispatcher"
        self.synthesizer = "espeak-ng"
        self.voice: dict[str, object] = {"rate": 50}
        self.sets: dict[str, dict[str, object]] = {}
        self.active = "primary"
        self.runtime: dict[tuple[str, str], object] = {}
        self.registry = types.SimpleNamespace(
            get_runtime_value=lambda _schema, key, *, voice_set: (
                (voice_set, key) in self.runtime,
                self.runtime.get((voice_set, key)),
            )
        )

    def get_current_server(self) -> str:
        return self.server

    def get_current_synthesizer(self) -> str:
        return self.synthesizer

    def get_voice_properties(self, _voice_type: str) -> dict[str, object]:
        return self.voice

    def get_voice_set_names(self) -> list[str]:
        return list(self.sets)

    def get_voice_set_voice(self, _voice_type: str, name: str) -> dict[str, object]:
        return self.sets[name]

    def get_active_voice_set(self) -> str:
        return self.active


def _orca_modules(command_class: type) -> dict[str, types.ModuleType]:
    orca = types.ModuleType("orca")
    extension = types.ModuleType("orca.extension")
    extension.Extension = _Extension
    extension.ExtensionPreference = _Preference
    extension.get_translation = lambda _file: types.SimpleNamespace(gettext=lambda text: text)
    keybindings = types.ModuleType("orca.keybindings")
    keybindings.CTRL_MODIFIER_MASK = 4
    keybindings.ALT_MODIFIER_MASK = 8
    keybindings.SHIFT_MODIFIER_MASK = 1
    keybindings.ORCA_CTRL_MODIFIER_MASK = 260
    keybindings.KeyBinding = _Binding
    keybindings.get_modifier_names = lambda mask: "".join(
        name for bit, name in ((8, "Alt+"), (4, "Ctrl+"), (1, "Shift+")) if mask & bit
    )
    keynames = types.ModuleType("orca.keynames")
    keynames.get_key_name = lambda key: key.upper() if len(key) == 1 else key
    command = types.ModuleType("orca.command")
    command.KeyboardCommand = command_class
    speech_manager = types.ModuleType("orca.speech_manager")
    speech_manager.manager = SpeechManager()
    speech_manager.get_manager = lambda: speech_manager.manager
    registry = types.ModuleType("orca.gsettings_registry")
    registry.get_registry = lambda: speech_manager.manager.registry
    debug = types.ModuleType("orca.debug")
    language_utilities = types.ModuleType("orca.language_utilities")
    language_utilities.get_language_display_name = lambda name, in_own_language: f"<{name}>"
    gi = types.ModuleType("gi")
    repository = types.ModuleType("gi.repository")
    repository.Gio = types.SimpleNamespace()
    repository.GLib = types.SimpleNamespace()
    gi.repository = repository
    for name, module in (
        ("extension", extension),
        ("keybindings", keybindings),
        ("keynames", keynames),
        ("command", command),
        ("speech_manager", speech_manager),
        ("gsettings_registry", registry),
        ("debug", debug),
        ("language_utilities", language_utilities),
    ):
        setattr(orca, name, module)
    return {
        "orca.speech_manager": speech_manager,
        "orca.gsettings_registry": registry,
        "orca.debug": debug,
        "orca.language_utilities": language_utilities,
        "orca": orca,
        "orca.extension": extension,
        "orca.keybindings": keybindings,
        "orca.keynames": keynames,
        "orca.command": command,
        "gi": gi,
        "gi.repository": repository,
    }


class _OldCommand:
    def __init__(self, name: str, function: object, group: str, description: str, **bindings: object):
        self.name = name


class _Binding:
    def __init__(self, key: str, mask: int) -> None:
        self.keysymstring = key
        self.modifiers = mask


class _NewCommand(_OldCommand):
    def __init__(
        self,
        name: str,
        function: object,
        group: str,
        description: str,
        available_in_sleep_mode: bool = False,
        desktop_keybinding: object = None,
        **bindings: object,
    ):
        super().__init__(name, function, group, description)
        self.function = function
        self.binding = desktop_keybinding
        self.available_in_sleep_mode = available_in_sleep_mode

    def get_name(self) -> str:
        return self.name

    def get_keybinding(self) -> object:
        return self.binding


class _ExtensionTests(unittest.TestCase):
    def load(self, command_class: type) -> types.ModuleType:
        spec = importlib.util.spec_from_file_location(
            "orca_package_builder", ROOT / "tools/build-extension.py"
        )
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        builder.copy_session_modules(ROOT / "src/orca_remote", Path(directory.name))
        name = "orca_user_extension_support_test"
        package = types.ModuleType(name)
        package.__path__ = [directory.name]
        modules = {name: package, **_orca_modules(command_class)}
        patcher = mock.patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        spec = importlib.util.spec_from_file_location(
            name + ".orca_remote_session", ROOT / "orca_extension/orca_remote_session.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

class SessionExtensionSupportTests(_ExtensionTests):
    def test_without_sleep_mode_commands_only_the_connection_key_explains_why(self):
        module = self.load(_OldCommand)
        self.assertFalse(module.CLIENT_ROLE_SUPPORTED)
        extension = module.OrcaRemoteSession()
        messages: list[str] = []
        extension.controller = mock.Mock(present_message_internal=messages.append)
        commands = extension._get_commands()
        self.assertEqual(["remote_connections"], [command.name for command in commands])
        extension.on_ready()
        extension.on_settings_reloaded()
        extension.on_shutdown()
        self.assertEqual([], messages)
        extension.controller.set_value_internal.assert_not_called()
        self.assertTrue(extension.open_connections())
        self.assertEqual([module.UNSUPPORTED_ORCA], messages)
        self.assertEqual([module.UNSUPPORTED_ORCA], extension.get_preferences())

    def test_with_sleep_mode_commands_the_session_commands_are_registered(self):
        module = self.load(_NewCommand)
        self.assertTrue(module.CLIENT_ROLE_SUPPORTED)
        names = [command.name for command in module.OrcaRemoteSession()._get_commands()]
        self.assertEqual(
            [
                "session_leave",
                "session_fullscreen",
                "session_status",
                "session_end",
                "remote_connections",
            ],
            names,
        )


class _SpeechController:
    def get_value_internal(self, _module: str, _name: str) -> object:
        return None


class SessionSpeechSettingsTests(_ExtensionTests):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.module = self.load(_NewCommand)
        patcher = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager = sys.modules["orca.speech_manager"].manager
        self.extension = self.module.OrcaRemoteSession()
        self.extension.controller = _SpeechController()
        self.path = Path(directory.name) / "orca-remote" / self.module.SPEECH_FILE

    def published(self) -> dict[str, object]:
        return json.loads(self.path.read_text())

    def test_orcas_voice_sets_are_published_for_the_session_host(self):
        self.manager.voice = {
            "rate": 75,
            "average-pitch": 4.0,
            "pitch-range": 4.5,
            "gain": 8.0,
            "family": {"name": "Anna", "lang": "de", "dialect": "DE"},
        }
        self.manager.sets = {
            "en": {"established": True, "rate": 73, "family": {"name": "Tom", "lang": "en"}},
            "fr": {},
        }
        self.manager.runtime[("en", "pitch")] = 6.0
        self.extension._update_speech()
        self.assertEqual(0o600, self.path.stat().st_mode & 0o777)
        primary = {"pitch": 40, "range": 45, "volume": 80}
        self.assertEqual(
            {
                "module": "espeak-ng",
                "primary": {**primary, "language": "de-DE", "voice": "Anna", "rate": 75},
                "sets": {
                    "en": {**primary, "language": "en", "voice": "Tom", "rate": 73, "pitch": 60}
                },
                "chosen": None,
            },
            self.published(),
        )
        self.manager.active = "en"
        self.extension._update_speech()
        self.assertEqual("en", self.published()["chosen"])

    def test_voices_of_another_speech_server_are_not_named(self):
        self.manager.server = "Spiel"
        self.manager.voice = {"rate": 60, "family": {"name": "Anna", "lang": "de"}}
        self.extension._update_speech()
        published = self.published()
        self.assertIsNone(published["module"])
        self.assertIsNone(published["primary"]["voice"])
        self.assertEqual(60, published["primary"]["rate"])

    def test_file_is_written_again_only_for_changed_settings_or_when_missing(self):
        self.extension._update_speech()
        first = _stamp(self.path)
        self.extension._update_speech()
        self.assertEqual(first, _stamp(self.path))
        self.manager.voice["rate"] = 80
        self.extension._update_speech()
        self.assertEqual(80, self.published()["primary"]["rate"])
        self.path.unlink()
        self.extension._update_speech()
        self.assertEqual(80, self.published()["primary"]["rate"])

    def test_a_starting_session_gets_the_settings_orca_has_then(self):
        self.module.GLib.timeout_add = lambda _milliseconds, _function: 7
        self.module.GLib.source_remove = lambda _source: None
        self.extension.controller.set_value_internal = lambda *_arguments: True
        self.extension._update_speech()
        # Changed in Orca without a reload of its settings, for example by a key.
        self.manager.voice["rate"] = 90
        self.extension.session_starting("Name")
        self.assertEqual(90, self.published()["primary"]["rate"])


class _Timers:
    """GLib's timeouts as far as the extension uses them; ``tick`` runs every one once."""

    def __init__(self) -> None:
        self.sources: dict[int, object] = {}
        self.last = 0

    def timeout_add(self, _milliseconds: int, function: object) -> int:
        self.last += 1
        self.sources[self.last] = function
        return self.last

    def source_remove(self, source: int) -> None:
        del self.sources[source]

    def tick(self, count: int = 1) -> None:
        for _ in range(count):
            for source, function in list(self.sources.items()):
                if source in self.sources and not function():  # type: ignore[operator]
                    self.sources.pop(source, None)


class _SessionController(_SpeechController):
    def __init__(self) -> None:
        super().__init__()
        self.said: list[str] = []

    def present_message_internal(self, text: str) -> bool:
        self.said.append(text)
        return True

    def set_value_internal(self, *_arguments: object) -> bool:
        return True


class _SessionTests(_ExtensionTests):
    """The extension with a runtime directory, timers and a process as the session host."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.module = self.load(_NewCommand)
        patcher = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.timers = _Timers()
        self.module.GLib.timeout_add = self.timers.timeout_add
        self.module.GLib.source_remove = self.timers.source_remove
        self.sleeping = False
        self.module._sleeping = lambda: self.sleeping
        # Never the display of whoever runs the tests.
        self.focus_restored: list[int] = []
        self.module._focus_to_desktop = self.focus_restored.append
        self.extension = self.module.OrcaRemoteSession()
        self.extension.controller = _SessionController()
        self.said = self.extension.controller.said
        self.directory = Path(directory.name) / "orca-remote"
        self.directory.mkdir(mode=0o700)
        self.path = self.directory / "session.json"
        self.state = sys.modules[self.module.__package__ + ".session_state"]
        # The session host: a process of its own that this test can end.
        self.host = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(self.end_host)

    def new_host(self) -> None:
        self.end_host()
        self.host = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])

    def end_host(self) -> None:
        if self.host.poll() is None:
            self.host.kill()
        self.host.wait()

    def running(self, **values: object):  # type: ignore[no-untyped-def]
        return self.state.SessionState("Büro", self.host.pid, True, False, **values)

    def open_session(self) -> None:
        self.extension.session_starting("Büro")
        self.timers.tick()
        self.state.write(self.path, self.running())
        self.timers.tick(3)
        self.assertEqual([], self.said)

    def end_session(self, error: str | None, closed: bool = False) -> None:
        """What the session host does last."""
        self.state.write(self.path, self.running().end(error, closed))
        self.end_host()

    def assert_ready_for_the_next_session(self) -> None:
        self.assertFalse(self.path.exists())
        self.assertEqual({}, self.timers.sources)
        self.assertIsNone(self.extension._title)
        self.said.clear()
        self.extension.report_status()
        self.assertEqual(["No remote session is open."], self.said)
        self.said.clear()
        self.new_host()
        self.open_session()
        self.end_session(None, closed=True)
        self.timers.tick(2)
        self.assertEqual(["Remote session Büro closed."], self.said)


class SessionEndTests(_SessionTests):
    """Every way a session ends is announced, and the extension is ready for the next one."""

    def test_each_reason_the_remote_side_or_the_connection_gives_is_said_with_the_end(self):
        reasons = {
            # Disconnect in the session and logoff, which xrdp reports alike.
            "logged_off": "The session was logged off or disconnected on the remote computer.",
            "disconnected_by_server": None,
            "forced_logoff": None,
            "other_connection": None,
            "idle_timeout": None,
            # Network loss.
            "connection_lost": None,
        }
        for key, text in reasons.items():
            with self.subTest(key=key):
                self.new_host()
                self.said.clear()
                self.open_session()
                self.end_session(key)
                self.timers.tick(2)
                reason = text or self.module.MESSAGES[key]
                self.assertEqual([f"Remote session Büro has ended. {reason}"], self.said)
        self.assert_ready_for_the_next_session()

    def test_an_end_without_a_known_reason_is_said_as_well(self):
        # xfreerdp crashed or was killed: the host only knows that the session is over.
        self.open_session()
        self.end_session("session_ended")
        self.timers.tick(2)
        self.assertEqual(["Remote session Büro has ended."], self.said)
        self.assert_ready_for_the_next_session()

    def test_a_session_the_user_closed_is_confirmed_briefly(self):
        self.open_session()
        self.end_session(None, closed=True)
        self.timers.tick(2)
        # The session host did that itself.
        self.assertEqual([], self.focus_restored)
        self.assertEqual(["Remote session Büro closed."], self.said)

    def test_a_failed_connection_is_said_with_its_reason_only(self):
        for key in ("logon_failed", "certificate_mismatch", "unreachable", "addin_missing"):
            with self.subTest(key=key):
                self.new_host()
                self.said.clear()
                self.extension.session_starting("Büro")
                self.timers.tick()
                self.end_session(key)
                self.timers.tick(2)
                self.assertEqual([self.module.MESSAGES[key]], self.said)
        self.assert_ready_for_the_next_session()

    def test_a_session_host_that_vanished_counts_as_an_ended_session(self):
        self.open_session()
        for name in ("status", "action", "log"):
            (self.directory / f"session-{self.host.pid}.{name}").write_text("x")
        # Killed: no end record, the last state stays behind.
        pid = self.host.pid
        self.end_host()
        self.timers.tick(2)
        self.assertEqual(["Remote session Büro has ended."], self.said)
        # It could not give the keyboard focus back to the desktop.
        self.assertEqual([pid], self.focus_restored)
        self.assertEqual([], [path.name for path in self.directory.glob("session-*")])
        self.assert_ready_for_the_next_session()

    def test_a_session_file_that_vanished_counts_as_an_ended_session(self):
        self.open_session()
        self.path.unlink()
        self.timers.tick(2)
        self.assertEqual(["Remote session Büro has ended."], self.said)

    def test_the_end_is_said_however_long_orca_could_not_look(self):
        # Orca's main loop was blocked while the session ended: no tick saw the end happen.
        self.open_session()
        self.end_session("logged_off")
        past = time.time() - 600
        os.utime(self.path, (past, past))
        self.timers.tick(2)
        self.assertEqual(1, len(self.said))
        self.assertIn("Remote session Büro has ended.", self.said[0])

    def test_the_end_message_waits_until_orca_has_left_sleep_mode(self):
        self.open_session()
        self.sleeping = True
        self.end_session("logged_off")
        self.timers.tick(4)
        self.assertEqual([], self.said)
        self.sleeping = False
        self.timers.tick()
        self.assertEqual(1, len(self.said))

    def test_the_end_message_is_said_even_if_orca_stays_in_sleep_mode(self):
        self.open_session()
        self.sleeping = True
        self.end_session("logged_off")
        self.timers.tick(self.module.END_MESSAGE_TICKS + 1)
        self.assertEqual(1, len(self.said))
        self.assertEqual({}, self.timers.sources)

    def test_a_session_host_that_never_reports_is_said_as_a_failed_start(self):
        self.extension.session_starting("Büro")
        self.timers.tick(self.module.START_WAIT_TICKS + 2)
        self.assertEqual(["The remote session could not be started."], self.said)
        self.assertEqual({}, self.timers.sources)

    def test_an_old_end_record_nobody_waited_for_is_removed_silently(self):
        self.end_session("logged_off")
        past = time.time() - 600
        os.utime(self.path, (past, past))
        self.extension.watch_session()
        self.timers.tick(3)
        self.assertEqual([], self.said)
        self.assertFalse(self.path.exists())
        self.assertEqual({}, self.timers.sources)

    def test_what_an_earlier_session_left_is_not_taken_for_the_next_one(self):
        self.end_session("logged_off")
        self.extension.session_starting("Neu")
        self.assertFalse(self.path.exists())
        self.timers.tick(3)
        self.assertEqual([], self.said)

    def test_a_notice_of_a_running_session_is_said_once_and_does_not_end_it(self):
        self.open_session()
        self.state.write(self.path, self.running(notices=("keys_not_kept",)))
        self.timers.tick(3)
        self.assertEqual([self.module.MESSAGES["keys_not_kept"]], self.said)
        self.assertEqual("Büro", self.extension._title)

    def test_missing_speech_is_said_with_the_time_left_and_the_end_key(self):
        self.extension._get_commands()
        self.open_session()
        self.state.write(self.path, self.running(notices=("no_remote_speech",)))
        self.timers.tick(3)
        self.assertEqual(
            [
                ("The remote computer sends no speech yet. Without speech the session ends "
                "in 30 seconds. Alt+Shift+BackSpace ends it.")
            ],
            self.said,
        )

    def test_a_session_ended_for_an_unfit_remote_add_on_names_versions_and_what_to_install(self):
        self.extension.VERSION = "0.4.5"
        self.extension.NVDA_ADDON_VERSION = "2.0.5-orca.29"
        for key, peer, text in (
            (
                "incompatible_older",
                None,
                ("Remote session Büro has ended. The remote computer has an older add-on, "
                "which does not work with Orca Remote 0.4.5 on this computer. Install "
                "RD Access Orca Mod 2.0.5-orca.29 in NVDA there, or Orca Remote 0.4.5 for Orca."),
            ),
            (
                "incompatible_older",
                "RD Access Orca Mod 2.0.5-orca.20",
                ("Remote session Büro has ended. The remote computer has RD Access Orca Mod "
                "2.0.5-orca.20, which does not work with Orca Remote 0.4.5 on this computer. "
                "Install RD Access Orca Mod 2.0.5-orca.29 in NVDA there, or Orca Remote 0.4.5 "
                "for Orca."),
            ),
            (
                "incompatible_newer",
                "Orca Remote 0.9.0",
                ("Remote session Büro has ended. The remote computer has Orca Remote 0.9.0, "
                "which is newer than Orca Remote 0.4.5 on this computer. Update Orca Remote "
                "on this computer."),
            ),
        ):
            with self.subTest(key=key, peer=peer):
                self.new_host()
                self.said.clear()
                self.open_session()
                self.state.write(self.path, self.running(peer=peer).end(key, closed=False))
                self.end_host()
                self.timers.tick(2)
                self.assertEqual([text], self.said)
        self.assert_ready_for_the_next_session()

    def test_a_session_ended_for_missing_speech_says_why(self):
        self.open_session()
        self.end_session("silent_session")
        self.timers.tick(2)
        self.assertEqual(
            [
                ("Remote session Büro has ended. The remote computer sent no speech. Either "
                "the logon there did not finish, for example after a wrong password, or its "
                "screen reader is not running.")
            ],
            self.said,
        )
        self.assert_ready_for_the_next_session()

    def test_a_denied_connection_is_said_with_its_reason_only(self):
        self.open_session()
        self.end_session("denied_by_server")
        self.timers.tick(2)
        self.assertEqual(
            ["The remote computer refused the connection. Another user may be logged on there."],
            self.said,
        )

    def test_the_session_window_names_the_keys_that_leave_and_end_the_session(self):
        values: dict[str, object] = {}
        self.extension.controller.set_value_internal = (
            lambda _module, name, value: values.__setitem__(name, value) or True
        )
        self.extension._get_commands()
        self.extension.session_starting("Büro")
        self.assertEqual(
            {
                "orca-remote-session": "Remote session Büro. Alt+Shift+Page_Down leaves it. "
                "Alt+Shift+BackSpace ends it."
            },
            values["SleepModeAppMessages"],
        )

    def test_no_key_of_a_session_command_holds_ctrl_and_alt_together(self):
        # Ctrl+Alt releases the keyboard from a virtual machine's window, so a key with
        # both cannot be pressed inside one.
        self.extension._get_commands()
        both = self.module.keybindings.CTRL_MODIFIER_MASK | self.module.keybindings.ALT_MODIFIER_MASK
        keys = {c.name: c.get_keybinding() for c in self.extension._session_commands}
        self.assertEqual(
            {"session_leave", "session_fullscreen", "session_status", "session_end"}, set(keys)
        )
        for name, binding in keys.items():
            self.assertNotEqual(both, binding.modifiers & both, name)
            # Every one is a key xfreerdp's action script can keep from the remote side.
            self.assertIn(
                self.module.from_binding(binding.keysymstring, binding.modifiers),
                sys.modules[self.module.__package__ + ".session_keys"].superset(),
            )

    def test_the_end_key_is_published_for_the_action_script(self):
        self.extension._get_commands()
        self.extension._update_bindings()
        self.assertEqual("shift+alt+backspace\n", (self.directory / "session-end-keys").read_text())
        self.assertIn(
            "shift+alt+backspace", (self.directory / "session-keys").read_text().splitlines()
        )
        end = next(c for c in self.extension._session_commands if c.name == "session_end")
        self.assertTrue(end.available_in_sleep_mode)


class _ControlSocket:
    """The control socket of a session host."""

    def __init__(self, directory: Path) -> None:
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.socket.bind(str(directory / "session-control.sock"))
        self.socket.setblocking(False)

    def received(self) -> list[bytes]:
        result = []
        while True:
            try:
                result.append(self.socket.recv(64))
            except BlockingIOError:
                return result


class EndCommandTests(_SessionTests):
    """The command that ends the session works whatever the session host does."""

    def new_host(self) -> None:
        # Named like a session host; it ignores the request to end.
        self.end_host()
        self.host = subprocess.Popen(
            [
                sys.executable,
                "-c",
                ("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "print('ready', flush=True); time.sleep(60)"),
                "-m",
                "orca_remote.session_host",
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        assert self.host.stdout is not None
        self.addCleanup(self.host.stdout.close)
        self.assertEqual("ready\n", self.host.stdout.readline())

    def setUp(self) -> None:
        super().setUp()
        self.new_host()
        self.control = _ControlSocket(self.directory)
        self.addCleanup(self.control.socket.close)

    def test_the_session_host_is_asked_to_end(self):
        self.open_session()
        self.assertTrue(self.extension.end())
        self.assertEqual([b"end"], self.control.received())
        # It does: the end record says that the user closed the session.
        self.end_session(None, closed=True)
        self.timers.tick(2)
        self.assertEqual(["Remote session Büro closed."], self.said)
        self.assertIsNone(self.extension._ending)

    def test_a_session_host_that_does_not_end_is_signalled_and_then_killed(self):
        self.open_session()
        self.extension.end()
        self.timers.tick(self.module.END_SIGNAL_TICKS + 1)
        self.assertIsNone(self.host.poll())
        self.assertEqual([], self.said)
        self.timers.tick(self.module.END_KILL_TICKS - self.module.END_SIGNAL_TICKS)
        self.assertEqual(-signal.SIGKILL, self.host.wait(5))
        self.timers.tick(2)
        self.assertEqual(["Remote session Büro closed."], self.said)
        self.assertFalse(self.path.exists())
        self.assertEqual({}, self.timers.sources)

    def test_the_command_works_for_a_session_orca_did_not_watch(self):
        self.state.write(self.path, self.running())
        self.assertEqual({}, self.timers.sources)
        self.extension.end()
        self.timers.tick(self.module.END_KILL_TICKS + 1)
        self.assertEqual(-signal.SIGKILL, self.host.wait(5))

    def test_a_process_that_is_no_session_host_is_never_signalled(self):
        self.end_host()
        self.host = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.open_session()
        self.extension.end()
        self.timers.tick(self.module.END_KILL_TICKS + 2)
        self.assertIsNone(self.host.poll())

    def test_without_a_session_the_command_says_so(self):
        self.control.socket.close()
        (self.directory / "session-control.sock").unlink()
        self.assertTrue(self.extension.end())
        self.assertEqual(["No remote session is open."], self.said)
        self.assertEqual({}, self.timers.sources)

    def test_the_status_names_no_session_whose_host_is_gone(self):
        self.state.write(self.path, self.running())
        self.extension.report_status()
        self.assertIn("Remote session Büro", self.said[0])
        self.end_host()
        self.said.clear()
        self.extension.report_status()
        self.assertEqual(["No remote session is open."], self.said)


def _stamp(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_ino, info.st_mtime_ns


if __name__ == "__main__":
    unittest.main()
