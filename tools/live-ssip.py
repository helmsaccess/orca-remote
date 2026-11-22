#!/usr/bin/env python3
"""Test real SSIP progress through an already running isolated RDP test daemon.

Uses the distribution's Python speechd binding and genuine NVDA callbacks.
Run only in the intended test user's XRDP session, with the patched client ready.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import speechd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from orca_remote.runtime import RuntimeStatus


def main() -> None:
    status = RuntimeStatus()
    deadline = time.monotonic() + 30
    while not status.ready():
        if time.monotonic() >= deadline:
            raise RuntimeError("No live, negotiated NVDA speech test session")
        time.sleep(0.1)
    client = speechd.SSIPClient("orca-remote-live-acceptance")
    client.set_output_module("orca-remote")
    client.set_language("de")
    client.set_data_mode(speechd.DataMode.SSML)
    events: list[str] = []
    marks: list[str] = []
    done = threading.Event()

    def callback(kind: str, **kwargs: object) -> None:
        events.append(kind)
        if kind == "index_marks":
            marks.append(str(kwargs.get("index_mark")))
        if kind in ("end", "cancel"):
            done.set()

    try:
        client.speak(
            '<speak><mark name="0:15"/>Erster Abschnitt. '
            '<mark name="16:34"/>Zweiter Abschnitt. '
            '<mark name="35:55"/>Letzter Abschnitt.</speak>',
            callback=callback,
        )
        if not done.wait(15) or events[-1] != "end" or marks != ["0:15", "16:34", "35:55"]:
            raise RuntimeError(
                "Real Speech Dispatcher to NVDA progress failed: " + repr((events, marks))
            )
        print(
            json.dumps(
                {"test": "live-speech-dispatcher-mstsc-nvda", "events": events, "marks": marks}
            )
        )
    finally:
        client.cancel()
        client.close()


if __name__ == "__main__":
    main()
