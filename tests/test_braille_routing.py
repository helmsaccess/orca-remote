from __future__ import annotations

import unittest
from pathlib import Path

from orca_remote.braille_routing import BrailleRouting
from orca_remote.braille_runtime import EndpointInfo


class Controller:
    def __init__(self):
        self.enabled = False
        self.calls = []
        self.fail_enable = False
        self.fail_disable = False

    def get_value_internal(self, module, name):
        return self.enabled

    def set_value_internal(self, module, name, value):
        self.calls.append(value)
        if (self.fail_enable and value) or (self.fail_disable and not value):
            return False
        self.enabled = value
        return True


class BrailleRoutingTests(unittest.TestCase):
    def setUp(self):
        self.controller = Controller()
        self.environment = {"BRLAPI_HOST": "original:1"}
        self.routing = BrailleRouting(self.controller, self.environment)
        self.info = EndpointInfo(50000, 100, 40, 1, Path("/private/auth"))

    def test_native_property_and_environment_are_restored(self):
        self.assertTrue(self.routing.update(self.info, 0))
        self.assertTrue(self.controller.enabled)
        self.assertEqual(self.info.host, self.environment["BRLAPI_HOST"])
        self.assertTrue(self.routing.restore())
        self.assertFalse(self.controller.enabled)
        self.assertEqual({"BRLAPI_HOST": "original:1"}, self.environment)

    def test_manual_native_braille_disable_wins(self):
        self.routing.update(self.info, 0)
        self.controller.enabled = False
        self.assertTrue(self.routing.update(self.info, 1))
        self.assertFalse(self.routing.automatic)
        self.assertFalse(self.controller.enabled)
        self.assertFalse(self.routing.update(self.info, 2))

    def test_manual_disable_survives_failed_restore_and_extension_retry(self):
        self.controller.enabled = True
        self.assertTrue(self.routing.update(self.info, 0))
        self.controller.enabled = False
        self.controller.fail_disable = True
        self.assertFalse(self.routing.update(self.info, 1))
        self.assertFalse(self.routing.automatic)
        self.controller.fail_disable = False
        self.routing.disable()
        self.assertFalse(self.controller.enabled)
        self.assertIsNone(self.routing.active)
        self.assertEqual({"BRLAPI_HOST": "original:1"}, self.environment)

    def test_resize_refreshes_orca_51_native_dimensions_through_public_property(self):
        self.routing.update(self.info, 0)
        calls = list(self.controller.calls)
        resized = EndpointInfo(50000, 100, 80, 1, self.info.auth)
        self.assertTrue(self.routing.update(resized, 1))
        self.assertEqual(calls + [False, True], self.controller.calls)
        self.assertEqual(self.info.host, self.environment["BRLAPI_HOST"])
        self.assertEqual(resized, self.routing.active)

    def test_failed_resize_restores_endpoint_and_allows_retry(self):
        self.assertTrue(self.routing.update(self.info, 0))
        resized = EndpointInfo(50000, 100, 80, 1, self.info.auth)
        self.controller.fail_enable = True
        self.assertFalse(self.routing.update(resized, 1))
        self.assertIsNone(self.routing.active)
        self.assertEqual({"BRLAPI_HOST": "original:1"}, self.environment)
        self.assertFalse(self.controller.enabled)
        self.assertTrue(self.routing.automatic)
        self.controller.fail_enable = False
        self.assertTrue(self.routing.update(resized, 2))
        self.assertTrue(self.controller.enabled)
        self.assertEqual(resized, self.routing.active)
        self.assertTrue(self.routing.restore())
        self.assertEqual({"BRLAPI_HOST": "original:1"}, self.environment)
        self.assertFalse(self.controller.enabled)

    def test_failed_local_restore_preserves_original_enabled_preference(self):
        self.controller.enabled = True
        self.assertTrue(self.routing.update(self.info, 0))
        resized = EndpointInfo(50000, 100, 80, 1, self.info.auth)
        self.controller.fail_enable = True
        self.assertFalse(self.routing.update(resized, 1))
        self.assertIs(self.routing.pending_restore, True)
        self.assertFalse(self.routing.update(resized, 2))
        self.assertTrue(self.routing.previous_enabled)
        self.assertEqual({"BRLAPI_HOST": "original:1"}, self.environment)
        self.controller.fail_enable = False
        self.assertTrue(self.routing.update(resized, 3))
        self.assertIsNone(self.routing.pending_restore)
        self.assertTrue(self.routing.restore())
        self.assertTrue(self.controller.enabled)
        self.assertEqual({"BRLAPI_HOST": "original:1"}, self.environment)

    def test_failed_restore_is_reported_and_retried_without_remote_endpoint(self):
        self.controller.enabled = True
        self.routing.update(self.info, 0)
        self.controller.fail_enable = True
        self.assertFalse(self.routing.restore())
        self.assertIs(self.routing.pending_restore, True)
        self.controller.fail_enable = False
        self.routing.update(None, 1)
        self.assertTrue(self.controller.enabled)
        self.assertIsNone(self.routing.pending_restore)
        self.assertIsNone(self.routing.active)

    def test_unchanged_dimensions_do_not_reconnect_native_provider(self):
        self.routing.update(self.info, 0)
        calls = list(self.controller.calls)
        self.assertFalse(self.routing.update(self.info, 1))
        self.assertEqual(calls, self.controller.calls)

    def test_short_negotiation_gap_does_not_flap_provider(self):
        self.routing.update(self.info, 0)
        self.assertFalse(self.routing.update(None, 1))
        self.assertFalse(self.routing.update(self.info, 1.5))
        self.assertEqual(self.info, self.routing.active)
        self.assertFalse(self.routing.update(None, 2))
        self.assertTrue(self.routing.update(None, 3.1))
        self.assertIsNone(self.routing.active)

    def test_failed_activation_rolls_back_all_environment(self):
        self.controller.fail_enable = True
        self.assertFalse(self.routing.update(self.info, 0))
        self.assertEqual({"BRLAPI_HOST": "original:1"}, self.environment)
        self.assertFalse(self.controller.enabled)
        self.assertIsNone(self.routing.active)

    def test_shutdown_does_not_call_controller(self):
        self.routing.update(self.info, 0)
        calls = list(self.controller.calls)
        self.routing.cleanup_environment()
        self.assertEqual(calls, self.controller.calls)
        self.assertEqual({"BRLAPI_HOST": "original:1"}, self.environment)


if __name__ == "__main__":
    unittest.main()
