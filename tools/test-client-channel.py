#!/usr/bin/env python3
"""Real channel path of the client role inside one disposable container.

Run as root in a throwaway container that has xrdp, Xvnc, xfreerdp, Xvfb,
Speech Dispatcher with espeak-ng, and the built add-in.  Nothing here may run
on a real host: it creates two local accounts and installs the add-in under
/usr/lib64/freerdp3.

Chain:  server role (orca_remote.engine over libxrdpapi, inside an xrdp
session)  ->  xrdp chansrv  ->  RDP  ->  xfreerdp /dvc:orca-remote  ->  add-in
->  Unix socket  ->  orca_remote.client  ->  Speech Dispatcher (espeak-ng,
ALSA null device).  The server must see BEGIN, a text mark and END, which
only real Speech Dispatcher callbacks of the client side can produce.

The generated password exists only in this container and is passed to
xfreerdp on stdin.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

SERVER_USER = "rdpserver"
CLIENT_USER = "rdpclient"

SERVER_PROBE = r"""
import json, sys, threading, time
sys.path.insert(0, sys.argv[1])
from orca_remote.engine import Engine
from orca_remote.host_speech import request
from orca_remote.runtime import GlobalValues
from orca_remote.transport import XrdpChannel
from orca_remote.utterance import parse
events = []
done = threading.Event()
def event(text):
    events.append(text)
    if text.endswith(("702 END", "703 STOP")):
        done.set()
engine = Engine(lambda: XrdpChannel("NVDA-SPEECH"), event, connect_timeout=5)
engine.start()
result = {"ready": engine.ready.wait(60)}
if result["ready"]:
    for attempt in range(2):
        events.clear(); done.clear()
        started = time.monotonic()
        text = "<speak>Hallo <mark name='m1'/>aus dem Orca Remote Server</speak>"
        result[f"accepted{attempt}"] = engine.speak(
            request("SPEAK", parse(text), {"language": "de"}, engine.output, GlobalValues())
        ) is not None
        result[f"finished{attempt}"] = done.wait(20)
        result[f"seconds{attempt}"] = round(time.monotonic() - started, 3)
        result[f"events{attempt}"] = list(events)
        time.sleep(0.5)
