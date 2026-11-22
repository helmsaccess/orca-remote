from __future__ import annotations

import unittest
from types import SimpleNamespace

from orca_remote.profile_restore import restore_profiles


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
