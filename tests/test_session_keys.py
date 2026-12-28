from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from orca_remote import session_host, session_keys

CTRL, ALT, SHIFT, SUPER, ORCA, LOCK = 1 << 2, 1 << 3, 1 << 0, 1 << 6, 1 << 8, 1 << 1


class NormalizeTest(unittest.TestCase):
    def test_orders_modifiers_like_xfreerdp(self) -> None:
        self.assertEqual(session_keys.normalize("Alt+Ctrl+Home"), "ctrl+alt+home")
        self.assertEqual(session_keys.normalize("super+shift+x"), "shift+super+x")

    def test_rejects_invalid_combinations(self) -> None:
        for combination in ("home", "shift+a", "ctrl+ctrl+a", "ctrl+alt", "ctrl+foo+a", "ctrl+"):
            with (
                self.subTest(combination=combination),
                self.assertRaises(session_keys.KeyComboError),
            ):
                session_keys.normalize(combination)


class FromBindingTest(unittest.TestCase):
    def test_maps_orca_bindings(self) -> None:
        self.assertEqual(session_keys.from_binding("Home", CTRL | ALT), "ctrl+alt+home")
        self.assertEqual(session_keys.from_binding("s", SHIFT | CTRL | ALT), "shift+ctrl+alt+s")

    def test_uses_the_x11_name_xfreerdp_reports(self) -> None:
        self.assertEqual(session_keys.from_binding("Page_Up", CTRL | ALT), "ctrl+alt+prior")

    def test_ignores_lock_states(self) -> None:
        self.assertEqual(session_keys.from_binding("j", CTRL | ALT | LOCK), "ctrl+alt+j")

    def test_orca_modifier_cannot_be_matched(self) -> None:
        self.assertIsNone(session_keys.from_binding("j", CTRL | ALT | ORCA))

    def test_needs_ctrl_alt_or_super(self) -> None:
        self.assertIsNone(session_keys.from_binding("a", SHIFT))
        self.assertEqual(session_keys.from_binding("a", SUPER), "super+a")


class ListingTest(unittest.TestCase):
    def test_superset_contains_defaults_and_appends_others(self) -> None:
        listed = session_keys.listing(["ctrl+alt+home", "ctrl+super+f5"])
        self.assertIn("ctrl+alt+home", listed)
        self.assertIn("shift+ctrl+alt+s", listed)
        self.assertEqual(listed.count("ctrl+alt+home"), 1)
        self.assertEqual(listed[-1], "ctrl+super+f5")


class ScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp())
        self.bindings = self.directory / "keys"
        self.status = self.directory / "status"
        self.end_keys = self.directory / "end-keys"
        self.end_request = self.directory / "end"
        self.path = self.directory / "action"
        self.path.write_text(
            session_keys.script(
                ["ctrl+alt+home", "ctrl+alt+end"],
                str(self.bindings),
                str(self.status),
                "/bin/false",
                str(self.end_keys),
                str(self.end_request),
            )
        )
        self.path.chmod(0o700)

    def tearDown(self) -> None:
        for path in self.directory.iterdir():
            path.unlink()
        self.directory.rmdir()

    def run_script(self, *args: str) -> str:
        result = subprocess.run(
            [str(self.path), *args], capture_output=True, text=True, timeout=5, check=True
        )
        return result.stdout

    def test_lists_keys_and_marks_the_status_file(self) -> None:
        self.assertEqual(self.run_script("key").split(), ["ctrl+alt+home", "ctrl+alt+end"])
        self.assertEqual(self.status.read_text(), "listed\n")

    def test_keeps_bound_keys_local_and_passes_others(self) -> None:
        session_keys.write_bindings(str(self.bindings), ["ctrl+alt+end"])
        self.assertEqual(self.run_script("key", "ctrl+alt+end"), "key-local\n")
        self.assertEqual(self.run_script("key", "ctrl+alt+home"), "/bin/false\n")

    def test_passes_keys_without_bindings_file(self) -> None:
        self.assertEqual(self.run_script("key", "ctrl+alt+end"), "/bin/false\n")
        self.assertFalse(self.end_request.exists())

    def test_the_end_key_leaves_a_request_and_stays_local(self) -> None:
        session_keys.write_bindings(str(self.bindings), ["ctrl+alt+home", "shift+ctrl+alt+q"])
        session_keys.write_bindings(str(self.end_keys), ["shift+ctrl+alt+q"])
        self.assertEqual(self.run_script("key", "ctrl+alt+home"), "key-local\n")
        self.assertFalse(self.end_request.exists())
        self.assertEqual(self.run_script("key", "shift+ctrl+alt+q"), "key-local\n")
        self.assertTrue(self.end_request.exists())

    def test_the_end_key_works_without_the_bindings_file(self) -> None:
        session_keys.write_bindings(str(self.end_keys), ["shift+ctrl+alt+q"])
        self.assertEqual(self.run_script("key", "shift+ctrl+alt+q"), "key-local\n")
        self.assertTrue(self.end_request.exists())

    def test_an_unwritable_request_file_still_gets_an_answer(self) -> None:
        session_keys.write_bindings(str(self.end_keys), ["shift+ctrl+alt+q"])
        self.end_request.mkdir()
        try:
            self.assertEqual(self.run_script("key", "shift+ctrl+alt+q"), "key-local\n")
        finally:
            self.end_request.rmdir()

    def test_the_default_end_key_is_among_the_listed_keys(self) -> None:
        self.assertIn("shift+alt+backspace", session_keys.superset())
        self.assertIn("end", session_keys.COMMANDS)

    def test_answers_other_requests(self) -> None:
        self.assertEqual(self.run_script("xevent", "FocusIn"), f"{session_keys.NO_EVENT}\n")

    def test_listing_works_with_unwritable_status_file(self) -> None:
        self.status.mkdir()
        try:
            self.assertEqual(self.run_script("key").split(), ["ctrl+alt+home", "ctrl+alt+end"])
        finally:
            self.status.rmdir()


class BindingsFileTest(unittest.TestCase):
    def test_round_trip_skips_invalid_lines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "keys")
            session_keys.write_bindings(path, ["Alt+Ctrl+Home"])
            with open(path, "a", encoding="ascii") as handle:
                handle.write("garbage\n")
            self.assertEqual(session_keys.read_bindings(path), ["ctrl+alt+home"])
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_missing_file_is_empty(self) -> None:
        self.assertEqual(session_keys.read_bindings("/nonexistent/keys"), [])


class ParseArgsTest(unittest.TestCase):
    def test_splits_connection_arguments(self) -> None:
        args, connection = session_host.parse_args(
            ["--title", "T", "--windowed", "--", "/v:host", "/from-stdin"]
        )
        self.assertEqual(args.title, "T")
        self.assertTrue(args.windowed)
        self.assertEqual(connection, ["/v:host", "/from-stdin"])

    def test_rejects_arguments_set_by_the_host(self) -> None:
        for argument in ("/f", "/parent-window:1", "/action-script:x", "+dynamic-resolution"):
            with self.subTest(argument=argument), self.assertRaises(SystemExit):
                session_host.parse_args(["--title", "T", "--", argument])

    def test_requires_separator(self) -> None:
        with self.assertRaises(SystemExit):
            session_host.parse_args(["--title", "T"])


if __name__ == "__main__":
    unittest.main()
