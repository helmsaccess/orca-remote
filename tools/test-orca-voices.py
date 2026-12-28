#!/usr/bin/env python3
"""Orca's own code and both extensions on the speech path of test-speech-path.py.

One Orca is the local screen reader: the session extension publishes its voice
sets.  Another one is the host: its speech manager, speech generator and speech
presenter send text and keys, and the host extension runs as loaded by Orca's
extension loader.  No Orca program is started; commands are called directly.

Needs weston, dbus-run-session and Python with Orca's dependencies.  ``--orca``
is the installation prefix of the Orca under test.  Display, session bus,
settings and runtime directory are private to this run.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


def tool(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / f"tools/{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def build_control(directory: Path) -> Path:
    """The host package without its braille driver."""
    builder = tool("build-extension")
    package = directory / "orca_remote_control"
    package.mkdir(parents=True)
    builder.copy_gui_adapters(ROOT / "src/orca_remote", package)
    source = (ROOT / "orca_extension/orca_remote_control.py").read_text()
    (package / "__init__.py").write_text(builder.with_versions(source))
    builder.compile_catalogs("orca_remote_control", package)
    return package


class Orca:
    """Orca's code in this process, speaking through Speech Dispatcher."""

    def __init__(self, synthesizer: str) -> None:
        import locale

        locale.setlocale(locale.LC_ALL, "")
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Atspi", "2.0")
        from orca import (
            dbus_service,
            extension_loader,
            gsettings_registry,
            presentation_manager,
            speech_generator,
            speech_manager,
            speech_presenter,
        )

        self.registry = gsettings_registry.get_registry()
        self.manager = speech_manager.get_manager()
        self.controller = dbus_service.get_remote_controller()
        self.controller.start()
        self.manager.start_speech()
        self.manager.set_current_synthesizer(synthesizer)
        self.loader = extension_loader.get_loader()
        self.presenter = speech_presenter.get_presenter()
        self.messages = presentation_manager.get_manager()
        # The Orca program itself is the handler; messages of extensions go through it.
        self.controller.set_handler(SimpleNamespace(present_message=self.messages.present_message))
        self.generator = speech_generator.SpeechGenerator.__new__(speech_generator.SpeechGenerator)
        self.generator._context = None
        # The voice for a key without a focused program.
        self.presenter._get_voice = lambda text="", **_arguments: self._voice(text)

    def _voice(self, text: str, language: str | None = None) -> list[object]:
        context = self.presenter._build_generator_context()
        extra = {"language": language} if language else {}
        return self.generator.voice(None, context=context, string=text, **extra)

    def load(self, package: Path) -> object:
        self.loader.approve_extension_file(str(package))
        self.loader.discover_and_load(str(package.parent))
        (extension,) = self.loader._user_extensions
        return extension

    def store(self, voice_set: str = "primary", **settings: object) -> None:
        """Saves values of a voice set as the preferences do."""
        from gi.repository import Gio

        path = self.registry.voice_set_sub_path(
            "default", *(() if voice_set == "primary" else (voice_set,))
        )
        layer = self.registry.get_settings("voice", self.registry.get_active_profile(), path)
        for name, value in {**settings, "established": True}.items():
            key = name.replace("_", "-")
            if isinstance(value, bool):
                layer.set_boolean(key, value)
            elif isinstance(value, int):
                layer.set_int(key, value)
            elif isinstance(value, float):
                layer.set_double(key, value)
            else:
                layer.set_string(key, value)
        Gio.Settings.sync()
        self.reload()

    def remove(self, voice_set: str) -> None:
        from gi.repository import Gio

        layer = self.registry.get_settings(
            "voice",
            self.registry.get_active_profile(),
            self.registry.voice_set_sub_path("default", voice_set),
        )
        for key in layer.list_keys():
            layer.reset(key)
        Gio.Settings.sync()
        self.reload()

    def reload(self) -> None:
        """What Orca does when its settings are saved or loaded again."""
        self.registry.clear_runtime_values()
        self.registry.clear_value_cache()
        self.manager.restore_live_settings()

    def say(self, text: str, language: str) -> None:
        self.presenter._speak_single(text, self._voice(text, language)[0])

    def key(self) -> None:
        class Tab:
            def get_key_name(self) -> str:
                return "Tab"

            def get_locking_state_string(self) -> str:
                return ""

            def is_printable_key(self) -> bool:
                return False

        self.presenter.present_key_event(Tab())


