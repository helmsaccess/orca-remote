"""Classification of xfreerdp log lines into fixed error keys.

xfreerdp 3 names its connection and disconnect reasons in the log (``ERRCONNECT_*`` from
libfreerdp/core/errconnect.c, ``ERRINFO_*`` from libfreerdp/core/errinfo.c) and prints fixed
warnings for a changed or unknown server certificate (libfreerdp/crypto/tls.c).  The log also
contains text chosen by the remote side, so only the fixed key leaves this module; nothing of
the line itself reaches a message.
"""

from __future__ import annotations

import re
import shutil
import socket
import threading
from pathlib import Path


def N_(text: str) -> str:
    """Marks a message for translation; the Orca extension translates it when it speaks."""
    return text


MESSAGES: dict[str, str] = {
    # Connection failures
    "logon_failed": N_("The remote computer refused the logon. Check the user name and password."),
    "no_credentials": N_("The remote computer needs a user name and password for the logon."),
    "access_denied": N_("The remote computer denied access to this account. Ask its administrator."),
    "account_expired": N_("The account on the remote computer has expired. Ask its administrator."),
    "password_expired": N_(
        "The password for the remote computer has expired. Change it, then connect again."
    ),
    "account_locked": N_("The account on the remote computer is locked. Ask its administrator."),
    "account_disabled": N_("The account on the remote computer is disabled. Ask its administrator."),
    "no_privileges": N_("This account may not connect to the remote computer. Ask its administrator."),
    "host_not_found": N_("The name of the remote computer was not found. Check the computer name."),
    "unreachable": N_(
        "The remote computer cannot be reached. Check the network and that the computer is running."
    ),
    "kdc_unreachable": N_("The logon server of the remote computer's domain cannot be reached."),
    "tls_failed": N_("No secure connection to the remote computer could be established."),
    "certificate_mismatch": N_(
        "The certificate of the remote computer does not match the saved one. "
        "Check the certificate in the connection."
    ),
    "connect_failed": N_("The connection to the remote computer failed."),
    "denied_by_server": N_(
        "The remote computer refused the connection. Another user may be logged on there."
    ),
    # Ends of a session
    "connection_lost": N_("The connection to the remote computer was lost."),
    "disconnected_by_server": N_("The remote computer ended the session."),
    # xrdp reports this for a logoff and for a disconnect requested in the session.
    "logged_off": N_("The session was logged off or disconnected on the remote computer."),
    "forced_logoff": N_("An administrator logged the session off on the remote computer."),
    "other_connection": N_("Another connection took over the session on the remote computer."),
    "idle_timeout": N_("The remote computer ended the session because it was idle for too long."),
    "session_timeout": N_("The remote computer ended the session because its time limit elapsed."),
    "session_ended": N_("The remote session has ended."),
    # Problems of this computer, found before or while connecting
    "client_missing": N_("FreeRDP is not installed on this computer. Install the package freerdp."),
    "addin_missing": N_(
        "The Orca Remote add-in for FreeRDP is not installed on this computer. "
        "Install the package orca-remote-freerdp."
    ),
    "already_running": N_("A remote session is already open. End it before starting another one."),
    "start_failed": N_("The remote session could not be started."),
    # The session host ends a session without remote speech (session_guard)
    "incompatible_older": N_(
        "The remote computer has {peer}, which does not work with {own} on this computer. "
        "Install RD Access Orca Mod {addon} in NVDA there, or {own} for Orca."
    ),
    "incompatible_newer": N_(
        "The remote computer has {peer}, which is newer than {own} on this computer. "
        "Update Orca Remote on this computer."
    ),
    "silent_session": N_(
        "The remote computer sent no speech. Either the logon there did not finish, "
        "for example after a wrong password, or its screen reader is not running."
    ),
    # Notices about a running session; each is announced once
    "no_remote_speech": N_(
        "The remote computer sends no speech yet. "
        "Without speech the session ends in {seconds} seconds."
    ),
    "keys_not_kept": N_(
        "The session keys of Orca do not work in this session. To leave it, press and release "
        "the right Control key, then press Alt+Tab."
    ),
}
# Inserted into the incompatible_* messages for a peer of an earlier protocol.
UNKNOWN_PEER = N_("an older add-on")

