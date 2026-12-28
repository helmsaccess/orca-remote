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


class SessionPackageTests(unittest.TestCase):
    def builder(self):
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "orca_package_builder", root / "tools/build-extension.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return root, module

    def test_session_modules_import_without_synthetic_parent_package(self):
        root, builder = self.builder()
        template = ast.parse((root / "orca_extension/orca_remote_session.py").read_text())
        imports = [
            node for node in template.body if isinstance(node, ast.ImportFrom) and node.level
        ]
        self.assertTrue(imports)
        name = "orca_user_extension.session_package_contract_test"
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            builder.copy_session_modules(root / "src/orca_remote", target)
            self.assertEqual(
                set(builder.SESSION_MODULES), {path.name for path in target.glob("*.py")}
            )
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
                self.assertEqual("session.json", module.SESSION_INFO)
                self.assertIn("logon_failed", module.MESSAGES)
                # The dialog imports its sibling connections module relatively.
                importlib.import_module(name + ".connection_dialog")
            finally:
                for loaded in tuple(sys.modules):
                    if loaded == name or loaded.startswith(name + "."):
                        sys.modules.pop(loaded)

    def test_session_host_runs_from_the_installed_backend(self):
        root, builder = self.builder()
        with tempfile.TemporaryDirectory() as directory:
            stage = Path(directory)
            builder.copy_backend(root / "src/orca_remote", stage)
            builder.copy_session_modules(root / "src/orca_remote", stage)
            self.assertTrue((stage / "_backend/orca_remote/session_host.py").is_file())
            self.assertTrue((stage / "session_keys.py").is_file())
            # The flat modules import each other relative to the extension package.
            package = types.ModuleType("flat_session")
            package.__path__ = [str(stage)]
            sys.modules["flat_session"] = package
            self.addCleanup(sys.modules.pop, "flat_session", None)
            for name in ("session_keys", "session_errors", "connections"):
                self.addCleanup(sys.modules.pop, f"flat_session.{name}", None)
            flat = importlib.import_module("flat_session.connections")
            self.assertEqual((stage / "_backend").resolve(), flat.backend_root())
        from orca_remote import connections

        self.assertEqual((root / "src").resolve(), connections.backend_root())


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
            controller=controller, _braille=routing, _stop_backend=lambda: None, _runtime=None,
            _explain_stored_values=lambda: None, _publish_stored_values=lambda: None,
            _refresh_voices=lambda _output: None,
        )
        namespace["report_status"](extension)
        self.assertIn("Local braille could not be restored yet. Retrying.", messages[-1])
        namespace["_update_connection"](extension)
        self.assertEqual([True], calls)
        self.assertIsNone(routing.pending_restore)
        self.assertFalse(routing.automatic)
        namespace["report_status"](extension)
        self.assertIn("The braille display of the connected computer is turned off.", messages[-1])
