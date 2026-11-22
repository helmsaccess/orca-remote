"""Explicit library selection for distribution and isolated XRDP stacks."""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from orca_remote.transport import XrdpChannel, xrdp_library_path


class LibrarySelectionTests(unittest.TestCase):
    def test_distribution_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(xrdp_library_path(), Path("/usr/lib64/xrdp/libxrdpapi.so"))

    def test_explicit_library_used_for_both_channels(self) -> None:
        selected = "/opt/orca-xrdp-lab/lib/xrdp/libxrdpapi.so"
        for channel in ("NVDA-SPEECH", "NVDA-BRAILLE"):
            with self.subTest(channel=channel), patch.dict(
                os.environ, {"ORCA_REMOTE_XRDP_LIBRARY": selected}, clear=True
            ), patch("os.geteuid", return_value=1001), patch(
                "orca_remote.transport.c.CDLL", side_effect=OSError("test loader")
            ) as loader:
                with self.assertRaisesRegex(OSError, "test loader"):
                    XrdpChannel(channel)
                loader.assert_called_once_with(selected)

    def test_invalid_override_never_loads_library(self) -> None:
        for value in ("", "libxrdpapi.so", "./libxrdpapi.so"):
            with self.subTest(value=value), patch.dict(
                os.environ, {"ORCA_REMOTE_XRDP_LIBRARY": value}, clear=True
            ), patch("os.geteuid", return_value=1001), patch(
                "orca_remote.transport.c.CDLL"
            ) as loader:
                with self.assertRaises(ValueError):
                    XrdpChannel()
                loader.assert_not_called()

    def test_root_is_rejected_before_loading(self) -> None:
        with patch("os.geteuid", return_value=0), patch(
            "orca_remote.transport.c.CDLL"
        ) as loader:
            with self.assertRaises(PermissionError):
                XrdpChannel()
            loader.assert_not_called()
