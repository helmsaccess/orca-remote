"""Session-scoped XRDP channel via its public distribution library."""

from __future__ import annotations

import ctypes as c
import os
import socket
import stat
from pathlib import Path
from typing import Protocol, runtime_checkable


def xrdp_library_path() -> Path:
    """Select the session's XRDP build explicitly, without library-path searching."""
    configured = os.environ.get("ORCA_REMOTE_XRDP_LIBRARY")
    if configured is None:
        return Path("/usr/lib64/xrdp/libxrdpapi.so")
    path = Path(configured)
    if not configured or not path.is_absolute():
        raise ValueError("ORCA_REMOTE_XRDP_LIBRARY must be an absolute library path")
    return path


class Channel(Protocol):
    def read(self, timeout: float) -> bytes | None: ...
    def write(self, data: bytes) -> None: ...
    def close(self) -> None: ...


@runtime_checkable
class Selectable(Protocol):
    """Optional for a Channel: a descriptor that is readable when read() has data or EOF."""

    def fileno(self) -> int: ...


class XrdpChannel:
    def __init__(self, name: str = "NVDA-SPEECH") -> None:
        if os.geteuid() == 0:
            raise PermissionError("run in the desktop user's session, never as root")
        self.lib = c.CDLL(str(xrdp_library_path()))
        self.lib.WTSVirtualChannelOpenEx.argtypes = [c.c_uint32, c.c_char_p, c.c_uint32]
        self.lib.WTSVirtualChannelOpenEx.restype = c.c_void_p
        self.lib.WTSVirtualChannelQuery.argtypes = [
            c.c_void_p,
            c.c_int,
            c.POINTER(c.c_void_p),
            c.POINTER(c.c_uint32),
        ]
        self.lib.WTSVirtualChannelQuery.restype = c.c_int
        self.lib.WTSFreeMemory.argtypes = [c.c_void_p]
        self.lib.WTSFreeMemory.restype = None
        self.lib.WTSVirtualChannelClose.argtypes = [c.c_void_p]
        self.lib.WTSVirtualChannelClose.restype = c.c_int
        # XRDP's public header defines dynamic/high priority as 3 (NOT Win32's flags).
        self.handle = self.lib.WTSVirtualChannelOpenEx(0xFFFFFFFF, name.encode("ascii"), 3)
        if not self.handle:
            raise ConnectionError("XRDP dynamic channel unavailable")

        value = c.c_void_p()
        size = c.c_uint32()
        try:
            if not self.lib.WTSVirtualChannelQuery(self.handle, 1, c.byref(value), c.byref(size)):
                raise ConnectionError("XRDP channel descriptor unavailable")
            if size.value != c.sizeof(c.c_int) or not value.value:
                raise ConnectionError("unsupported XRDP descriptor ABI")
            descriptor = c.cast(value, c.POINTER(c.c_int)).contents.value
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM, fileno=os.dup(descriptor))
        except Exception:
            self.lib.WTSVirtualChannelClose(self.handle)
            self.handle = None
            raise
        finally:
            if value.value:
                self.lib.WTSFreeMemory(value)

    def read(self, timeout: float) -> bytes | None:
        self.sock.settimeout(timeout)
        try:
            data = self.sock.recv(65536)
        except TimeoutError:
            return None
        if not data:
            raise ConnectionError("XRDP peer disconnected")
        return data

    def fileno(self) -> int:
        return self.sock.fileno()

    def write(self, data: bytes) -> None:
        # WTSVirtualChannelQuery is public API. Duplicating its descriptor permits
        # a real whole-write timeout; libxrdpapi's internal write loop can wait.
        self.sock.settimeout(1)
        self.sock.sendall(data)

    def close(self) -> None:
        if self.handle:
            self.sock.close()
            self.lib.WTSVirtualChannelClose(self.handle)
            self.handle = None


class UnixTestChannel:
    """Deterministic same-UID test peer; no listening TCP socket or credentials."""

    def __init__(self, path: str) -> None:
        info = os.stat(path, follow_symlinks=False)
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise PermissionError("test endpoint must be a same-user Unix socket")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(1)
        self.sock.connect(path)
        # Linux SO_PEERCRED: validate the accepting process as well as the pathname.
        import struct

        _pid, uid, _gid = struct.unpack(
            "3i", self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        if uid != os.getuid():
            self.close()
            raise PermissionError("test peer UID mismatch")

    def read(self, timeout: float) -> bytes | None:
        self.sock.settimeout(timeout)
        try:
            data = self.sock.recv(65536)
        except TimeoutError:
            return None
        if not data:
            raise ConnectionError("test peer disconnected")
        return data

    def fileno(self) -> int:
        return self.sock.fileno()

    def write(self, data: bytes) -> None:
        self.sock.settimeout(1)
        self.sock.sendall(data)

    def close(self) -> None:
        self.sock.close()
