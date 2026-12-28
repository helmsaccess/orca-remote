#!/usr/bin/env python3
"""Synthetic live RDP acceptance: local NVDA completion, rate, cancel and bursts.

Run only in the isolated Linux RDP test account with its default speech daemon
and Orca stopped. Contains no credential acquisition or arbitrary user text.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from orca_remote.engine import Engine
from orca_remote.host_speech import request
from orca_remote.runtime import GlobalValues
from orca_remote.transport import XrdpChannel
from orca_remote.utterance import Part


class Recorder:
    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.events: list[tuple[str, float]] = []

    def event(self, value: str) -> None:
        with self.condition:
            self.events.append((value, time.monotonic()))
            self.condition.notify_all()

    def cursor(self) -> int:
        with self.condition:
            return len(self.events)

    def wait(self, kind: str, start: int, timeout: float = 15) -> float:
        deadline = time.monotonic() + timeout
        with self.condition:
            while True:
                for event, stamp in self.events[start:]:
                    if event == kind:
                        return stamp
                    if event == "703 STOP" and kind == "702 END":
                        raise RuntimeError("unexpected remote cancellation")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("missing real remote event " + kind)
                self.condition.wait(remaining)


def main() -> None:
    record = Recorder()
    engine = Engine(XrdpChannel, record.event)
    engine.start()
    try:
        if not engine.ready.wait(20):
            raise RuntimeError("patched RDAccess/NVDA not ready in this RDP session")

        def speak(text: str, rate: str = "0") -> bool:
            output = engine.output
            if output is None:
                return False
            settings = {"rate": rate, "language": "de"}
            wanted = request("SPEAK", [Part(text=text)], settings, output, GlobalValues())
            return engine.speak(wanted) is not None

        def say(text: str, rate: str = "0") -> float:
            cursor = record.cursor()
            if not speak(text, rate):
                raise RuntimeError("idle speech request refused")
            begin = record.wait("701 BEGIN", cursor)
            end = record.wait("702 END", cursor)
            return round(end - begin, 3)

        phrase = (
            "Dies ist ein kurzer Test der lokalen NVDA-Stimme über den RDP-Kanal. Eins, zwei, drei."
        )
        normal = say(phrase)
        fast = say(phrase, "60")
        if engine.output and "rate" in engine.output.features and not fast < normal * 0.9:
            raise RuntimeError("supported rate change did not speed up the utterance")
        cursor = record.cursor()
        if not speak("Eine lange unterbrechbare Testansage. " * 60):
            raise RuntimeError("long speech refused")
        record.wait("701 BEGIN", cursor)
        engine.stop()
        short = say("Abbruch erfolgreich. Die neue Ansage wird vollständig gesprochen.")
        accepted = 0
        for number in range(30):
            engine.stop()
            accepted += int(speak("Navigationseintrag " + str(number + 1)))
        engine.stop()
        final = say("Letzter Navigationseintrag. Der schnelle Wechsel ist abgeschlossen.")
        if accepted != 30:
            raise RuntimeError("burst requests were lost before transport")
        # Longer than the liveness deadline: only real heartbeat replies keep it ready.
        engine.stopping.wait(6)
        if not engine.ready.is_set():
            raise RuntimeError("healthy idle peer lost readiness")
        print(
            json.dumps(
                {
                    "test": "live-mstsc-nvda-rdaccess",
                    "normal_seconds": normal,
                    "fast_seconds": fast,
                    "after_cancel_seconds": short,
                    "burst_accepted": accepted,
                    "burst_final_seconds": final,
                    "heartbeat": "alive",
                }
            )
        )
    finally:
        engine.close()


if __name__ == "__main__":
    main()
