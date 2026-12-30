"""Remote connections: stored settings, certificate fingerprint and session start.

A connection is stored without its password.  The password lives in the
desktop's secret service (libsecret) when the user asks to remember it, and is
handed to the session host through its standard input, never through arguments.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from .session_errors import N_, missing_requirement
from .session_keys import CONTROL_SOCKET

DEFAULT_PORT = 3389
PROTOCOL_SSL = 0x00000001
PROTOCOL_HYBRID = 0x00000002
MAX_FIELD = 104
MAX_HOST = 253
_FINGERPRINT = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){31}")
_HOST_LABEL = re.compile(r"[A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?")
_NEG_TYPE_RESPONSE = 2
_NEG_TYPE_FAILURE = 3
_MAX_CONFIRM = 512


class InputError(ValueError):
    """A problem the user can read: a translatable text, the field it concerns and its values.

    ``text`` is marked with ``N_``; the values are filled in after it is translated.
    """

    def __init__(self, text: str, field: str = "", **values: object) -> None:
        super().__init__(text)
        self.text = text
        self.field = field
        self.values = values

    def message(self, translate: Callable[[str], str]) -> str:
        return translate(self.text).format(**self.values)


@dataclass(frozen=True)
class Connection:
    name: str
    host: str
    port: int = DEFAULT_PORT
    user: str = ""
    domain: str = ""
    fingerprint: str = ""
    windowed: bool = False


def _printable(text: str) -> bool:
    return text.isprintable()


def _valid_host(host: str) -> bool:
    if not host or len(host) > MAX_HOST or host[0] in "-/" or any(c.isspace() for c in host):
        return False
    literal = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if ":" in literal:
        try:
            socket.inet_pton(socket.AF_INET6, literal)
        except OSError:
            return False
        return True
    if re.fullmatch(r"[0-9.]+", host):
        try:
            socket.inet_pton(socket.AF_INET, host)
        except OSError:
            return False
        return True
    return all(_HOST_LABEL.fullmatch(label) for label in host.rstrip(".").split("."))


def validate(conn: Connection) -> None:
    """Raise InputError when a field is unusable."""
    if not 1 <= len(conn.name) <= 64 or not _printable(conn.name) or "/" in conn.name:
        raise InputError(
            N_("The name must have 1 to 64 printable characters and no slash."), "name"
        )
    if not _valid_host(conn.host):
        raise InputError(N_("The computer must be a host name or an IP address."), "host")
    if isinstance(conn.port, bool) or not 1 <= conn.port <= 65535:
        raise InputError(N_("The port must be between 1 and 65535."), "port")
    for field, value, text in (
        ("user", conn.user, N_("The user must not contain spaces, colons or slashes.")),
        ("domain", conn.domain, N_("The domain must not contain spaces, colons or slashes.")),
    ):
        if (
            len(value) > MAX_FIELD
            or not _printable(value)
            or any(c in value for c in ":/")
            or any(c.isspace() for c in value)
        ):
            raise InputError(text, field)
    if conn.fingerprint and not _FINGERPRINT.fullmatch(conn.fingerprint):
        raise InputError(N_("The certificate fingerprint has an invalid format."), "fingerprint")


def validate_all(connections: list[Connection]) -> None:
    """Raise InputError when a connection is unusable or two share a name."""
    seen: set[str] = set()
    for conn in connections:
        validate(conn)
        if conn.name.casefold() in seen:
            raise InputError(N_("A connection with this name exists already."), "name")
        seen.add(conn.name.casefold())


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME", "")
    root = Path(base) if base.startswith("/") else Path.home() / ".config"
    return root / "orca-remote" / "connections.json"


def _from_entry(entry: object) -> Connection | None:
    if not isinstance(entry, dict):
        return None
    try:
        conn = Connection(
            name=entry["name"],
            host=entry["host"],
            port=entry.get("port", DEFAULT_PORT),
            user=entry.get("user", ""),
            domain=entry.get("domain", ""),
            fingerprint=entry.get("fingerprint", ""),
            windowed=entry.get("windowed", False),
        )
        if not all(isinstance(v, str) for v in (conn.name, conn.host, conn.user, conn.domain)):
            return None
        if not isinstance(conn.fingerprint, str) or not isinstance(conn.windowed, bool):
            return None
        if not isinstance(conn.port, int):
            return None
        validate(conn)
    except (KeyError, ValueError):
        return None
    return conn


def load() -> list[Connection]:
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = data.get("connections") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    result: list[Connection] = []
    seen: set[str] = set()
    for entry in entries:
        conn = _from_entry(entry)
        if conn is not None and conn.name.casefold() not in seen:
            seen.add(conn.name.casefold())
            result.append(conn)
    return result


def save(connections: list[Connection]) -> None:
    validate_all(connections)
    path = config_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = json.dumps({"connections": [asdict(c) for c in connections]}, indent=2)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".connections-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload + "\n")
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _resolves(host: str) -> bool:
    try:
        socket.getaddrinfo(host, None)
    except OSError:
        return False
    return True


def with_resolvable_host(conn: Connection) -> Connection:
    """Fall back to the name in the domain when a short computer name is unknown.

    A network without a search domain does not find "computer" although
    "computer.example.org" exists and the connection names that domain.
    """
    if "." in conn.host or ":" in conn.host or "." not in conn.domain:
        return conn
    qualified = f"{conn.host}.{conn.domain}"
    if _resolves(conn.host) or not _resolves(qualified):
        return conn
    return replace(conn, host=qualified)


def xfreerdp_arguments(conn: Connection) -> list[str]:
    host = conn.host.strip("[]")
    address = f"[{host}]" if ":" in host else host
    arguments = [
        f"/v:{address}:{conn.port}",
        f"/u:{conn.user}",
        f"/d:{conn.domain}",
        "/from-stdin",
    ]
    if conn.fingerprint:
        arguments.append(f"/cert:fingerprint:sha256:{conn.fingerprint}")
    return arguments


def x224_connection_request() -> bytes:
    """TPKT and X.224 Connection Request with RDP_NEG_REQ (MS-RDPBCGR 2.2.1.1)."""
    negotiation = struct.pack("<BBHI", 1, 0, 8, PROTOCOL_SSL | PROTOCOL_HYBRID)
    tpdu = bytes([6 + len(negotiation), 0xE0]) + b"\x00\x00\x00\x00\x00" + negotiation
    return struct.pack(">BBH", 3, 0, 4 + len(tpdu)) + tpdu


def parse_connection_confirm(data: bytes) -> int:
    """Return the selected protocol of an RDP_NEG_RSP, or raise InputError."""
    if len(data) < 11 or data[0] != 3:
        raise InputError(N_("The computer did not answer like a remote desktop server."))
    length = int(struct.unpack(">H", data[2:4])[0])
    if length > len(data) or length < 11 or data[5] != 0xD0:
        raise InputError(N_("The computer did not answer like a remote desktop server."))
    if length < 19:
        raise InputError(N_("The computer does not offer an encrypted connection."))
    kind, _flags, size, value = struct.unpack("<BBHI", data[11:19])
    if kind == _NEG_TYPE_FAILURE:
        raise InputError(N_("The computer refused the connection."))
    if kind != _NEG_TYPE_RESPONSE or size != 8:
        raise InputError(N_("The computer sent an unexpected answer."))
    if value not in (PROTOCOL_SSL, PROTOCOL_HYBRID):
        raise InputError(N_("The computer does not offer an encrypted connection."))
    return int(value)


def _read_confirm(sock: socket.socket) -> bytes:
    data = b""
    while len(data) < 4:
        chunk = sock.recv(4 - len(data))
        if not chunk:
            raise InputError(N_("The computer closed the connection."))
        data += chunk
    total = int(struct.unpack(">H", data[2:4])[0])
    if total > _MAX_CONFIRM:
        raise InputError(N_("The computer did not answer like a remote desktop server."))
    while len(data) < total:
        chunk = sock.recv(total - len(data))
        if not chunk:
            raise InputError(N_("The computer closed the connection."))
        data += chunk
    return data


def format_fingerprint(certificate: bytes) -> str:
    digest = hashlib.sha256(certificate).hexdigest()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def fetch_fingerprint(host: str, port: int, timeout: float = 10.0) -> str:
    """Return the SHA-256 fingerprint of the certificate the server presents."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(x224_connection_request())
            parse_connection_confirm(_read_confirm(sock))
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            with context.wrap_socket(sock, server_hostname=None) as tls:
                certificate = tls.getpeercert(binary_form=True)
    except (OSError, ssl.SSLError) as error:
        raise InputError(N_("The computer cannot be reached.")) from error
    if not certificate:
        raise InputError(N_("The computer presented no certificate."))
    return format_fingerprint(certificate)