# Reasons the connection could not be established: the first one of a session is kept.
CONNECTION_FAILURES = frozenset(
    (
        "logon_failed",
        "no_credentials",
        "access_denied",
        "account_expired",
        "password_expired",
        "account_locked",
        "account_disabled",
        "no_privileges",
        "host_not_found",
        "unreachable",
        "kdc_unreachable",
        "tls_failed",
        "certificate_mismatch",
        "connect_failed",
        "client_missing",
        "addin_missing",
        "already_running",
        "start_failed",
        "denied_by_server",
    )
)
# Reasons for which the session host itself ends a session; the log of xfreerdp, which
# is ended then, does not replace them.
HOST_DECISIONS = frozenset(("incompatible_older", "incompatible_newer", "silent_session"))
# Notices which do not end the session; each is announced once.
NOTICES = frozenset(("no_remote_speech", "keys_not_kept"))

_CONNECT = {
    "LOGON_FAILURE": "logon_failed",
    "WRONG_PASSWORD": "logon_failed",
    "AUTHENTICATION_FAILED": "logon_failed",
    "NO_OR_MISSING_CREDENTIALS": "no_credentials",
    "ACCESS_DENIED": "access_denied",
    "ACCOUNT_RESTRICTION": "access_denied",
    "LOGON_TYPE_NOT_GRANTED": "access_denied",
    "INSUFFICIENT_PRIVILEGES": "no_privileges",
    "ACCOUNT_EXPIRED": "account_expired",
    "PASSWORD_EXPIRED": "password_expired",
    "PASSWORD_CERTAINLY_EXPIRED": "password_expired",
    "PASSWORD_MUST_CHANGE": "password_expired",
    "ACCOUNT_LOCKED_OUT": "account_locked",
    "ACCOUNT_DISABLED": "account_disabled",
    "DNS_ERROR": "host_not_found",
    "DNS_NAME_NOT_FOUND": "host_not_found",
    "CONNECT_FAILED": "unreachable",
    "CONNECT_TRANSPORT_FAILED": "unreachable",
    "KDC_UNREACHABLE": "kdc_unreachable",
    "TLS_CONNECT_FAILED": "tls_failed",
    "SECURITY_NEGO_CONNECT_FAILED": "tls_failed",
}
_INFO = {
    "DISCONNECTED_BY_OTHER_CONNECTION": "other_connection",
    "LOGOFF_BY_USER": "logged_off",
    "RPC_INITIATED_DISCONNECT": "disconnected_by_server",
    "RPC_INITIATED_DISCONNECT_BY_USER": "disconnected_by_server",
    "RPC_INITIATED_LOGOFF": "forced_logoff",
    "IDLE_TIMEOUT": "idle_timeout",
    "LOGON_TIMEOUT": "session_timeout",
    "SERVER_INSUFFICIENT_PRIVILEGES": "no_privileges",
    "SERVER_DENIED_CONNECTION": "denied_by_server",
}

