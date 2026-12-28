"""When the session host ends a session by itself: the user must never sit in a silent one.

The local screen reader is silent while the session window has the focus, and
the remote computer speaks.  A session without remote speech leaves a blind
user without any output, so the session host ends it and the Orca extension
says why:

- the remote side speaks another protocol version: its add-on does not fit;
- the remote desktop is shown, but no screen reader there opens the speech
  channel: the logon did not finish (a logon window after a wrong password,
  another user's session) or no screen reader with the add-on runs there;
- no remote desktop appears at all.

No I/O happens here; the session host reports what it sees with the time and
asks for the decision.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

# Time for the remote desktop to appear after xfreerdp was started.
DESKTOP_SECONDS = 60.0
# Time after the remote desktop appeared until the missing speech is announced, and until
# the session is ended.  A logon and the start of the screen reader fit in between.
WARN_SECONDS = 30.0
END_SECONDS = 60.0
# The remote side asks for a refused channel again about twice a second.  A peer whose first
# bytes were cut off is refused like one of an earlier protocol and accepted on its next try.
SETTLE_SECONDS = 3.0

INCOMPATIBLE_OLDER = "incompatible_older"
INCOMPATIBLE_NEWER = "incompatible_newer"
SILENT_SESSION = "silent_session"
NO_DESKTOP = "connect_failed"
NO_SPEECH_YET = "no_remote_speech"


@dataclass(frozen=True)
class Decision:
    """``end`` is the reason to end the session with, ``notice`` a notice to announce."""

    end: str | None = None
    notice: str | None = None
    peer: str | None = None


class SpeechGuard:
    """Decides from the state of the remote speech channel whether the session goes on.

    The channel threads report refusals; the GUI thread asks for the decision.
    """

    def __init__(
        self,
        started: float,
        desktop_seconds: float = DESKTOP_SECONDS,
        warn_seconds: float = WARN_SECONDS,
        end_seconds: float = END_SECONDS,
        settle_seconds: float = SETTLE_SECONDS,
    ) -> None:
        self._lock = threading.Lock()
        self._started = started
        self._desktop_seconds = desktop_seconds
        self._warn_seconds = warn_seconds
        self._end_seconds = end_seconds
        self._settle_seconds = settle_seconds
        self._desktop_at: float | None = None
        self._refused_at: float | None = None
        self._refusal: tuple[str, str | None] | None = None
        self._warned = False

    def desktop_appeared(self, now: float) -> None:
        with self._lock:
            if self._desktop_at is None:
                self._desktop_at = now

    def refused(self, newer: bool, peer: str | None, now: float) -> None:
        """A channel refused the remote side for its protocol version.

        The first refusal starts the time to settle.  A refusal that names the
        peer replaces one that could not.
        """
        key = INCOMPATIBLE_NEWER if newer else INCOMPATIBLE_OLDER
        with self._lock:
            if self._refused_at is None:
                self._refused_at = now
            if self._refusal is None or (self._refusal[1] is None and peer is not None):
                self._refusal = (key, peer)

    def check(self, now: float, established: bool) -> Decision | None:
        """What to do now; ``established``: the remote side has completed a speech handshake."""
        with self._lock:
            if established:
                # Remote speech works, so a refusal was not about the version of the remote side.
                self._refused_at = self._refusal = None
                return None
            if self._refused_at is not None and self._refusal is not None:
                if now - self._refused_at >= self._settle_seconds:
                    return Decision(end=self._refusal[0], peer=self._refusal[1])
                return None
            if self._desktop_at is None:
                if now - self._started >= self._desktop_seconds:
                    return Decision(end=NO_DESKTOP)
                return None
            silent = now - self._desktop_at
            if silent >= self._end_seconds:
                return Decision(end=SILENT_SESSION)
            if silent >= self._warn_seconds and not self._warned:
                self._warned = True
                return Decision(notice=NO_SPEECH_YET)
            return None