class Passwords:
    """Passwords in the secret service; nothing is stored without libsecret."""

    SCHEMA_NAME = "org.orca-remote.Connection"

    def __init__(self) -> None:
        self._secret: Any = None
        self._schema: Any = None
        self._error: Any = Exception
        try:
            import gi  # type: ignore[import-untyped]

            gi.require_version("Secret", "1")
            from gi.repository import GLib, Secret  # type: ignore[import-untyped]

            self._schema = Secret.Schema.new(
                self.SCHEMA_NAME,
                Secret.SchemaFlags.NONE,
                {"connection": Secret.SchemaAttributeType.STRING},
            )
            self._secret = Secret
            self._error = GLib.Error
        except (ImportError, ValueError):
            self._secret = None

    @property
    def available(self) -> bool:
        return self._secret is not None

    def lookup(self, name: str) -> str | None:
        if self._secret is None:
            return None
        try:
            found = self._secret.password_lookup_sync(self._schema, {"connection": name}, None)
        except self._error:
            return None
        return str(found) if found is not None else None

    def store(self, name: str, password: str) -> None:
        if self._secret is None:
            return
        try:
            self._secret.password_store_sync(
                self._schema,
                {"connection": name},
                self._secret.COLLECTION_DEFAULT,
                f"Remote connection {name}",
                password,
                None,
            )
        except self._error as error:
            raise InputError(N_("The password could not be stored.")) from error

    def clear(self, name: str) -> None:
        if self._secret is None:
            return
        try:
            self._secret.password_clear_sync(self._schema, {"connection": name}, None)
        except self._error:
            return


