from __future__ import annotations

import unittest

from orca_remote.x11 import WindowFacts, focus_target

DOCK = ("_NET_WM_WINDOW_TYPE_DOCK",)
DESKTOP = ("_NET_WM_WINDOW_TYPE_DESKTOP",)
NORMAL = ("_NET_WM_WINDOW_TYPE_NORMAL",)
HIDDEN = ("_NET_WM_STATE_HIDDEN",)


class FocusTargetTests(unittest.TestCase):
    def test_the_topmost_ordinary_window_is_taken(self):
        windows = [WindowFacts(1, DESKTOP), WindowFacts(2, NORMAL), WindowFacts(3, NORMAL)]
        self.assertEqual(3, focus_target(windows, None))

    def test_panels_and_minimized_windows_are_left_alone(self):
        windows = [
            WindowFacts(1, DESKTOP),
            WindowFacts(2, NORMAL),
            WindowFacts(3, NORMAL, HIDDEN),
            WindowFacts(4, DOCK),
        ]
        self.assertEqual(2, focus_target(windows, None))

    def test_windows_of_other_workspaces_are_left_alone(self):
        windows = [
            WindowFacts(1, NORMAL, desktop=0),
            WindowFacts(2, NORMAL, desktop=0xFFFFFFFF),
            WindowFacts(3, NORMAL, desktop=1),
        ]
        self.assertEqual(2, focus_target(windows, 0))
        self.assertEqual(3, focus_target(windows, 1))
        self.assertEqual(3, focus_target(windows, None))

    def test_the_desktop_is_taken_only_without_another_window(self):
        windows = [WindowFacts(1, DESKTOP), WindowFacts(2, DOCK), WindowFacts(3, NORMAL, HIDDEN)]
        self.assertEqual(1, focus_target(windows, None))
        self.assertEqual(2, focus_target([WindowFacts(1, DESKTOP), WindowFacts(2)], None))

    def test_without_a_usable_window_there_is_no_target(self):
        self.assertIsNone(focus_target([], 0))
        self.assertIsNone(focus_target([WindowFacts(1, DOCK)], 0))


if __name__ == "__main__":
    unittest.main()
