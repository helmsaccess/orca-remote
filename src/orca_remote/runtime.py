"""Private, expiring session health for the Orca controller extension."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
from pathlib import Path
from typing import Literal


def display_name(value: str) -> str:
    match = re.fullmatch(r":(\d{1,5})(?:\.(\d{1,2}))?", value)
    if match is None:
        raise ValueError("A local X11 display is required")
    return ":" + match[1] + "." + (match[2] or "0")


class RuntimeStatus:
    """No text or credentials. Fail closed on stale, foreign, or unsafe files."""

    def __init__(
        self,
        directory: Path | None = None,
        display: str | None = None,
        component: Literal["speech", "braille"] = "speech",
    ) -> None:
        self.display = display_name(
            display if display is not None else os.environ.get("DISPLAY", "")
        )
        directory = directory or Path(os.environ.get("XDG_RUNTIME_DIR", "/nonexistent"))
        info = directory.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Private owned runtime directory required")
        self.directory = directory / "orca-remote"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        info = self.directory.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Unsafe status directory")
        key = hashlib.sha256(self.display.encode()).hexdigest()[:16]
        self.path = self.directory / (
            key + (".braille.json" if component == "braille" else ".json")
        )

    def publish(self, ready: bool) -> None:
        payload = json.dumps(
            {
                "version": 1,
                "uid": os.getuid(),
                "pid": os.getpid(),
                "display": self.display,
                "updated": time.monotonic(),
                "ready": ready,
            }
        )
        temporary: str | None = None
        try:
            fd, temporary = tempfile.mkstemp(prefix="state-", dir=self.directory)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
            os.replace(temporary, self.path)
        except OSError:
            pass  # Reader expires the previous state; never block speech on diagnostics.
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def ready(self, now: float | None = None) -> bool:
        fd: int | None = None
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_size > 2048
            ):
                return False
            value = json.loads(os.read(fd, 2049).decode("utf-8"))
            if not isinstance(value, dict) or set(value) != {
                "version",
                "uid",
                "pid",
                "display",
                "updated",
                "ready",
            }:
                return False
            updated = value["updated"]
            pid = value["pid"]
            if (
                type(value["version"]) is not int
                or value["version"] != 1
                or type(value["uid"]) is not int
                or value["uid"] != os.getuid()
                or value["display"] != self.display
                or value["ready"] is not True
                or type(pid) is not int
                or pid <= 0
                or type(updated) not in (int, float)
                or not math.isfinite(updated)
            ):
                return False
            age = (time.monotonic() if now is None else now) - updated
            if not 0 <= age <= 3.5:
                return False
            os.kill(pid, 0)
            return True
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            return False
        finally:
            if fd is not None:
                os.close(fd)
