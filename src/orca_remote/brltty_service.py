"""Own only the user's private BRLTTY child, never the system service/devices."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .braille_engine import Geometry
from .braille_runtime import BrailleStatus, EndpointInfo


class BrlttyService:
    def __init__(
        self,
        status: BrailleStatus,
        device: Path,
        driver_directory: Path,
        screen_driver: Path = Path("/usr/lib64/brltty/libbrlttyxa2.so"),
    ) -> None:
        if os.geteuid() == 0:
            raise PermissionError("User-session BRLTTY service required")
        self.status = status
        self.device = device
        self.driver_directory = driver_directory
        self.screen_driver = screen_driver
        self.process: subprocess.Popen[bytes] | None = None
        self.probe: subprocess.Popen[bytes] | None = None
        self.geometry: Geometry | None = None
        self.port = 0
        self.ready = False
        self.stop_deadline: float | None = None
        self.probe_deadline = 0.0
        self.next_probe = 0.0
        self.retry_at = 0.0
        self.startup_deadline = 0.0
        self.last_error = ""
        self._prepare_directory()

    def _prepare_directory(self) -> None:
        self.status.work.mkdir(mode=0o700, exist_ok=True)
        info = self.status.work.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Unsafe private BRLTTY directory")
        drivers = self.status.work / "drivers"
        drivers.mkdir(mode=0o700, exist_ok=True)
        info = drivers.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Unsafe private driver directory")
        module = self.driver_directory / "libbrlttybnr.so"
        metadata_file = self.driver_directory / "build.json"
        if metadata_file.stat().st_size > 2048 or module.stat().st_size > 1048576:
            raise ValueError("Native driver metadata or module too large")
        metadata = json.loads(metadata_file.read_text())
        if (
            not isinstance(metadata, dict)
            or metadata.get("brltty") != "6.9.1"
            or metadata.get("artifact") != module.name
            or metadata.get("sha256") != hashlib.sha256(module.read_bytes()).hexdigest()
        ):
            raise ValueError("Native BRLTTY build binding mismatch")
        screen = self.screen_driver
        if not screen.is_file():
            raise FileNotFoundError("Official BRLTTY AT-SPI2 driver is required")
        for source in (module, screen):
            target = drivers / source.name
            if target.is_symlink():
                if target.lstat().st_uid != os.getuid():
                    raise PermissionError("Foreign private driver entry")
                if target.resolve() == source.resolve():
                    continue
                # The per-display instance lock excludes another live bridge.
                # Upgrade only our private link; never touch its old referent.
                target.unlink()
            if target.exists():
                raise PermissionError("Unexpected private driver entry")
            target.symlink_to(source.resolve())

    def _spawn(self, geometry: Geometry) -> None:
        temporary: str | None = None
        try:
            fd, temporary = tempfile.mkstemp(prefix="key-", dir=self.status.work)
            with os.fdopen(fd, "wb") as stream:
                stream.write(secrets.token_bytes(32))
            os.replace(temporary, self.status.auth)
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            self.port = reservation.getsockname()[1]
        if self.port <= 4101:
            raise RuntimeError("Unexpected private BrlAPI port")
        host = "127.0.0.1:" + str(self.port - 4101)
        work = self.status.work
        command = [
            "brltty",
            "-n",
            "-q",
            "-e",
            "-f",
            "/dev/null",
            "-b",
            "nr",
            "-x",
            "a2",
            "-s",
            "no",
            "-D",
            str(work / "drivers"),
            "-d",
            str(self.device),
            "-A",
            "host=" + host + ",auth=keyfile:" + str(self.status.auth),
            "-W",
            str(work),
            "-U",
            str(work),
            "-P",
            str(work / "pid"),
            "-F",
            str(work / "preferences"),
            "-t",
            "de",
            "-M",
            "1",
        ]
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.geometry = geometry
        self.ready = False
        self.next_probe = 0.0
        self.startup_deadline = time.monotonic() + 8
        self.last_error = ""

    def _stop_probe(self) -> None:
        if self.probe is not None:
            if self.probe.poll() is None:
                self.probe.kill()
            self.probe.wait(timeout=1)
            if self.probe.stdout is not None:
                self.probe.stdout.close()
            self.probe = None

    def tick(self, geometry: Geometry | None, connected: bool) -> bool:
        now = time.monotonic()
        if self.process is not None and geometry is not None and geometry != self.geometry:
            # BRLTTY's regular driver restart handles resized native displays.
            # Keep its authenticated API endpoint stable for Orca's size poller.
            self.geometry = geometry
            self.ready = False
            self._stop_probe()
            self.next_probe = now
            self.startup_deadline = now + 8
        if self.process is not None and (
            geometry is None
            or self.stop_deadline is not None
            or (not self.ready and now > self.startup_deadline)
        ):
            self.ready = False
            self._stop_probe()
            if self.stop_deadline is None:
                self.process.terminate()
                self.stop_deadline = now + 1
            if self.process.poll() is None and now >= self.stop_deadline:
                self.process.kill()
        if self.process is not None and self.process.poll() is not None:
            code = self.process.returncode
            self.process = None
            self.geometry = None
            self.ready = False
            if self.stop_deadline is None:
                self.last_error = "BRLTTY exited (" + str(code) + ")"
                self.retry_at = now + 2
            self.stop_deadline = None
        if geometry is None:
            return False
        if self.process is None and now >= self.retry_at:
            self._spawn(geometry)
        if self.process is None or self.stop_deadline is not None or not connected:
            return False
        if self.probe is not None:
            if self.probe.poll() is None:
                if now > self.probe_deadline:
                    self._stop_probe()
                    if self.ready:
                        self.startup_deadline = now + 8
                    self.ready = False
                    self.next_probe = now + 1
                return self.ready
            output = self.probe.stdout.read(64) if self.probe.stdout is not None else b""
            was_ready = self.ready
            self.ready = self.probe.returncode == 0 and output.strip() == b"ready"
            if was_ready and not self.ready:
                self.startup_deadline = now + 8
            self._stop_probe()
            self.next_probe = now + (5 if self.ready else 0.5)
        if self.probe is None and now >= self.next_probe:
            self.probe = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "orca_remote.brlapi_probe",
                    "--port",
                    str(self.port),
                    "--cells",
                    str(geometry[0] * geometry[1]),
                    "--auth-file",
                    str(self.status.auth),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self.probe_deadline = now + 2
        return self.ready

    def publish(self, ready: bool) -> None:
        process = self.process
        if ready and process is not None and process.poll() is None and self.geometry is not None:
            self.status.publish(
                EndpointInfo(self.port, process.pid, *self.geometry, self.status.auth)
            )
        else:
            self.status.publish(None)

    def close(self) -> None:
        self.status.publish(None)
        self._stop_probe()
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=1)
            self.process = None
        try:
            self.status.auth.unlink()
        except FileNotFoundError:
            pass
