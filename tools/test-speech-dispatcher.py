#!/usr/bin/env python3
"""Exercise the real daemon against an explicitly synthetic NVDA protocol peer."""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import speechd


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--pause-contract", action="store_true")
    modes.add_argument("--pending-contract", action="store_true")
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise SystemExit("Run as the isolated test user")
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="orca-remote-ssip-") as name:
        work = Path(name)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(work / "peer"))
        server.listen(1)
        finished = threading.Event()
        records: list[str] = []
        utterances: list[int | None] = []
        texts: list[str] = []
        pending_received = [threading.Event(), threading.Event()]
        cancel_received = threading.Event()
        cancelled_utterances: list[int | None] = []

        def peer() -> None:
            conn, _ = server.accept()
            conn.sendall(
                b"\x11"
                + b'{"type":"protocol_version","version":2}\n'
                + b'{"type":"attribute_value","attribute":"speechUtteranceIds","value":true}\n'
                + b'{"type":"attribute_value","attribute":"supportedCommands","value":[]}\n'
                + b'{"type":"attribute_value","attribute":"speechSessionReady","value":true}\n'
            )
            data = bytearray()
            try:
                while not finished.is_set():
                    conn.settimeout(0.2)
                    try:
                        chunk = conn.recv(65536)
                    except TimeoutError:
                        continue
                    if not chunk:
                        return
                    data.extend(chunk)
                    while b"\n" in data:
                        line, _, rest = data.partition(b"\n")
                        data[:] = rest
                        msg = json.loads(line)
                        records.append(msg["type"])
                        if msg["type"] == "cancel":
                            cancelled_utterances.append(msg.get("utterance"))
                            cancel_received.set()
                        if msg["type"] == "speak":
                            utterances.append(msg.get("utterance"))
                            texts.append("".join(x for x in msg["sequence"] if isinstance(x, str)))
                            indexes = [
                                item[1]["index"]
                                for item in msg["sequence"]
                                if isinstance(item, list) and item[0] == "IndexCommand"
                            ]
                            if args.pending_contract and len(utterances) <= 2:
                                # Model a second RDP session waiting behind another owner:
                                # its first playback index has not been reached yet.
                                indexes = []
                                pending_received[len(utterances) - 1].set()
                            elif args.pause_contract and len(utterances) == 1:
                                # BEGIN and the dispatcher's first resume mark only.
                                # Keep this synthetic utterance active until real SSIP PAUSE.
                                indexes = indexes[:2]
                            elif args.pause_contract and len(utterances) == 2:
                                # A delayed completion of the abandoned request must not
                                # complete the newly submitted resume request.
                                conn.sendall(json.dumps({
                                    "type": "index", "index": 0,
                                    "utterance": utterances[0],
                                }).encode() + b"\n")
                            for index in indexes:
                                # Real SSIP callback registration has a small race; model real audio delay.
                                time.sleep(0.05)
                                conn.sendall(
                                    json.dumps(
                                        {
                                            "type": "index",
                                            "index": index,
                                            "utterance": msg.get("utterance"),
                                        }
                                    ).encode()
                                    + b"\n"
                                )
            finally:
                conn.close()

        thread = threading.Thread(target=peer, daemon=True)
        thread.start()
        launcher = work / "module"
        # Paths are internally generated; use shell quoting for the executable wrapper only.
        import shlex

        launcher.write_text(
            "#!/bin/sh\nexec "
            + shlex.quote(str(root / "tools/spd-orca-remote"))
            + " --test-socket "
            + shlex.quote(str(work / "peer"))
            + "\n"
        )
        launcher.chmod(0o700)
        (work / "speechd.conf").write_text(
            'LogLevel 1\nAddModule "orca-remote" "' + str(launcher) + '"\n'
            'DefaultModule "orca-remote"\nAudioOutputMethod "pipewire"\n'
        )
        process = subprocess.Popen(
            [
                "speech-dispatcher",
                "--run-single",
                "--config-dir",
                str(work),
                "--socket-path",
                str(work / "ssip"),
                "--pid-file",
                str(work / "pid"),
                "--log-dir",
                str(work),
                "--timeout",
                "0",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 5
            while not (work / "ssip").exists():
                if process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("isolated Speech Dispatcher startup failed")
                time.sleep(0.02)
            time.sleep(0.2)
            client = speechd.SSIPClient("orca-remote-integration", socket_path=str(work / "ssip"))
            client.set_output_module("orca-remote")
            events: list[str] = []
            marks: list[str] = []
            done = threading.Event()
            begun = threading.Event()
            paused = threading.Event()

            def callback(kind: str, **kwargs: object) -> None:
                events.append(kind)
                if kind == "begin":
                    begun.set()
                if kind == "pause":
                    paused.set()
                if kind == "index_marks":
                    marks.append(str(kwargs.get("index_mark")))
                if kind in ("end", "cancel"):
                    done.set()

            client.set_data_mode(speechd.DataMode.SSML)
            client.set_pause_context(0)
            client.speak(
                '<speak>Orca Remote. <mark name="12:24"/>Isolierter vollständiger Test.</speak>',
                callback=callback,
            )
            if args.pending_contract:
                try:
                    if not pending_received[0].wait(5) or events:
                        raise RuntimeError("pending request must not report playback")
                    client.pause()
                    if not paused.wait(5) or not cancel_received.wait(5):
                        raise RuntimeError("pending pause did not cancel its remote request")
                    # Speech Dispatcher sets paused_while_speaking before sending
                    # PAUSE. Its translator therefore exposes a deferred module
                    # BEGIN as SSIP RESUME here, even before any audio was played.
                    if cancelled_utterances != [utterances[0]]:
                        raise RuntimeError("pause cancelled the wrong remote request")
                    if events != ["resume", "pause"]:
                        raise RuntimeError("pending PAUSE translation mismatch: " + repr(events))
                    cancel_received.clear()
                    client.resume()
                    if not pending_received[1].wait(5):
                        raise RuntimeError("resume did not submit another remote request")
                    client.cancel()
                    if not done.wait(5) or not cancel_received.wait(5):
                        raise RuntimeError("resumed pending request was not cancelled")
                    if cancelled_utterances != utterances:
                        raise RuntimeError("cancel did not target the resumed remote request")
                    if events != ["resume", "pause", "begin", "cancel"] or marks:
                        raise RuntimeError("pending lifecycle mismatch: " + repr(events))
                    cancelled_events = list(events)
                    events.clear()
                    done.clear()
                    client.speak(
                        '<speak><mark name="followup"/>Die Folgeansage ist vollständig.</speak>',
                        callback=callback,
                    )
                    if not done.wait(5) or events != ["begin", "index_marks", "end"]:
                        raise RuntimeError("followup lifecycle mismatch: " + repr(events))
                    if marks != ["followup"] or len(set(utterances)) != 3:
                        raise RuntimeError("followup marks or correlation reused")
                    print(json.dumps({
                        "test": "real-dispatcher-pending-pause-resume-cancel",
                        "pending_events": cancelled_events,
                        "followup_events": events,
                        "marks": marks,
                        "distinct_utterances": len(set(utterances)),
                    }))
                    return
                finally:
                    client.close()
            if args.pause_contract:
                if not begun.wait(5):
                    raise RuntimeError("no initial SSIP BEGIN")
                time.sleep(0.15)
                client.pause()
                if not paused.wait(5):
                    raise RuntimeError("no SSIP PAUSE")
                snapshot = list(events)
                time.sleep(0.2)
                if events != snapshot:
                    raise RuntimeError("progress while paused")
                client.resume()
            if not done.wait(5):
                raise RuntimeError("no real SSIP terminal event")
            if "begin" not in events or events[-1] != "end":
                raise RuntimeError("SSIP lifecycle mismatch: " + repr(events))
            if marks != ["12:24"]:
                raise RuntimeError("SSIP progress mark mismatch: " + repr(marks))
            if args.pause_contract:
                if events != ["begin", "pause", "resume", "index_marks", "end"]:
                    raise RuntimeError("pause/resume lifecycle mismatch: " + repr(events))
                if len(utterances) != 2 or utterances[0] == utterances[1]:
                    raise RuntimeError("resume must be a new correlated utterance")
                if texts != [
                    "Orca Remote. Isolierter vollständiger Test.",
                    " Isolierter vollständiger Test.",
                ]:
                    raise RuntimeError("resume did not use the reported sentence boundary")
                if "cancel" not in records:
                    raise RuntimeError("paused utterance was not cancelled")
            client.close()
            print(
                json.dumps(
                    {
                        "test": "real-speech-dispatcher-synthetic-nvda",
                        "ssip_events": events,
                        "index_marks": marks,
                        "wire_speak_count": records.count("speak"),
                        "pause_contract": args.pause_contract,
                        "new_utterance_on_resume": len(utterances) == 2 and utterances[0] != utterances[1],
                    }
                )
            )
        finally:
            finished.set()
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            server.close()
            thread.join(timeout=1)


if __name__ == "__main__":
    main()
