"""Independent accessibility recovery when one Orca controller service fails."""

from __future__ import annotations

import ast
import types
import unittest
from pathlib import Path

from orca_remote.braille_routing import BrailleRouting
from orca_remote.routing import RoutingPolicy


class ConnectionRecoveryTests(unittest.TestCase):
    def test_speech_property_failure_does_not_block_local_braille_restore(self):
        source = Path(__file__).resolve().parents[1] / "orca_extension/orca_remote_control.py"
        extension_class = next(
            node for node in ast.parse(source.read_text()).body if isinstance(node, ast.ClassDef)
        )
        methods = [
            node
            for node in extension_class.body
            if isinstance(node, ast.FunctionDef) and node.name in ("_tick", "_update_connection")
        ]
        warnings = []
        namespace = {
            "time": types.SimpleNamespace(monotonic=lambda: 1),
            "_": lambda value: value,
            "REMOTE": "orca-remote",
            "GLib": types.SimpleNamespace(Error=ValueError),
            "debug": types.SimpleNamespace(
                LEVEL_WARNING=1, print_message=lambda *args: warnings.append(args)
            ),
        }
        exec(compile(ast.Module(body=methods, type_ignores=[]), str(source), "exec"), namespace)  # noqa: S102
        unavailable = [True]
        restored = []

        def current(module, name):
            if module == "SpeechManager" and unavailable[0]:
                raise RuntimeError("Speech controller temporarily unavailable")
            return "espeak-ng"

        controller = types.SimpleNamespace(
            get_value_internal=current,
            set_value_internal=lambda module, name, value: restored.append(value) or True,
        )
        braille = BrailleRouting(controller, {})
        braille.pending_restore = True
        extension = types.SimpleNamespace(
            settings=types.SimpleNamespace(get=lambda name, **kwargs: name == "automatic"),
            controller=controller,
            _braille=braille,
            _policy=RoutingPolicy(),
            _runtime=types.SimpleNamespace(output=lambda: None),
            _explain_stored_values=lambda: None,
            _publish_stored_values=lambda: None,
            _refresh_voices=lambda _output: None,
            _tick_error=False,
            _stop_backend=lambda: None,
        )
        extension._update_connection = types.MethodType(namespace["_update_connection"], extension)
        self.assertTrue(namespace["_tick"](extension))
        self.assertTrue(extension._tick_error)
        self.assertEqual([True], restored)
        self.assertIsNone(braille.pending_restore)
        self.assertEqual(1, len(warnings))
        unavailable[0] = False
        self.assertTrue(namespace["_tick"](extension))
        self.assertFalse(extension._tick_error)
        self.assertEqual([True], restored)

    def test_unknown_speech_status_preserves_braille_status_without_claiming_local(self):
        source = Path(__file__).resolve().parents[1] / "orca_extension/orca_remote_control.py"
        extension_class = next(
            node for node in ast.parse(source.read_text()).body if isinstance(node, ast.ClassDef)
        )
        method = next(
            node
            for node in extension_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "report_status"
        )
        namespace = {
            "_": lambda value: value,
            "REMOTE": "orca-remote",
            "GLib": types.SimpleNamespace(Error=ValueError),
        }
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), namespace)  # noqa: S102
        for value in (None, "", RuntimeError("Speech controller temporarily unavailable")):
            with self.subTest(value=value):
                messages = []

                def current(*args, result=value):
                    if isinstance(result, Exception):
                        raise result
                    return result

                extension = types.SimpleNamespace(
                    controller=types.SimpleNamespace(
                        get_value_internal=current, present_message_internal=messages.append
                    ),
                    settings=types.SimpleNamespace(get=lambda *args, **kwargs: False),
                    _braille=types.SimpleNamespace(active=None, pending_restore=None),
                )
                self.assertTrue(namespace["report_status"](extension))
                self.assertEqual(
                    ["Speech status unavailable. The braille display of the connected computer is turned off."], messages
                )
