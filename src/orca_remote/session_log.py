"""A short log of how the remote sessions of this user went, for finding faults later.

The session host writes it: start, the software of the remote side, notices,
the reason of the end and every step of the teardown with its result.  It holds
no name of a connection, no address, no account and no password; every value
comes from a fixed set of words, a number or the remote software's own name.

The file is ``sessions.log`` in the state directory.  When it has reached its
size, it becomes ``sessions.log.1`` and replaces the one before, so both
together stay small.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from pathlib import Path

LOG_NAME = "sessions.log"
MAX_BYTES = 64 * 1024
VALUE_LIMIT = 80
_UNSAFE = re.compile(r"[^\w.,:+\-/()]", re.ASCII)


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "orca-remote"


def value_text(value: object) -> str:
    """One value as a word: yes or no, a number, or text without spaces and signs."""
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return _UNSAFE.sub("_", str(value))[:VALUE_LIMIT] or "none"


def line(stamp: str, pid: int, name: str, values: dict[str, object]) -> str:
    fields = "".join(f" {key}={value_text(value)}" for key, value in values.items())
    return f"{stamp} [{pid}] {name}{fields}\n"


class SessionLog:
    """Appends events of one session host; a log that cannot be written is left out."""

    def __init__(
        self,
        path: Path | None = None,
        pid: int | None = None,
        clock: Callable[[], float] = time.time,
        max_bytes: int = MAX_BYTES,
    ) -> None:
        self.path = path if path is not None else state_dir() / LOG_NAME
        self._pid = pid if pid is not None else os.getpid()
        self._clock = clock
        self._max_bytes = max_bytes

    def event(self, name: str, /, **values: object) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(self._clock()))
        text = line(stamp, self._pid, name, values)
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                if self.path.stat().st_size + len(text) > self._max_bytes:
                    os.replace(self.path, self.path.with_name(self.path.name + ".1"))
            except FileNotFoundError:
                pass
            fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            # The session does not depend on its log.
            pass
