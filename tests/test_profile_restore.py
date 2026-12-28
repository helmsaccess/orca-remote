from __future__ import annotations

import unittest
from types import SimpleNamespace

from orca_remote.profile_restore import SchemaDirectorySettings, restore_profiles


class Store:
    def __init__(self, value, writable=True):
        self.value = value
        self.writable = writable

    def get_string(self, key):
        return self.value

    def get_user_value(self, key):
        return SimpleNamespace(unpack=lambda: self.value)

    def set_string(self, key, value):
        if self.writable:
            self.value = value
        return self.writable


class ProfileRestoreTests(unittest.TestCase):
    def factory(self, stores):
        return SimpleNamespace(new_with_path=lambda schema, path: stores[path], sync=lambda: None)

    def stores(self):
        root = "/org/gnome/orca/default/"
        return {
            root + "speech/": Store("orca-remote"),
            root + "extensions/orca-remote-control/": Store({"fallback": "espeak-ng"}),
        }

    def test_restore_and_rollback(self):
        stores = self.stores()
        speech = stores["/org/gnome/orca/default/speech/"]
        rollback = restore_profiles(["default"], self.factory(stores))
        self.assertEqual("espeak-ng", speech.value)
        rollback()
        self.assertEqual("orca-remote", speech.value)

    def test_manual_change_is_preserved_on_removal_and_rollback(self):
        stores = self.stores()
        speech = stores["/org/gnome/orca/default/speech/"]
        speech.value = "other"
        restore_profiles(["default"], self.factory(stores))
        self.assertEqual("other", speech.value)
        speech.value = "orca-remote"
        rollback = restore_profiles(["default"], self.factory(stores))
        speech.value = "user-choice"
        rollback()
        self.assertEqual("user-choice", speech.value)

    def test_unwritable_or_missing_fallback_blocks_removal(self):
        stores = self.stores()
        speech = stores["/org/gnome/orca/default/speech/"]
        speech.writable = False
        with self.assertRaises(RuntimeError):
            restore_profiles(["default"], self.factory(stores))
        self.assertEqual("orca-remote", speech.value)
        speech.writable = True
        stores["/org/gnome/orca/default/extensions/orca-remote-control/"].value = None
        with self.assertRaises(RuntimeError):
            restore_profiles(["default"], self.factory(stores))
        self.assertEqual("orca-remote", speech.value)

    def test_invalid_profile_rolls_back_previous_profile(self):
        stores = self.stores()
        with self.assertRaises(ValueError):
            restore_profiles(["default", "../other"], self.factory(stores))
        self.assertEqual("orca-remote", stores["/org/gnome/orca/default/speech/"].value)

    def test_another_orca_build_uses_its_own_settings(self):
        root = "/org/example/orca-next/default/"
        stores = {
            root + "speech/": Store("orca-remote"),
            root + "extensions/orca-remote-control/": Store({"fallback": "espeak-ng"}),
        }
        schemas = []

        def new_with_path(schema, path):
            schemas.append(schema)
            return stores[path]

        factory = SimpleNamespace(new_with_path=new_with_path, sync=lambda: None)
        restore_profiles(["default"], factory, "org.example.Orca-Next")
        self.assertEqual("espeak-ng", stores[root + "speech/"].value)
        self.assertEqual(
            ["org.example.Orca-Next.Speech", "org.example.Orca-Next.Extensions"], schemas
        )

    def test_schemas_of_a_build_come_from_its_directory(self):
        calls = []

        class Source:
            def lookup(self, schema, recursive):
                calls.append(("lookup", schema, recursive))
                return None if schema == "missing" else f"schema:{schema}"

        def new_from_directory(directory, parent, trusted):
            calls.append(("directory", directory, parent, trusted))
            return Source()

        gio = SimpleNamespace(
            Settings=SimpleNamespace(
                new_full=lambda schema, backend, path: (schema, backend, path),
                sync=lambda: calls.append(("sync",)),
            ),
            SettingsSchemaSource=SimpleNamespace(
                get_default=lambda: "system", new_from_directory=new_from_directory
            ),
        )
        settings = SchemaDirectorySettings(gio, "/opt/next/share/glib-2.0/schemas")
        self.assertEqual(
            ("schema:org.example.Speech", None, "/org/example/default/speech/"),
            settings.new_with_path("org.example.Speech", "/org/example/default/speech/"),
        )
        with self.assertRaisesRegex(RuntimeError, "missing"):
            settings.new_with_path("missing", "/x/")
        settings.sync()
        self.assertEqual(
            [
                ("directory", "/opt/next/share/glib-2.0/schemas", "system", False),
                ("lookup", "org.example.Speech", True),
                ("lookup", "missing", True),
                ("sync",),
            ],
            calls,
        )