# Only the standard error stream of xfreerdp is read, which carries the messages of level
# WARN and above (winpr ConsoleAppender.c); informational lines go to standard output.
# "ERRCONNECT_LOGON_FAILURE [0x00020014]" and "ERRINFO_LOGOFF_BY_USER [0x0001000C]" come from
# freerdp_set_last_error_ex (freerdp.c) at level ERROR; the informational form
# "ERRINFO_IDLE_TIMEOUT (0x00000003):text" of rdp_print_errinfo (errinfo.c) is accepted too.
_LAST_ERROR = re.compile(r"\bERRCONNECT_([A-Z_]+) \[0x[0-9A-Fa-f]{8}\]")
_ERROR_INFO = re.compile(r"\bERRINFO_([A-Z_]+) (?:\[0x[0-9A-Fa-f]{8}\]|\(0x[0-9A-Fa-f]{8}\):)")
_FIXED_TEXTS = (
    # tls_print_new_certificate_warn, tls_print_certificate_error, name mismatch warning
    ("WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!", "certificate_mismatch"),
    ("WARNING: NEW HOST IDENTIFICATION!", "certificate_mismatch"),
    ("WARNING: CERTIFICATE NAME MISMATCH!", "certificate_mismatch"),
    ("Host key verification failed.", "certificate_mismatch"),
)


def classify(line: str) -> str | None:
    """Return the key for an xfreerdp log line, or None if it names no known reason."""

    match = _LAST_ERROR.search(line)
    if match and match[1] in _CONNECT:
        return _CONNECT[match[1]]
    match = _ERROR_INFO.search(line)
    if match and match[1] in _INFO:
        return _INFO[match[1]]
    for text, key in _FIXED_TEXTS:
        if text in line:
            return key
    return None


class ErrorRecord:
    """The reason for a session's failure or end, and the notices about the running session.

    The log thread and the channel threads write; the GUI thread reads.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key: str | None = None
        self._notices: list[str] = []
        self.peer: str | None = None

    def note(self, line: str) -> None:
        key = classify(line)
        if key is not None:
            self.set(key)

    def set(self, key: str) -> None:
        if key not in MESSAGES or key in NOTICES or key in HOST_DECISIONS:
            raise ValueError(key)
        with self._lock:
            # A connection failure and a decision of the session host stay the reason;
            # end-of-session keys follow each other.
            if self._key not in CONNECTION_FAILURES and self._key not in HOST_DECISIONS:
                self._key = key

    def decide(self, key: str, peer: str | None = None) -> None:
        """The session host ends the session for this reason; ``peer`` names the remote software."""
        if key not in HOST_DECISIONS and key != "connect_failed":
            raise ValueError(key)
        with self._lock:
            if self._key not in CONNECTION_FAILURES and self._key not in HOST_DECISIONS:
                self._key = key
                self.peer = peer

    def notice(self, key: str) -> None:
        """Records a notice once."""
        if key not in NOTICES:
            raise ValueError(key)
        with self._lock:
            if key not in self._notices:
                self._notices.append(key)

    def finish(self, connected: bool, failed: bool) -> None:
        """Names the end of a session whose log gave no reason or a connection failure."""
        with self._lock:
            if connected and self._key in ("unreachable", "tls_failed", "connect_failed"):
                # The transport failed after the session was up.
                self._key = "connection_lost"
            elif self._key is None and failed:
                self._key = "session_ended" if connected else "connect_failed"

    @property
    def key(self) -> str | None:
        with self._lock:
            return self._key

    @property
    def notices(self) -> list[str]:
        with self._lock:
            return list(self._notices)


# Where FreeRDP 3 looks for channel add-ins (FREERDP_ADDIN_PATH of the distributions).
ADDIN_DIRECTORIES = (
    Path("/usr/lib64/freerdp3"),
    Path("/usr/lib/freerdp3"),
    Path("/usr/lib/x86_64-linux-gnu/freerdp3"),
    Path("/usr/lib/aarch64-linux-gnu/freerdp3"),
)
ADDIN_NAME = "liborca-remote-client.so"


def missing_requirement(xfreerdp: str, control_socket: Path) -> str | None:
    """The key of a reason why no session can start on this computer, or None."""
    if shutil.which(xfreerdp) is None:
        return "client_missing"
    if not any((directory / ADDIN_NAME).is_file() for directory in ADDIN_DIRECTORIES):
        return "addin_missing"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(str(control_socket))
        except OSError:
            return None
    return "already_running"
