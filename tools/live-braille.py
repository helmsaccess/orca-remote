#!/usr/bin/env python3
"""Live NVDA-BRAILLE test with a synthetic private native-driver peer.

While it waits, the isolated NVDA lab helper triggers route cell 7, pan left
and pan right. This does not prove physical hardware or Orca translation.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from orca_remote.braille_engine import BrailleEngine
from orca_remote.native_braille import NativeEndpoint
from orca_remote.runtime import RuntimeStatus
from orca_remote.transport import XrdpChannel


def main() -> None:
    runtime = RuntimeStatus()
    native = NativeEndpoint(runtime.directory, os.environ["DISPLAY"])
    engine = BrailleEngine(lambda: XrdpChannel("NVDA-BRAILLE"), native)
    engine.start()
    try:
        if not engine.peer_ready.wait(20):
            raise RuntimeError("No patched NVDA braille peer with a display")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(1)
            peer.connect(str(native.path))
            if peer.recv(8) != b"ORB1\x28\x00\x01\x00":
                raise RuntimeError("Expected isolated 40-cell display")
            if not engine.ready.wait(2):
                raise RuntimeError("Native bridge not ready")
            peer.sendall(b"D\x28\x00" + bytes(range(40)))
            print(json.dumps({"stage": "braille-ready", "cells": 40}), flush=True)
            deadline = time.monotonic() + 45
            data = bytearray()
            while len(data) < 12 and time.monotonic() < deadline:
                try:
                    chunk = peer.recv(12 - len(data))
                except TimeoutError:
                    continue
                if not chunk:
                    raise RuntimeError("Native bridge disconnected")
                data.extend(chunk)
            expected = b"K\x05\x07\x00K\x01\x00\x00K\x02\x00\x00"
            if data != expected:
                raise RuntimeError("Missing or incorrect live route/pan actions")
            print(
                json.dumps(
                    {
                        "test": "live-mstsc-nvda-braille",
                        "input": ["route7", "pan_left", "pan_right"],
                    }
                )
            )
    finally:
        engine.close()


if __name__ == "__main__":
    main()
