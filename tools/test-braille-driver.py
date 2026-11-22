#!/usr/bin/env python3
"""Functional BRLTTY/BrlAPI test against a synthetic private bridge (no RDP).

Run as an unprivileged test user with the native module already built. No global
BRLTTY service, physical device, or configuration is changed.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import brlapi


def main() -> None:
    if os.geteuid() == 0:
        raise SystemExit("Use the isolated unprivileged test account")
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="orca-remote-brlapi-") as directory:
        work = Path(directory)
        key = work / "auth.key"
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(secrets.token_bytes(32))
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(work / "driver"))
        server.listen(1)
        server.settimeout(5)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        if port <= 4101:
            raise RuntimeError("Unexpected ephemeral port")
        host = "127.0.0.1:" + str(port - 4101)
        process: subprocess.Popen[bytes] | None = None
        connection: socket.socket | None = None
        client = None
        finished = threading.Event()
        pattern = bytes(range(1, 41))
        observed = threading.Event()
        peer_errors: list[str] = []
        try:
            with (work / "server.log").open("wb") as log:
                process = subprocess.Popen(
                    [
                        "brltty",
                        "-n",
                        "-q",
                        "-e",
                        "-f",
                        "/dev/null",
                        "-b",
                        "nr",
                        "-x",
                        "no",
                        "-s",
                        "no",
                        "-D",
                        str(root / "dist/native"),
                        "-d",
                        str(work / "driver"),
                        "-A",
                        "host=" + host + ",auth=keyfile:" + str(key),
                        "-W",
                        str(work),
                        "-U",
                        str(work),
                        "-P",
                        str(work / "pid"),
                        "-F",
                        str(work / "preferences"),
                        "-M",
                        "1",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                )
                connection, _ = server.accept()
                connection.sendall(b"ORB1" + struct.pack("<HH", 40, 1))

                def read_exact(size: int) -> bytes:
                    assert connection is not None
                    result = bytearray()
                    while len(result) < size and not finished.is_set():
                        try:
                            chunk = connection.recv(size - len(result))
                        except TimeoutError:
                            continue
                        if not chunk:
                            raise EOFError
                        result.extend(chunk)
                    if len(result) != size:
                        raise EOFError
                    return bytes(result)

                def peer() -> None:
                    assert connection is not None
                    connection.settimeout(0.1)
                    try:
                        while not finished.is_set():
                            header = read_exact(3)
                            size = int.from_bytes(header[1:], "little")
                            if header[0] != ord("D") or size != 40:
                                raise RuntimeError("Unexpected cell frame")
                            if read_exact(size) == pattern:
                                observed.set()
                    except (OSError, EOFError, RuntimeError) as error:
                        if not finished.is_set():
                            peer_errors.append(type(error).__name__)

                thread = threading.Thread(target=peer, daemon=True)
                thread.start()
                deadline = time.monotonic() + 5
                while client is None:
                    try:
                        client = brlapi.Connection(host=host.encode("ascii"), auth=os.fsencode(key))
                    except brlapi.ConnectionError:
                        if process.poll() is not None or time.monotonic() > deadline:
                            raise RuntimeError("Private BRLTTY server startup failed") from None
                        time.sleep(0.05)
                if tuple(client.displaySize) != (40, 1):
                    raise RuntimeError("Native display dimensions mismatch")
                client.enterTtyModeWithPath([])
                client.acceptAllKeys()
                client.writeDots(pattern)
                if not observed.wait(3):
                    raise RuntimeError("Native dot output mismatch: " + repr(peer_errors))
                for opcode, argument, command in (
                    (5, 7, brlapi.KEY_CMD_ROUTE),
                    (1, 0, brlapi.KEY_CMD_FWINLT),
                    (2, 0, brlapi.KEY_CMD_FWINRT),
                ):
                    connection.sendall(b"K" + struct.pack("<BH", opcode, argument))
                    code = client.readKeyWithTimeout(1500)
                    event = brlapi.expandKeyCode(code)
                    if event["command"] != command or event["argument"] != argument:
                        raise RuntimeError("Native input command mismatch")
                print(
                    json.dumps(
                        {
                            "test": "native-brltty-driver-real-brlapi",
                            "cells": 40,
                            "output": "exact",
                            "input": ["route", "pan_left", "pan_right"],
                        }
                    )
                )
        finally:
            finished.set()
            if client is not None:
                client.closeConnection()
            if connection is not None:
                connection.close()
            server.close()
            if process is not None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)


if __name__ == "__main__":
    main()