engine.close()
open(sys.argv[2], "w").write(json.dumps(result))
"""


def run(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=True, text=True, **kwargs)  # type: ignore[call-overload,no-any-return]


def wait_for(path: Path, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.1)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="orca-remote src directory")
    parser.add_argument("--addin", type=Path, required=True, help="built liborca-remote-client.so")
    parser.add_argument("--work", type=Path, default=Path("/var/tmp/client-channel"))
    parser.add_argument(
        "--no-client", action="store_true", help="negative control: no client process"
    )
    args = parser.parse_args()
    if os.geteuid() != 0 or not Path("/run/.containerenv").exists():
        raise SystemExit("run as root inside a disposable container only")

    addin_dir = Path("/usr/lib64/freerdp3")
    addin_dir.mkdir(exist_ok=True)
    shutil.copy2(args.addin, addin_dir / "liborca-remote-client.so")
    password = secrets.token_urlsafe(18)
    for user in (SERVER_USER, CLIENT_USER):
        run("useradd", "-m", user)
    run("chpasswd", input=f"{SERVER_USER}:{password}\n")
    args.work.mkdir(parents=True, exist_ok=True)
    args.work.chmod(0o777)
    result_file = args.work / "server-result.json"
    server_home = Path(f"/home/{SERVER_USER}")
    (server_home / "probe.py").write_text(SERVER_PROBE)
    (server_home / "startwm.sh").write_text(
        "#!/bin/sh\n"
        f"python3 -I ~/probe.py {args.source} {result_file} > ~/probe.log 2>&1\n"
        "exec sleep 600\n"
    )
    (server_home / "startwm.sh").chmod(0o755)

    procs: list[subprocess.Popen[bytes]] = []

    def start(
        cmd: list[str],
        user: str | None = None,
        env: dict[str, str] | None = None,
        stdin: int | None = subprocess.DEVNULL,
        log: str = "",
    ) -> subprocess.Popen[bytes]:
        if user:
            cmd = [
                "runuser",
                "-u",
                user,
                "--",
                "env",
                *(f"{k}={v}" for k, v in (env or {}).items()),
                *cmd,
            ]
        # The child keeps its own descriptor of the log file.
        with open(args.work / (log or Path(cmd[-1]).name + ".log"), "wb") as out:
            proc = subprocess.Popen(cmd, stdin=stdin, stdout=out, stderr=subprocess.STDOUT)
        procs.append(proc)
        return proc

    try:
        Path("/var/run/xrdp").mkdir(exist_ok=True)
        start(["/usr/sbin/xrdp-sesman", "--nodaemon"], log="sesman.log")
        start(["/usr/sbin/xrdp", "--nodaemon"], log="xrdp.log")
        time.sleep(2)

        uid = int(run("id", "-u", CLIENT_USER, capture_output=True).stdout)
        runtime = Path(f"/run/user/{uid}")
        runtime.mkdir(parents=True, exist_ok=True)
        os.chown(runtime, uid, uid)
        runtime.chmod(0o700)
        env = {
            "HOME": f"/home/{CLIENT_USER}",
            "XDG_RUNTIME_DIR": str(runtime),
            "DISPLAY": ":5",
            "PYTHONPATH": str(args.source),
            "SPEECHD_ADDRESS": f"unix_socket:{runtime}/ssip",
        }
        start(["Xvfb", ":5", "-screen", "0", "1024x768x24", "-nolisten", "tcp"], log="xvfb.log")
        spd = Path(f"/home/{CLIENT_USER}/spd")
        spd.mkdir()
        (spd / "speechd.conf").write_text(
            'LogLevel 3\nAddModule "espeak-ng" "sd_espeak-ng" "espeak-ng.conf"\n'
            'DefaultModule "espeak-ng"\nAudioOutputMethod "alsa"\nAudioALSADevice "null"\n'
        )
        shutil.chown(spd, CLIENT_USER, CLIENT_USER)
        start(
            [
                "speech-dispatcher",
                "--run-single",
                "--config-dir",
                str(spd),
                "--socket-path",
                f"{runtime}/ssip",
                "--pid-file",
                f"{runtime}/spd.pid",
                "--log-dir",
                str(spd),
                "--timeout",
                "0",
            ],
            CLIENT_USER,
            env,
            log="speechd.log",
        )
        if not wait_for(runtime / "ssip", 10):
            raise RuntimeError("client Speech Dispatcher did not start")
        if not args.no_client:
            start(
                ["python3", "-m", "orca_remote.client", "--no-braille", "--language", "de"],
                CLIENT_USER,
                env,
                log="client.log",
            )
            if not wait_for(runtime / "orca-remote" / "client-speech.sock", 10):
                raise RuntimeError("client role did not start")
        rdp = start(
            [
                "xfreerdp",
                "/v:127.0.0.1",
                f"/u:{SERVER_USER}",
                "/d:",
                "/from-stdin",
                "/cert:ignore",
                "/dvc:orca-remote",
                "/log-level:INFO",
                "/log-filters:com.freerdp.channels.orca-remote.client:DEBUG",
            ],
            CLIENT_USER,
            env,
            stdin=subprocess.PIPE,
            log="xfreerdp.log",
        )
        assert rdp.stdin is not None
        rdp.stdin.write(password.encode() + b"\n")
        rdp.stdin.close()
        finished = wait_for(result_file, 90)
        result = json.loads(result_file.read_text()) if finished else {"finished": False}
        print(json.dumps(result, indent=1))
        if args.no_client:
            return 0 if not result.get("ready") else 1
        ok = (
            all(
                result.get(f"finished{i}")
                and result[f"events{i}"][-1] == "702 END"
                and "700-m1\n700 INDEX MARK" in result[f"events{i}"]
                for i in range(2)
            )
            if result.get("ready")
            else False
        )
        return 0 if ok else 1
    finally:
        for proc in reversed(procs):
            proc.terminate()
        for proc in procs:
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    sys.exit(main())