def pump(seconds: float) -> None:
    """Lets timers of Orca and the extension run."""
    from gi.repository import GLib

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        while GLib.MainContext.default().iteration(False):
            pass
        time.sleep(0.01)


def run_local(work: Path) -> None:
    """The local screen reader."""
    orca = Orca("stand-in")
    orca.store(rate=75, pitch=4.0, pitch_range=4.5, volume=8.0, family_lang="de")
    orca.store(
        "en",
        rate=73, pitch=4.0, pitch_range=4.5, volume=8.0,
        family_name="Tom", family_lang="en", family_dialect="US",
    )
    builder = tool("build-extension")
    packages = work / "local-packages"
    packages.mkdir()
    extension = orca.load(builder.build_session(packages))
    extension._update_speech()
    print("published:", (work / "runtime/orca-remote/speech.json").read_text())
    orca.manager.shutdown_speech()


def run_host(work: Path) -> None:
    path_tool = tool("test-speech-path")
    settings = path_tool.SpeechSettings(path_tool.STAND_IN, path_tool.VoiceSet("de"))
    path = path_tool.SpeechPath(work, settings)
    try:
        subprocess.run(
            ["dbus-run-session", "--", sys.executable, __file__, "--local", str(work)],
            env={
                **os.environ,
                "SPEECHD_ADDRESS": path.local,
                "XDG_CONFIG_HOME": str(work / "local-config"),
            },
            timeout=60,
            check=True,
        )
        os.environ["SPEECHD_ADDRESS"] = path.environment["SPEECHD_ADDRESS"]
        check(work, path, path_tool.expect, path_tool.wait_for)
    except AssertionError:
        print(path.client_errors.read_text(), path.client_log())
        raise
    finally:
        path.close()


def check(work: Path, path, expect, wait_for) -> None:  # type: ignore[no-untyped-def]
    orca = Orca("orca-remote")
    extension = orca.load(build_control(work / "host-packages"))
    extension.settings.set("remote_braille", False)
    orca.store(rate=47)
    orca.loader.notify_user_extensions_ready()
    pump(1.5)

    def spoken(*steps: object) -> list[dict[str, object]]:
        before = len(path.spoken())
        for number, step in enumerate(steps, 1):
            step()  # type: ignore[operator]
            wait_for("speech", lambda n=number: len(path.spoken()) >= before + n)
            wait_for("end", lambda: not unfinished(path))
        return path.spoken()[before:]

    def rates() -> tuple[object, ...]:
        """German text, English text, key."""
        entries = spoken(
            lambda: orca.say("Hallo Welt", "de"), lambda: orca.say("Hello world", "en"), orca.key
        )
        return tuple(entry["rate"] for entry in entries)

    def said() -> list[object]:
        before = len(path.spoken())
        pump(1.5)
        wait_for("end", lambda: not unfinished(path))
        return [entry["text"] for entry in path.spoken()[before:]]

    expect("host 47, nothing else set", rates(), (75, 73, 75))
    entry = path.spoken()[-2]
    others = tuple(entry[name] for name in ("voice", "pitch", "range", "volume"))
    expect("other values of the English text", others, ("Tom", 40, 45, 80))
    for _ in range(2):
        orca.manager.increase_rate(notify_user=False)
    expect("faster twice", rates(), (85, 83, 85))
    before = len(path.spoken())
    extension.report_status()
    pump(0.3)
    wait_for("status", lambda: len(path.spoken()) > before)
    print("    status:", path.spoken()[-1]["text"])
    expect(
        "status names the offset",
        "Geschwindigkeit: plus 10 zum verbundenen Computer." in str(path.spoken()[-1]["text"]),
        True,
    )
    orca.reload()
    values = {"pitch": 5.0, "pitch_range": 5.0, "volume": 10.0}
    orca.store("en", rate=37, **values)
    expect("English set at 37", rates(), (75, 63, 75))
    for _ in range(2):
        orca.manager.increase_rate(notify_user=False)
    expect("faster twice with the set", rates(), (85, 63, 85))
    said()
    orca.store(rate=60)
    orca.messages.speak_message("Einstellungen neu geladen")
    explained = [text for text in said() if text != "Einstellungen neu geladen"]
    expect(
        "saved global values are explained",
        explained,
        [
            (
                "Der globale Stimmensatz dieses Computers wird in der Sitzung nicht übernommen. "
                "Sprachen mit eigenem Stimmensatz klingen jetzt anders."
            )
        ],
    )
    expect("host 60 with the set at 37", rates(), (75, 50, 75))
    orca.remove("en")
    orca.store(rate=47)
    said()
    expect("host 47 again", rates(), (75, 73, 75))

    from orca import speech_manager_preferences_grid as grids

    voices = grids.VoicesPreferencesGrid(orca.manager)
    kinds = grids.VoiceTypesPreferencesGrid(voices)
    lists = {
        code: [family.get("name") for family in kinds._families_for_language(code)]
        for code, _name in voices.get_available_languages()
    }
    expect(
        "voices in Orca's dialog",
        lists,
        {
            # For its own language Orca puts an entry with the same meaning before the list.
            "de-DE": ["orca-remote default voice", "Standardstimme", "Anna", "Markus"],
            "en-US": ["Standardstimme", "Samantha", "Tom"],
        },
    )
    orca.loader.shutdown_user_extensions()
    left = [entry.name for entry in path.directory.glob("*.voice.json")]
    expect("file of the values removed", left, [])
    orca.manager.shutdown_speech()


