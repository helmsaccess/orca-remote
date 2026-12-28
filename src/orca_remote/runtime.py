"""Private files between Speech Dispatcher's module and the Orca controller extension."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal


def display_name(value: str) -> str:
    match = re.fullmatch(r":(\d{1,5})(?:\.(\d{1,2}))?", value)
    if match is None:
        raise ValueError("A local X11 display is required")
    return ":" + match[1] + "." + (match[2] or "0")


def _private(path: Path) -> bool:
    info = path.stat(follow_symlinks=False)
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


class _DisplayFile:
    """A file of this user for one display.  No text or credentials."""

    def __init__(self, directory: Path | None, display: str | None, suffix: str) -> None:
        self.display = display_name(
            display if display is not None else os.environ.get("DISPLAY", "")
        )
        directory = directory or Path(os.environ.get("XDG_RUNTIME_DIR", "/nonexistent"))
        if not _private(directory):
            raise PermissionError("Private owned runtime directory required")
        self.directory = directory / "orca-remote"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        if not _private(self.directory):
            raise PermissionError("Unsafe status directory")
        key = hashlib.sha256(self.display.encode()).hexdigest()[:16]
        self.path = self.directory / (key + suffix)

    def _replace(self, fields: dict[str, object]) -> None:
        """Raises OSError; the reader never sees half a file."""
        value = {"uid": os.getuid(), "pid": os.getpid(), "display": self.display, **fields}
        fd, temporary = tempfile.mkstemp(prefix="state-", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream)
            os.replace(temporary, self.path)
        except OSError:
            Path(temporary).unlink(missing_ok=True)
            raise

    def _read(self, names: set[str]) -> dict[str, object] | None:
        """The fields if the file is this user's, for this display, of a living process."""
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
                return None
            value = json.loads(os.read(fd, 2049).decode("utf-8"))
            if not isinstance(value, dict) or set(value) != {"uid", "pid", "display", *names}:
                return None
            pid = value["pid"]
            if (
                type(value["uid"]) is not int
                or value["uid"] != os.getuid()
                or value["display"] != self.display
                or type(pid) is not int
                or pid <= 0
            ):
                return None
            os.kill(pid, 0)
            return value
        except (OSError, ValueError, OverflowError, RecursionError):
            return None
        finally:
            if fd is not None:
                os.close(fd)


class RuntimeStatus(_DisplayFile):
    """Expiring session health.  Fail closed on stale, foreign, or unsafe files."""

    def __init__(
        self,
        directory: Path | None = None,
        display: str | None = None,
        component: Literal["speech", "braille"] = "speech",
    ) -> None:
        super().__init__(
            directory, display, ".braille.json" if component == "braille" else ".json"
        )

    def publish(self, ready: bool, output: int = 0) -> None:
        """``output`` is another number after each change of the voices the client offers."""
        try:
            self._replace({"updated": time.monotonic(), "ready": ready, "output": output})
        except OSError:
            pass  # Reader expires the previous state; never block speech on diagnostics.

    def output(self, now: float | None = None) -> int | None:
        """The number given to ``publish``; None while the session is not ready."""
        value = self._read({"updated", "ready", "output"})
        if value is None:
            return None
        updated, output = value["updated"], value["output"]
        if (
            value["ready"] is not True
            or not isinstance(updated, (int, float))
            or not math.isfinite(updated)
            or type(output) is not int
        ):
            return None
        age = (time.monotonic() if now is None else now) - updated
        return output if 0 <= age <= 3.5 else None

    def ready(self, now: float | None = None) -> bool:
        return self.output(now) is not None


@dataclass(frozen=True)
class GlobalValues:
    """The values saved in Orca's global voice set, in Speech Dispatcher's scale."""

    rate: int = 0
    pitch: int = 0
    range: int = 0
    volume: int = 100


class GlobalVoiceFile(_DisplayFile):
    """Tells the module what the values it gets are measured against."""

    def __init__(self, directory: Path | None = None, display: str | None = None) -> None:
        super().__init__(directory, display, ".voice.json")

    def publish(self, values: GlobalValues) -> None:
        """Raises OSError."""
        self._replace(asdict(values))

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)

    def read(self) -> GlobalValues | None:
        """There is no age limit: the values hold as long as Orca runs."""
        names = ("rate", "pitch", "range", "volume")
        value = self._read(set(names))
        if value is None:
            return None
        numbers: list[int] = []
        for name in names:
            number = value[name]
            if type(number) is not int or not -100 <= number <= 100:
                return None
            numbers.append(number)
        return GlobalValues(*numbers)
