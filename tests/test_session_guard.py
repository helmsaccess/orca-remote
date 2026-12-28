"""When the session host ends a session without remote speech."""

from __future__ import annotations

import unittest

from orca_remote.session_guard import Decision, SpeechGuard


def guard() -> SpeechGuard:
    return SpeechGuard(100.0, desktop_seconds=60, warn_seconds=30, end_seconds=60, settle_seconds=3)


class RefusalTests(unittest.TestCase):
    def test_a_refused_remote_side_ends_the_session_after_the_time_to_settle(self):
        watch = guard()
        watch.desktop_appeared(105)
        watch.refused(False, None, 110)
        self.assertIsNone(watch.check(110, False))
        self.assertIsNone(watch.check(112.9, False))
        self.assertEqual(Decision(end="incompatible_older"), watch.check(113, False))

    def test_repeated_refusals_do_not_put_the_end_off(self):
        watch = guard()
        watch.desktop_appeared(105)
        for now in (110, 110.5, 111, 111.5, 112, 112.5, 113):
            watch.refused(False, None, now)
        self.assertEqual(Decision(end="incompatible_older"), watch.check(113, False))

    def test_a_refusal_that_names_the_peer_replaces_one_that_could_not(self):
        watch = guard()
        watch.refused(False, None, 110)
        watch.refused(True, "RD Access Orca Mod 9.0", 110.5)
        watch.refused(False, None, 111)
        watch.refused(False, "RD Access Orca Mod 1.0", 111.5)
        self.assertEqual(
            Decision(end="incompatible_newer", peer="RD Access Orca Mod 9.0"),
            watch.check(113, False),
        )

    def test_a_named_older_peer_is_named(self):
        watch = guard()
        watch.refused(False, "RD Access Orca Mod 2.0.5-orca.20", 110)
        self.assertEqual(
            Decision(end="incompatible_older", peer="RD Access Orca Mod 2.0.5-orca.20"),
            watch.check(120, False),
        )

    def test_a_refusal_followed_by_working_speech_does_not_end_the_session(self):
        # A compatible peer whose first bytes were cut off, accepted on its next try.
        watch = guard()
        watch.desktop_appeared(105)
        watch.refused(False, None, 110)
        self.assertIsNone(watch.check(111, True))
        self.assertIsNone(watch.check(500, True))

    def test_a_refusal_while_speech_works_is_ignored(self):
        # The braille channel refuses; the same remote software already speaks.
        watch = guard()
        watch.desktop_appeared(105)
        self.assertIsNone(watch.check(106, True))
        watch.refused(False, None, 110)
        self.assertIsNone(watch.check(120, True))


class SilenceTests(unittest.TestCase):
    def test_a_desktop_without_speech_is_announced_once_and_then_ended(self):
        watch = guard()
        self.assertIsNone(watch.check(104, False))
        watch.desktop_appeared(105)
        watch.desktop_appeared(120)
        self.assertIsNone(watch.check(134.9, False))
        self.assertEqual(Decision(notice="no_remote_speech"), watch.check(135, False))
        self.assertIsNone(watch.check(136, False))
        self.assertIsNone(watch.check(164.9, False))
        self.assertEqual(Decision(end="silent_session"), watch.check(165, False))
        self.assertEqual(Decision(end="silent_session"), watch.check(166, False))

    def test_speech_in_time_keeps_the_session(self):
        watch = guard()
        watch.desktop_appeared(105)
        self.assertEqual(Decision(notice="no_remote_speech"), watch.check(140, False))
        self.assertIsNone(watch.check(150, True))
        self.assertIsNone(watch.check(1000, True))

    def test_a_session_that_had_speech_is_not_ended_for_silence(self):
        watch = guard()
        watch.desktop_appeared(105)
        self.assertIsNone(watch.check(110, True))
        self.assertIsNone(watch.check(100000, True))

    def test_a_connection_without_a_desktop_is_ended(self):
        watch = guard()
        self.assertIsNone(watch.check(159.9, False))
        self.assertEqual(Decision(end="connect_failed"), watch.check(160, False))

    def test_the_time_for_the_desktop_ends_when_it_appears(self):
        watch = guard()
        watch.desktop_appeared(159)
        self.assertIsNone(watch.check(170, False))
        self.assertEqual(Decision(notice="no_remote_speech"), watch.check(189, False))


if __name__ == "__main__":
    unittest.main()
