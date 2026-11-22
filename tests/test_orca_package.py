from __future__ import annotations

import ast
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path


class OrcaPackageCompatibilityTests(unittest.TestCase):
    def test_generated_gui_imports_without_synthetic_parent_package(self):
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "orca_package_builder", root / "tools/build-extension.py"
        )
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        template = ast.parse((root / "orca_extension/orca_remote_control.py").read_text())
        imports = [
            node for node in template.body if isinstance(node, ast.ImportFrom) and node.level
        ]
        self.assertTrue(imports)
        # Orca 51.1 places the extension package in sys.modules without creating
        # its synthetic top-level parent. No Orca or GI runtime is imported here.
        name = "orca_user_extension.package_contract_test"
        self.assertNotIn("orca_user_extension", sys.modules)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            builder.copy_gui_adapters(root / "src/orca_remote", target)
            module = types.ModuleType(name)
            module.__path__ = [directory]
            module.__package__ = name
            sys.modules[name] = module
            try:
                exec(  # noqa: S102 - only parsed relative imports from this trusted source template
                    compile(
                        ast.Module(body=imports, type_ignores=[]), "Orca package imports", "exec"
                    ),
                    module.__dict__,
                )
                self.assertEqual("orca-remote", module.REMOTE)
                self.assertTrue(module.RoutingPolicy().automatic)
                self.assertTrue(callable(module.BrailleRouting))
            finally:
                for loaded in tuple(sys.modules):
                    if loaded == name or loaded.startswith(name + "."):
                        sys.modules.pop(loaded)


if __name__ == "__main__":
    unittest.main()


class DisabledBrailleRecoveryTests(unittest.TestCase):
    def test_extension_retries_pending_local_restore_when_remote_is_disabled(self):
        from orca_remote.braille_routing import BrailleRouting

        path = Path(__file__).resolve().parents[1] / "orca_extension/orca_remote_control.py"
        cls = next(n for n in ast.parse(path.read_text()).body if isinstance(n, ast.ClassDef))
        methods = [n for n in cls.body if isinstance(n, ast.FunctionDef)
                   and n.name in ("_update_connection", "report_status")]
        namespace = {"time": types.SimpleNamespace(monotonic=lambda: 1),
                     "_": lambda value: value, "REMOTE": "orca-remote"}
        exec(compile(ast.Module(body=methods, type_ignores=[]), str(path), "exec"), namespace)  # noqa: S102
        calls = []
        messages = []
        controller = types.SimpleNamespace(
            set_value_internal=lambda module, name, value: calls.append(value) or True,
            get_value_internal=lambda *args: "espeak-ng",
            present_message_internal=messages.append,
        )
        routing = BrailleRouting(controller, {})
        routing.pending_restore = True
        extension = types.SimpleNamespace(
            settings=types.SimpleNamespace(get=lambda *args, **kwargs: False),
            controller=controller, _braille=routing, _stop_backend=lambda: None,
        )
        namespace["report_status"](extension)
        self.assertIn("Local braille could not be restored yet. Retrying.", messages[-1])
        namespace["_update_connection"](extension)
        self.assertEqual([True], calls)
        self.assertIsNone(routing.pending_restore)
        self.assertFalse(routing.automatic)
        namespace["report_status"](extension)
        self.assertIn("Remote braille is disabled.", messages[-1])
