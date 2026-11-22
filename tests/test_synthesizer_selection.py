"""Exercise the extension's actual selection method without a running Orca."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace


class SynthesizerSelectionTests(unittest.TestCase):
    def run_case(self, previous, accepted, writable, recovery_writable=True):
        path = Path(__file__).resolve().parents[1] / "orca_extension/orca_remote_control.py"
        cls = next(n for n in ast.parse(path.read_text()).body if isinstance(n, ast.ClassDef))
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_select")
        values = {} if previous is None else {"synthesizer": previous}
        stored = {"synthesizer": "espeak-ng"}
        active = ["espeak-ng"]
        recovery = {}
        synced = []

        def save(key, value):
            if writable:
                self.assertEqual("espeak-ng", recovery.get("fallback"))
                self.assertTrue(synced)
                stored[key] = value
            return writable

        profile = SimpleNamespace(set_string=save)
        registry = SimpleNamespace(
            get_active_profile=lambda: "test-profile",
            get_settings=lambda schema, name: profile if name == "test-profile" else None,
            get_runtime_value=lambda schema, key: (key in values, values.get(key)),
            set_runtime_value=lambda schema, key, value: values.update({key: value}),
            remove_runtime_value=lambda schema, key: values.pop(key, None),
        )
        namespace = {
            "gsettings_registry": SimpleNamespace(get_registry=lambda: registry),
            "REMOTE": "orca-remote",
            "Gio": SimpleNamespace(Settings=SimpleNamespace(sync=lambda: synced.append(True))),
        }
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), namespace)  # noqa: S102

        def select(module, key, value):
            if value == "orca-remote":
                self.assertEqual(value, values["synthesizer"])
                if accepted == "error":
                    raise RuntimeError("failed")
                if not accepted:
                    return False
            active[0] = value
            return True

        def save_recovery(key, value):
            if recovery_writable:
                recovery[key] = value
            return recovery_writable

        remote = SimpleNamespace(
            settings=SimpleNamespace(set=save_recovery),
            controller=SimpleNamespace(
                get_value_internal=lambda *args: active[0],
                execute_command_internal=lambda *args: None,
                set_value_internal=select,
            )
        )
        if accepted == "error" and recovery_writable:
            with self.assertRaises(RuntimeError):
                namespace["_select"](remote, "orca-remote")
        else:
            self.assertEqual(
                bool(accepted and writable and recovery_writable),
                namespace["_select"](remote, "orca-remote"),
            )
        success = accepted is True and writable and recovery_writable
        self.assertEqual("orca-remote" if success else "espeak-ng", active[0])
        self.assertEqual("orca-remote" if success else "espeak-ng", stored["synthesizer"])
        self.assertEqual(
            {"synthesizer": "orca-remote"}
            if success
            else ({} if previous is None else {"synthesizer": previous}),
            values,
        )

    def test_profile_and_runtime_selection_are_transactional(self):
        for previous in (None, "saved"):
            for accepted, writable in ((True, True), (True, False), (False, True), ("error", True)):
                with self.subTest(previous=previous, accepted=accepted, writable=writable):
                    self.run_case(previous, accepted, writable)

    def test_unwritable_recovery_prevents_remote_selection(self):
        self.run_case(None, True, True, recovery_writable=False)


class ConnectionTimerTests(unittest.TestCase):
    def test_transient_failure_keeps_timer_and_recovers_without_log_flood(self):
        path = Path(__file__).resolve().parents[1] / "orca_extension/orca_remote_control.py"
        cls = next(n for n in ast.parse(path.read_text()).body if isinstance(n, ast.ClassDef))
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_tick")
        logs = []
        namespace = {
            "GLib": SimpleNamespace(Error=OSError),
            "debug": SimpleNamespace(LEVEL_WARNING=900, print_message=lambda *args: logs.append(args)),
        }
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), namespace)  # noqa: S102
        attempts = []

        def update():
            attempts.append(True)
            if len(attempts) < 3:
                raise TypeError("constructor returned NULL")

        extension = SimpleNamespace(_tick_error=False, _update_connection=update)
        for _ in range(3):
            self.assertIs(True, namespace["_tick"](extension))
        self.assertEqual(3, len(attempts))
        self.assertEqual(1, len(logs))
        self.assertFalse(extension._tick_error)
        self.assertNotIn("constructor", logs[0][1])


class LocalSpeechCommandTests(unittest.TestCase):
    def test_failed_selection_does_not_announce_success(self):
        path = Path(__file__).resolve().parents[1] / "orca_extension/orca_remote_control.py"
        cls = next(n for n in ast.parse(path.read_text()).body if isinstance(n, ast.ClassDef))
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "local")
        namespace = {"_": lambda message: message}
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), namespace)  # noqa: S102
        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                messages = []
                settings = {}
                policy = SimpleNamespace(automatic=True, fallback="espeak-ng")
                extension = SimpleNamespace(
                    settings=SimpleNamespace(set=lambda k, v, values=settings: values.update({k: v})),
                    _policy=policy,
                    _select=lambda target, result=accepted: result,
                    controller=SimpleNamespace(present_message_internal=messages.append),
                )
                self.assertTrue(namespace["local"](extension))
                self.assertFalse(settings["automatic"])
                self.assertFalse(policy.automatic)
                self.assertEqual(
                    ["Using local speech." if accepted else
                     "Could not switch to local speech. Check Orca speech settings."],
                    messages,
                )