def unfinished(path) -> bool:  # type: ignore[no-untyped-def]
    said = path.bridge.of("host", "speak")
    return len(path.bridge.of("client", "done")) < len(said) or not said


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orca", type=Path, help="installation prefix of Orca")
    parser.add_argument("--host", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--local", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.host or args.local:
        (run_host if args.host else run_local)(args.host or args.local)
        return 0
    if args.orca is None:
        parser.error("--orca is required")
    (library,) = args.orca.resolve().glob("lib/python3*/site-packages")
    with tempfile.TemporaryDirectory(prefix="orca-voices-") as name:
        work = Path(name)
        runtime = work / "runtime"  # That of the speech path.
        runtime.mkdir(mode=0o700)
        environment = {
            **{key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ},
            "XDG_RUNTIME_DIR": str(runtime),
            **{f"XDG_{kind}_HOME": str(work / kind.lower()) for kind in ("CONFIG", "DATA", "CACHE", "STATE")},
            "LC_ALL": "de_DE.UTF-8",
            "GSETTINGS_SCHEMA_DIR": str(args.orca.resolve() / "share/glib-2.0/schemas"),
            "PYTHONPATH": str(library),
            "GDK_BACKEND": "wayland",
            "WAYLAND_DISPLAY": "wl-orca",
            "DISPLAY": ":99",  # Names files of the extension; there is no such X server.
            "NO_AT_BRIDGE": "1",
            "GTK_A11Y": "none",
        }
        weston = subprocess.Popen(
            ["weston", "--backend=headless", "--socket=wl-orca", "--idle-time=0"],
            env={key: value for key, value in environment.items() if key != "WAYLAND_DISPLAY"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 10
            while not (runtime / "wl-orca").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            result = subprocess.run(
                ["dbus-run-session", "--", sys.executable, "-u", __file__, "--host", str(work)],
                env=environment,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        finally:
            weston.terminate()
            weston.wait(10)
    print(result.stdout, end="")
    if result.returncode:
        noise = re.compile(r"dbus-daemon|CRITICAL|Warning|^\s*import|^$")
        print("\n".join(x for x in result.stderr.splitlines() if not noise.search(x)))
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