def backend_root() -> Path:
    """Directory that holds the ``orca_remote`` package the session host runs from.

    An installed extension package carries it as ``_backend`` next to its flat
    modules; in the source tree it is the parent of the package.
    """
    here = Path(__file__).resolve().parent
    bundled = here / "_backend"
    if (bundled / "orca_remote" / "session_host.py").is_file():
        return bundled
    return here.parent


def session_problem() -> str | None:
    """The message key of a reason why no session can start now, or None."""
    base = os.environ.get("XDG_RUNTIME_DIR", "")
    if not base.startswith("/"):
        return "connect_failed"
    return missing_requirement("xfreerdp", Path(base) / "orca-remote" / CONTROL_SOCKET)


def start_session(conn: Connection, password: str) -> subprocess.Popen[bytes]:
    """Start the session host for a connection and hand it the password."""
    if "\n" in password or "\r" in password:
        raise InputError(N_("The password must not contain a line break."))
    package_parent = str(backend_root())
    existing = os.environ.get("PYTHONPATH", "")
    env = dict(os.environ)
    env["PYTHONPATH"] = package_parent + (os.pathsep + existing if existing else "")
    command = [
        sys.executable,
        "-m",
        "orca_remote.session_host",
        "--title",
        conn.name,
        *(["--windowed"] if conn.windowed else []),
        "--",
        *xfreerdp_arguments(with_resolvable_host(conn)),
    ]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, env=env)
    assert process.stdin is not None
    try:
        process.stdin.write((password + "\n").encode("utf-8"))
        process.stdin.close()
    except OSError:
        pass
    return process
