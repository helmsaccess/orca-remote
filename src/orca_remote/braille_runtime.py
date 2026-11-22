"""Expiring private discovery for Orca's native BrlAPI connection."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .braille_protocol import MAX_CELLS, MAX_ROWS
from .runtime import RuntimeStatus


@dataclass(frozen=True)
class EndpointInfo:
    port: int
    backend_pid: int
    columns: int
    rows: int
    auth: Path

    @property
    def host(self) -> str:
        # BrlAPI encodes TCP ports as an offset from 4101.
        return "127.0.0.1:" + str(self.port - 4101)


class BrailleStatus:
    def __init__(self, directory: Path | None = None, display: str | None = None) -> None:
        self.health = RuntimeStatus(directory, display, component="braille")
        self.path = self.health.path.with_suffix(".info.json")
        self.work = self.health.path.with_suffix(".service")
        self.auth = self.work / "auth.key"

    def publish(self, info: EndpointInfo | None) -> None:
        if info is None:
            self.health.publish(False)
            return
        value = {
            "version": 1,
            "uid": os.getuid(),
            "pid": os.getpid(),
            "display": self.health.display,
            "port": info.port,
            "backend_pid": info.backend_pid,
            "columns": info.columns,
            "rows": info.rows,
        }
        temporary: str | None = None
        try:
            fd, temporary = tempfile.mkstemp(prefix="braille-info-", dir=self.health.directory)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, allow_nan=False)
            os.replace(temporary, self.path)
            self.health.publish(True)
        except OSError:
            self.health.publish(False)
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass

    def read(self) -> EndpointInfo | None:
        if not self.health.ready():
            return None
        fd: int | None = None
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_size > 2048
            ):
                return None
            value = json.loads(os.read(fd, 2049).decode("utf-8"))
            if not isinstance(value, dict) or set(value) != {
                "version",
                "uid",
                "pid",
                "display",
                "port",
                "backend_pid",
                "columns",
                "rows",
            }:
                return None
            version, uid, pid, backend_pid, port, columns, rows = (
                value[key]
                for key in ("version", "uid", "pid", "backend_pid", "port", "columns", "rows")
            )
            if (
                any(
                    type(item) is not int
                    for item in (version, uid, pid, backend_pid, port, columns, rows)
                )
                or version != 1
                or uid != os.getuid()
                or value["display"] != self.health.display
                or pid <= 0
                or backend_pid <= 0
                or not 4101 < port <= 65535
                or columns <= 0
                or not 0 < rows <= MAX_ROWS
                or columns * rows > MAX_CELLS
            ):
                return None
            os.kill(pid, 0)
            os.kill(backend_pid, 0)
            auth_info = self.auth.stat(follow_symlinks=False)
            if (
                not stat.S_ISREG(auth_info.st_mode)
                or auth_info.st_uid != os.getuid()
                or auth_info.st_mode & 0o077
                or auth_info.st_size != 32
            ):
                return None
            return EndpointInfo(port, backend_pid, columns, rows, self.auth)
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            return None
        finally:
            if fd is not None:
                os.close(fd)
