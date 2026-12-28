from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from orca_remote.user_install import (
    BEGIN,
    Installer,
    Layout,
    Orca,
    approve,
    client_role_supported,
    has_explicit_modules,
    identify,
    identify_all,
    orca_version,
    prerequisites,
    restore_orca_profiles,
    selected_programs,
    verified_orca,
)


class UserInstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.patcher = patch.object(Path, "home", return_value=self.home)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.layout = Layout(
            self.home / ".local/share",
            self.home / ".config",
            self.home / ".local/state",
            self.home / "speechd.conf",
        )
        self.layout.global_config.write_text('# System defaults\nDefaultModule "espeak-ng"\n')
        self.source = self.home / "payload"
        self.source.mkdir()
        (self.source / "__init__.py").write_text('VERSION = "test"\n')
        self.session_source = self.home / "orca_remote_session"
        self.session_source.mkdir()
        (self.session_source / "__init__.py").write_text('VERSION = "test"\n')
        self.calls = []
        self.installer = Installer(self.layout, self.calls.append)

    def test_failed_uninstall_rolls_back_profile_before_reapproval(self):
        self.installer.install(self.source)
        original = self.layout.receipt.read_bytes()
        events = []
        self.installer.approval = lambda remove: events.append(("approval", remove))

        def cleanup():
            events.append(("profile", "restored"))
            return lambda: events.append(("profile", "rollback"))

        self.installer.profile_cleanup = cleanup
        with (
            patch("orca_remote.user_install.atomic_write", side_effect=OSError("test failure")),
            self.assertRaises(OSError),
        ):
            self.installer.uninstall()
        self.assertEqual(
            [
                ("approval", True),
                ("profile", "restored"),
                ("profile", "rollback"),
                ("approval", False),
            ],
            events,
        )
        self.assertEqual(original, self.layout.receipt.read_bytes())

    def test_auto_discovery_preserves_system_modules_and_idempotent_update(self):
        self.installer.install(self.source)
        self.assertFalse(self.layout.speech_config.exists())
        self.assertTrue(self.layout.wrapper.read_text().startswith("#!/usr/bin/python3\n"))
        self.assertEqual(0o700, stat.S_IMODE(self.layout.wrapper.stat().st_mode))
        receipt = self.layout.receipt.read_bytes()
        self.installer.install(self.source)
        self.assertEqual(receipt, self.layout.receipt.read_bytes())
        self.assertEqual(0o600, stat.S_IMODE(self.layout.receipt.stat().st_mode))
        self.installer.uninstall()
        self.assertFalse(self.layout.wrapper.exists())
        self.assertFalse(self.layout.receipt.exists())
        self.assertEqual([False, False, True], self.calls)
        self.installer.install(self.source)

    def test_session_package_installed_tracked_and_removed(self):
        (self.session_source / "session_keys.py").write_text("# flat module\n")
        self.installer.install(self.source)
        self.assertTrue((self.layout.session_package / "session_keys.py").is_file())
        files = json.loads(self.layout.receipt.read_text())["files"]
        self.assertIn(str(self.layout.session_package / "__init__.py"), files)
        self.assertIn(str(self.layout.package / "__init__.py"), files)
        receipt = self.layout.receipt.read_bytes()
        self.installer.install(self.source)
        self.assertEqual(receipt, self.layout.receipt.read_bytes())
        self.installer.uninstall()
        self.assertFalse(self.layout.session_package.exists())
        self.assertFalse(self.layout.package.exists())
        self.assertFalse(self.layout.receipt.exists())

    def test_payload_without_session_package_refused(self):
        shutil.rmtree(self.session_source)
        with self.assertRaisesRegex(ValueError, "Unvollständiges"):
            self.installer.install(self.source)
        self.assertFalse(self.layout.receipt.exists())

    def test_session_package_with_unmanaged_files_refused(self):
        self.layout.session_package.mkdir(parents=True)
        (self.layout.session_package / "foreign.py").write_text("x")
        (self.layout.session_package / "link").symlink_to("foreign.py")
        with self.assertRaisesRegex(ValueError, "Unverwaltetes"):
            self.installer.install(self.source)

    def test_import_caches_in_payload_are_not_installed(self):
        cache = self.source / "__pycache__/__init__.cpython-313.pyc"
        cache.parent.mkdir()
        cache.write_bytes(b"bootstrap import cache")
        self.installer.install(self.source)
        receipt = self.layout.receipt.read_bytes()
        self.assertFalse((self.layout.package / cache.relative_to(self.source)).exists())
        cache.write_bytes(b"next bootstrap cache")
        self.installer.install(self.source)
        self.assertEqual(receipt, self.layout.receipt.read_bytes())

    def test_legacy_managed_runtime_cache_is_no_longer_managed(self):
        self.installer.install(self.source)
        cache = self.layout.package / "__pycache__/__init__.cpython-313.pyc"
        cache.parent.mkdir()
        cache.write_bytes(b"regenerated by Orca")
        receipt = json.loads(self.layout.receipt.read_text())
        receipt["files"][str(cache)] = {
            "original": None, "mode": 384, "installed": "old bootstrap cache hash"
        }
        self.layout.receipt.write_text(json.dumps(receipt))
        self.installer.install(self.source)
        receipt = self.layout.receipt.read_bytes()
        self.assertNotIn(str(cache), json.loads(receipt)["files"])
        self.installer.install(self.source)
        self.assertEqual(receipt, self.layout.receipt.read_bytes())
        self.installer.uninstall()
        self.assertFalse(cache.exists())

    def test_cache_directory_from_speech_dispatcher_umask_does_not_block_uninstall(self):
        self.installer.install(self.source)
        cache = self.layout.package / "__pycache__/__init__.cpython-313.pyc"
        cache.parent.mkdir()
        # Speech Dispatcher runs output modules with umask 007.
        cache.parent.chmod(0o770)
        cache.write_bytes(b"generated by the speech module")
        self.installer.uninstall()
        self.assertFalse(self.layout.package.exists())
        self.assertFalse(self.layout.receipt.exists())

    def test_generated_python_caches_do_not_prevent_reinstallation(self):
        self.installer.install(self.source)
        cache = self.layout.package / "__pycache__/__init__.cpython-313.pyc"
        cache.parent.mkdir()
        cache.write_bytes(b"generated cache")
        self.installer.uninstall()
        self.assertFalse(cache.exists())
        self.installer.install(self.source)

    def test_explicit_global_config_copied_then_removed_on_uninstall(self):
        original = 'AddModule "espeak-ng" "sd_espeak-ng"\nAudioOutputMethod "pipewire"\n'
        self.layout.global_config.write_text(original)
        self.installer.install(self.source)
        config = self.layout.speech_config.read_text()
        self.assertTrue(config.startswith(original))
        self.assertEqual(1, config.count(BEGIN))
        self.installer.install(self.source)
        self.assertEqual(config, self.layout.speech_config.read_text())
        self.installer.uninstall()
        self.assertFalse(self.layout.speech_config.exists())
        self.assertEqual(original, self.layout.global_config.read_text())

    def test_user_config_without_final_newline_restored_exactly(self):
        self.layout.speech_config.parent.mkdir(parents=True)
        original = b'AddModule "espeak-ng" "sd_espeak-ng"'
        self.layout.speech_config.write_bytes(original)
        self.installer.install(self.source)
        self.installer.uninstall()
        self.assertEqual(original, self.layout.speech_config.read_bytes())

    def test_user_changes_outside_managed_block_survive_update_and_uninstall(self):
        self.layout.global_config.write_text('AddModule "espeak-ng" "sd_espeak-ng"\n')
        self.installer.install(self.source)
        with self.layout.speech_config.open("a") as stream:
            stream.write("DefaultRate 23\n")
        self.installer.install(self.source)
        self.installer.uninstall()
        content = self.layout.speech_config.read_text()
        self.assertIn("DefaultRate 23", content)
        self.assertNotIn(BEGIN, content)
        self.assertNotIn("orca-remote", content)

    def test_failed_update_restores_previous_payload_and_receipt(self):
        self.installer.install(self.source)
        original = (self.layout.package / "__init__.py").read_bytes()
        receipt = self.layout.receipt.read_bytes()
        (self.source / "__init__.py").write_text('VERSION = "updated"\n')
        calls = []

        def approval(remove):
            calls.append(remove)
            if len(calls) == 1:
                raise RuntimeError("simulated approval failure")

        with self.assertRaisesRegex(RuntimeError, "simulated"):
            Installer(self.layout, approval).install(self.source)
        self.assertEqual(original, (self.layout.package / "__init__.py").read_bytes())
        self.assertEqual(receipt, self.layout.receipt.read_bytes())
        self.assertEqual([False, False], calls)

    def test_failed_first_install_can_be_retried(self):
        nested = self.source / "_backend/orca_remote/module.py"
        nested.parent.mkdir(parents=True)
        nested.write_text("# nested backend\n")
        def failure(remove):
            raise RuntimeError("approval unavailable")

        with self.assertRaises(RuntimeError):
            Installer(self.layout, failure).install(self.source)
        self.assertFalse(self.layout.receipt.exists())
        self.installer.install(self.source)

    def test_unmanaged_directory_symlink_is_not_empty_scaffolding(self):
        foreign = self.home / "foreign"
        foreign.mkdir()
        self.layout.package.mkdir(parents=True)
        link = self.layout.package / "_backend"
        link.symlink_to(foreign, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Unverwaltetes"):
            self.installer.install(self.source)
        self.assertTrue(link.is_symlink())
        self.assertFalse(self.layout.receipt.exists())

    def test_modified_payload_refused_without_partial_writes(self):
        self.installer.install(self.source)
        target = self.layout.package / "__init__.py"
        target.write_text("user customization\n")
        receipt = self.layout.receipt.read_bytes()
        for operation in (lambda: self.installer.install(self.source), self.installer.uninstall):
            with self.assertRaisesRegex(ValueError, "Geänderte"):
                operation()
            self.assertEqual("user customization\n", target.read_text())
            self.assertEqual(receipt, self.layout.receipt.read_bytes())

    def test_retired_update_file_restores_original_and_releases_ownership(self):
        self.installer.install(self.source)
        target = self.layout.package / "optional.py"
        target.write_bytes(b"user original")
        target.chmod(0o640)
        addition = self.source / "optional.py"
        addition.write_bytes(b"managed implementation")
        self.installer.install(self.source)
        addition.unlink()
        self.installer.install(self.source)
        self.assertEqual(b"user original", target.read_bytes())
        self.assertEqual(0o640, stat.S_IMODE(target.stat().st_mode))
        receipt = json.loads(self.layout.receipt.read_text())
        self.assertNotIn(str(target), receipt["files"])
        target.write_bytes(b"user continued editing")
        self.installer.uninstall()
        self.assertEqual(b"user continued editing", target.read_bytes())

    def test_empty_preexisting_wrapper_restored_after_update_and_uninstall(self):
        self.layout.wrapper.parent.mkdir(parents=True)
        self.layout.wrapper.write_bytes(b"")
        self.layout.wrapper.chmod(0o640)
        self.installer.install(self.source)
        (self.source / "__init__.py").write_text('VERSION = "updated"\n')
        self.installer.install(self.source)
        self.installer.uninstall()
        self.assertTrue(self.layout.wrapper.is_file())
        self.assertEqual(b"", self.layout.wrapper.read_bytes())
        self.assertEqual(0o640, stat.S_IMODE(self.layout.wrapper.stat().st_mode))

    def test_wrapper_before_install_restored(self):
        self.layout.wrapper.parent.mkdir(parents=True)
        self.layout.wrapper.write_bytes(b"old wrapper")
        self.layout.wrapper.chmod(0o744)
        self.installer.install(self.source)
        self.installer.uninstall()
        self.assertEqual(b"old wrapper", self.layout.wrapper.read_bytes())
        self.assertEqual(0o744, stat.S_IMODE(self.layout.wrapper.stat().st_mode))

    def test_symlink_and_parent_escape_refused(self):
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        self.layout.data.mkdir(parents=True)
        (self.layout.data / "orca").symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Unsicheres"):
            self.installer.install(self.source)
        self.assertEqual([], list(elsewhere.iterdir()))

    def test_broken_managed_block_refused(self):
        self.layout.speech_config.parent.mkdir(parents=True)
        self.layout.speech_config.write_text(BEGIN + "bad\n")
        with self.assertRaises(ValueError):
            self.installer.install(self.source)
        self.assertFalse(self.layout.receipt.exists())

    def test_include_can_select_explicit_modules(self):
        included = self.home / "modules.conf"
        included.write_text('AddModule "espeak-ng" "sd_espeak-ng"\n')
        self.layout.global_config.write_text(f'Include "{included}"\n')
        self.assertTrue(has_explicit_modules(self.layout.global_config))
        included.write_text(f'Include "{self.layout.global_config}"\n')
        self.assertFalse(has_explicit_modules(self.layout.global_config))

    def test_unmanaged_remote_entry_refused_even_after_local_module(self):
        self.layout.global_config.write_text(
            'AddModule "espeak-ng" "sd_espeak-ng"\nAddModule "orca-remote" "old"\n'
        )
        with self.assertRaisesRegex(ValueError, "Nicht verwalteter"):
            self.installer.install(self.source)


class OrcaProgramInstallTests(unittest.TestCase):
    """Installation for an Orca build with its own program name, next to Orca."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        patcher = patch.object(Path, "home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.home / "speechd.conf").write_text('DefaultModule "espeak-ng"\n')
        self.source = self.home / "payload"
        self.source.mkdir()
        (self.source / "__init__.py").write_text('VERSION = "test"\n')
        session = self.home / "orca_remote_session"
        session.mkdir()
        (session / "__init__.py").write_text('VERSION = "test"\n')

    def installer(self, *programs: str) -> Installer:
        layout = Layout(
            self.home / ".local/share",
            self.home / ".config",
            self.home / ".local/state",
            self.home / "speechd.conf",
            programs,
        )
        installer = Installer(layout, lambda remove: None)
        installer.programs = programs
        return installer

    def test_both_packages_installed_for_every_program_and_removed(self):
        installer = self.installer("orca", "orca-next")
        installer.install(self.source)
        data = self.home / ".local/share"
        extensions = [data / name / "extensions" for name in installer.programs]
        for directory in extensions:
            self.assertTrue((directory / "orca_remote_control/__init__.py").is_file())
            self.assertTrue((directory / "orca_remote_session/__init__.py").is_file())
        # One Speech Dispatcher module serves all of them, from the first program's package.
        self.assertIn(
            str(extensions[0] / "orca_remote_control/_backend"),
            installer.layout.wrapper.read_text(),
        )
        receipt = json.loads(installer.layout.receipt.read_text())
        self.assertEqual(["orca", "orca-next"], receipt["programs"])
        self.assertEqual(("orca", "orca-next"), installer.recorded_programs())
        receipt = installer.layout.receipt.read_bytes()
        installer.install(self.source)
        self.assertEqual(receipt, installer.layout.receipt.read_bytes())
        installer.uninstall()
        for directory in extensions:
            self.assertFalse((directory / "orca_remote_control").exists())
            self.assertFalse((directory / "orca_remote_session").exists())
        self.assertFalse(installer.layout.receipt.exists())

    def test_program_added_to_an_installation(self):
        first = self.installer("orca")
        first.install(self.source)
        wrapper = first.layout.wrapper.read_bytes()
        both = self.installer("orca", "orca-next")
        both.install(self.source)
        self.assertTrue(both.layout.extension("orca-next", "orca_remote_session").is_dir())
        self.assertEqual(wrapper, both.layout.wrapper.read_bytes())
        both.uninstall()
        self.assertFalse(both.layout.extension("orca", "orca_remote_control").exists())
        self.assertFalse(both.layout.extension("orca-next", "orca_remote_control").exists())

    def test_unmanaged_copy_in_the_directory_of_an_added_program_refused(self):
        self.installer("orca").install(self.source)
        both = self.installer("orca", "orca-next")
        copy = both.layout.extension("orca-next", "orca_remote_control")
        copy.mkdir(parents=True)
        (copy / "__init__.py").write_text("copied by hand\n")
        receipt = both.layout.receipt.read_bytes()
        with self.assertRaisesRegex(ValueError, "Unverwaltetes"):
            both.install(self.source)
        self.assertEqual("copied by hand\n", (copy / "__init__.py").read_text())
        self.assertEqual(receipt, both.layout.receipt.read_bytes())

    def test_receipt_without_programs_is_an_installation_for_orca(self):
        installer = self.installer("orca")
        installer.install(self.source)
        receipt = json.loads(installer.layout.receipt.read_text())
        del receipt["programs"]
        installer.layout.receipt.write_text(json.dumps(receipt))
        self.assertEqual(("orca",), installer.recorded_programs())
        receipt["programs"] = ["orca", "../other"]
        installer.layout.receipt.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "Orca-Programme"):
            installer.recorded_programs()

    def test_no_installation_records_no_programs(self):
        self.assertIsNone(self.installer("orca").recorded_programs())


class ProgramSelectionTests(unittest.TestCase):
    def test_default_is_the_installation_then_orca(self):
        self.assertEqual(("orca",), selected_programs(None, None))
        self.assertEqual(("orca", "orca-next"), selected_programs(None, ("orca", "orca-next")))
        self.assertEqual(("orca-next",), selected_programs(["orca-next", "orca-next"], None))

    def test_programs_are_added_after_those_of_the_installation(self):
        self.assertEqual(
            ("orca", "orca-next"), selected_programs(["orca-next", "orca"], ("orca",))
        )

    def test_leaving_out_an_installed_program_refused(self):
        with self.assertRaisesRegex(ValueError, "auch für orca installiert.*--uninstall"):
            selected_programs(["orca-next"], ("orca",))

    def test_program_names_are_plain_names(self):
        for name in ("../orca", "/usr/bin/orca", "", "-x", "a b"):
            with self.assertRaisesRegex(ValueError, "Ungültiger Name"):
                selected_programs([name], None)


class OrcaIdentityTests(unittest.TestCase):
    def launcher(self, directory: str, platform: str | None, name: str = "orca-next") -> str:
        modules = Path(directory, "site")
        (modules / "orca").mkdir(parents=True)
        (modules / "orca/__init__.py").write_text("")
        if platform is not None:
            (modules / "orca/orca_platform.py").write_text(platform)
        launcher = Path(directory, "bin", name)
        launcher.parent.mkdir()
        launcher.write_text(f'#!{sys.executable}\nimport sys\n\nsys.path.insert(1, "{modules}")\n')
        launcher.chmod(0o700)
        return str(launcher)

    def identify(self, platform: str | None, name: str = "orca-next") -> Orca:
        with tempfile.TemporaryDirectory() as directory:
            launcher = self.launcher(directory, platform, name)
            with patch("orca_remote.user_install.shutil.which", return_value=launcher):
                return identify(name)

    def test_build_with_its_own_name_reports_directory_settings_and_schemas(self):
        self.assertEqual(
            Orca(
                "orca-next",
                "orca-next",
                "org.example.Orca-Next",
                "/opt/next/share/glib-2.0/schemas",
            ),
            self.identify(
                'package = "orca-next"\napplication_id = "org.example.Orca-Next"\n'
                'datadir = "/opt/next/share"\n'
            ),
        )

    def test_orca_without_these_values_is_the_distribution_orca(self):
        platform = 'package = "orca"\ndatadir = "/usr/share"\n'
        self.assertEqual(Orca(), self.identify(platform, "orca"))

    def test_unrecognized_launcher_is_orca_only_under_that_name(self):
        self.assertEqual(Orca(), self.identify(None, "orca"))
        with self.assertRaisesRegex(RuntimeError, "nicht gefunden oder nicht erkannt: orca-next"):
            self.identify(None)
        with (
            patch("orca_remote.user_install.shutil.which", return_value=None),
            self.assertRaisesRegex(RuntimeError, "nicht gefunden"),
        ):
            identify("orca-next")

    def test_unexpected_values_refused(self):
        for platform in (
            'package = "../x"\napplication_id = "org.example.Next"\ndatadir = "/opt/share"\n',
            'package = "next"\napplication_id = "next"\ndatadir = "/opt/share"\n',
            'package = "next"\napplication_id = "org.example.Next"\ndatadir = "share"\n',
        ):
            with self.assertRaisesRegex(RuntimeError, "Unerwartete Angaben"):
                self.identify(platform)

    def test_two_programs_with_one_directory_refused(self):
        with (
            patch("orca_remote.user_install.identify", return_value=Orca("x", "orca")),
            self.assertRaisesRegex(ValueError, "dasselbe Benutzerverzeichnis"),
        ):
            identify_all(["orca", "orca-next"])

    def test_profiles_of_every_program_restored_and_undone_together(self):
        events = []

        def restore(application_id, schema_directory):
            if application_id == "fails":
                raise RuntimeError("test failure")
            events.append(("restore", application_id, schema_directory))
            return lambda: events.append(("undo", application_id))

        first, second = Orca(), Orca("orca-next", "orca-next", "org.example.Next", "/schemas")
        with patch("orca_remote.profile_restore.restore_user_profiles", restore):
            restore_orca_profiles([first, second])()
            self.assertEqual(
                [
                    ("restore", "org.gnome.Orca", None),
                    ("restore", "org.example.Next", "/schemas"),
                    ("undo", "org.example.Next"),
                    ("undo", "org.gnome.Orca"),
                ],
                events,
            )
            events.clear()
            with self.assertRaisesRegex(RuntimeError, "test failure"):
                restore_orca_profiles([first, Orca("f", "f", "fails")])
            self.assertEqual(
                [("restore", "org.gnome.Orca", None), ("undo", "org.gnome.Orca")], events
            )


class ApprovalTests(unittest.TestCase):
    def run_approval(self, remove: bool, orcas: tuple[Orca, ...] = (Orca(),)) -> list[list[str]]:
        calls: list[list[str]] = []

        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0)

        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "data"
            for orca in orcas:
                for name in self.installed:
                    (data / orca.directory / "extensions" / name).mkdir(parents=True)
            with (
                patch.dict("os.environ", {"XDG_DATA_HOME": str(data)}),
                patch("subprocess.run", run),
            ):
                approve(remove, orcas)
        return calls

    installed = ("orca_remote_control", "orca_remote_session")

    def test_install_approves(self):
        self.assertEqual(
            self.run_approval(False),
            [
                ["orca", "--approve-extension", "orca_remote_control"],
                ["orca", "--approve-extension", "orca_remote_session"],
            ],
        )

    def test_every_program_approves_the_packages_in_its_own_directory(self):
        self.assertEqual(
            self.run_approval(False, (Orca(), Orca("orca-next", "next-data"))),
            [
                ["orca", "--approve-extension", "orca_remote_control"],
                ["orca", "--approve-extension", "orca_remote_session"],
                ["orca-next", "--approve-extension", "orca_remote_control"],
                ["orca-next", "--approve-extension", "orca_remote_session"],
            ],
        )

    def test_removal_succeeds_after_revocation_in_orca_preferences(self):
        # Orca's --revoke-extension exits with 1 for an extension that is not approved.
        self.assertEqual(
            self.run_approval(True),
            [
                ["orca", "--approve-extension", "orca_remote_control"],
                ["orca", "--revoke-extension", "orca_remote_control"],
                ["orca", "--approve-extension", "orca_remote_session"],
                ["orca", "--revoke-extension", "orca_remote_session"],
            ],
        )


    def test_removal_leaves_out_a_package_an_earlier_release_did_not_install(self):
        self.installed = ("orca_remote_control",)
        self.assertEqual(
            self.run_approval(True),
            [
                ["orca", "--approve-extension", "orca_remote_control"],
                ["orca", "--revoke-extension", "orca_remote_control"],
            ],
        )


class OrcaVersionTests(unittest.TestCase):
    def test_version_parsed_from_session_details(self):
        self.assertEqual(
            orca_version("Orca version 52.alpha, AT-SPI2 version: 2.62.2, Session: tty\n"),
            "52.alpha",
        )
        self.assertEqual(
            orca_version("Orca version 51.2 (rev 1a2b3c), AT-SPI2 version: 2.58.1\n"), "51.2"
        )
        self.assertIsNone(orca_version("orca: command failed\n"))

    def test_version_of_a_build_with_its_own_display_name(self):
        self.assertEqual(
            orca_version("Orca SE version 52.alpha, AT-SPI2 version: 2.62.2, Session: tty\n"),
            "52.alpha",
        )
        self.assertIsNone(orca_version("Orca, AT-SPI2 version: 2.62.2\n"))

    def test_version_checked_for_the_named_program(self):
        output = "Orca Next version 50.1, AT-SPI2 version: 2.51.0\n"
        commands = []

        def run(command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

        with (
            patch("platform.machine", return_value="x86_64"),
            patch("subprocess.run", run),
            self.assertRaisesRegex(RuntimeError, r"orca-next 50\.1 \(geprüft"),
        ):
            prerequisites((Orca("orca-next", "orca-next"),))
        self.assertEqual([["orca-next", "--version"]], commands)

    def test_only_verified_versions_accepted(self):
        for version in ("51.0", "51.1", "51.2", "52.alpha"):
            self.assertTrue(verified_orca(version), version)
        for version in (None, "50.1", "51.alpha", "52.alpha.1", "52.beta", "52.0", "520.alpha"):
            self.assertFalse(verified_orca(version), version)

    def test_at_spi_version_does_not_satisfy_orca_check(self):
        output = "Orca version 50.1, AT-SPI2 version: 2.51.0, Session: x11\n"
        with (
            patch("platform.machine", return_value="x86_64"),
            patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, stdout=output, stderr=""),
            ),
            self.assertRaisesRegex(RuntimeError, r"orca 50\.1 \(geprüft: 51\.x, 52\.alpha\)"),
        ):
            prerequisites()


class StandaloneBootstrapTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "tools/installer_bootstrap.py"
        spec = importlib.util.spec_from_file_location("standalone_bootstrap", path)
        self.bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.bootstrap)

    def archive(self, files):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
            archive.writestr(
                "SHA256.json",
                json.dumps(
                    {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
                ),
            )
        data = stream.getvalue()
        self.bootstrap.ARCHIVE_SHA256 = hashlib.sha256(data).hexdigest()
        return data

    def test_verified_payload_only(self):
        data = self.archive(
            {
                "orca_remote_control/_backend/orca_remote/user_install.py": b"# test",
                "orca_remote_session/__init__.py": b"# test",
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            package = self.bootstrap.unpack(data, Path(directory))
            self.assertTrue((package / "_backend/orca_remote/user_install.py").is_file())
            self.assertTrue((package.parent / "orca_remote_session/__init__.py").is_file())
            self.bootstrap.ARCHIVE_SHA256 = "0" * 64
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                self.bootstrap.unpack(data, Path(directory))

    def test_payload_without_session_package_refused(self):
        data = self.archive({"orca_remote_control/_backend/orca_remote/user_install.py": b"# test"})
        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaisesRegex(ValueError, "Sitzungspaket"),
        ):
            self.bootstrap.unpack(data, Path(directory))

    def test_path_traversal_refused_before_extracting(self):
        data = self.archive({"../outside": b"bad"})
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "Paketpfad"):
                self.bootstrap.unpack(data, Path(directory))
            self.assertEqual([], list(Path(directory).iterdir()))

    def test_per_file_hash_checked(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("test.py", b"unexpected")
            archive.writestr("SHA256.json", '{"test.py":"0000"}')
        data = stream.getvalue()
        self.bootstrap.ARCHIVE_SHA256 = hashlib.sha256(data).hexdigest()
        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaisesRegex(ValueError, "Prüfsummen"),
        ):
            self.bootstrap.unpack(data, Path(directory))


if __name__ == "__main__":
    unittest.main()


class ClientRoleCheckTests(unittest.TestCase):
    def check(self, signature: str) -> bool | None:
        with tempfile.TemporaryDirectory() as directory:
            modules = Path(directory, "site")
            (modules / "orca").mkdir(parents=True)
            (modules / "orca/__init__.py").write_text("")
            (modules / "orca/command.py").write_text(
                f"class KeyboardCommand:\n    def __init__(self, {signature}): pass\n"
            )
            launcher = Path(directory, "bin/orca")
            launcher.parent.mkdir()
            launcher.write_text(
                f"#!{sys.executable}\nimport sys\n\nsys.path.insert(1, \"{modules}\")\n"
            )
            launcher.chmod(0o700)
            with patch("orca_remote.user_install.shutil.which", return_value=str(launcher)):
                return client_role_supported()

    def test_the_orca_on_path_is_asked_for_commands_in_sleep_mode(self):
        self.assertTrue(self.check("name, available_in_sleep_mode=False"))
        self.assertFalse(self.check("name"))
