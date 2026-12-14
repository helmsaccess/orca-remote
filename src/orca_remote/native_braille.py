"""Private same-UID endpoint for the documented native BRLTTY driver."""

from __future__ import annotations

import fcntl
import hashlib
import os
import socket
import stat
import struct
from pathlib import Path

from .braille_protocol import MAX_CELLS, MAX_ROWS, CellDecoder, Input
from .runtime import display_name
from .wire import ProtocolError


class NativeEndpoint:
    def __init__(self, directory: Path, display: str) -> None:
        if os.geteuid() == 0:
            raise PermissionError("Braille bridge must run in the desktop user session")
        info = directory.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Private owned braille runtime directory required")
        key = hashlib.sha256(display_name(display).encode()).hexdigest()[:16]
        self.path = directory / (key + ".braille.sock")
        self.lock_path = directory / (key + ".braille.lock")
        self.lock_fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        info = os.fstat(self.lock_fd)
        try:
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise PermissionError("Unsafe braille instance lock")
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.lock_fd)
            raise
        self.listener: socket.socket | None = None
        self.client: socket.socket | None = None
        self.inode: int | None = None
        self.columns = 0
        self.rows = 0
        self.decoder: CellDecoder | None = None

    @property
    def connected(self) -> bool:
        return self.client is not None

    def open(self, columns: int, rows: int) -> None:
        if (
            type(columns) is not int
            or type(rows) is not int
            or columns <= 0
            or not 0 < rows <= MAX_ROWS
            or columns * rows > MAX_CELLS
        ):
            raise ProtocolError("Invalid native braille dimensions")
        self.close()
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise PermissionError("Unsafe stale braille endpoint")
            self.path.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(self.path))
            self.inode = self.path.lstat().st_ino
            self.path.chmod(0o600)
            listener.listen(1)
            listener.setblocking(False)
        except OSError:
            listener.close()
            self._unlink()
            raise
        self.listener = listener
        self.columns, self.rows = columns, rows
        self.decoder = CellDecoder(columns * rows)

    def _accept(self) -> None:
        if self.listener is None or self.client is not None:
            return
        try:
            client, _ = self.listener.accept()
        except BlockingIOError:
            return
        try:
            _pid, uid, _gid = struct.unpack(
                "3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            if uid != os.getuid():
                raise PermissionError("Foreign braille driver UID")
            client.settimeout(0.1)
            client.sendall(b"ORB1" + struct.pack("<HH", self.columns, self.rows))
            client.setblocking(False)
        except OSError:
            client.close()
            raise
        self.client = client
        self.decoder = CellDecoder(self.columns * self.rows)

    def descriptors(self) -> list[int]:
        """Readable when poll() has work: the driver's cells, else a pending driver connection."""
        source = self.client or self.listener
        return [source.fileno()] if source is not None else []

    def poll(self) -> bytes | None:
        self._accept()
        latest: bytes | None = None
        # Read until EAGAIN so the newest complete frame wins; bounded against a flooding driver.
        for _ in range(16):
            if self.client is None or self.decoder is None:
                break
            try:
                data = self.client.recv(4096)
            except BlockingIOError:
                break
            except OSError:
                self._drop_client()
                break
            if not data:
                self._drop_client()
                break
            latest = self.decoder.feed(data) or latest
        return latest

    def send_input(self, command: Input) -> bool:
        frame = command.native(self.columns * self.rows)
        if self.client is None:
            return False
        try:
            self.client.settimeout(0.1)
            self.client.sendall(frame)
            self.client.setblocking(False)
            return True
        except OSError:
            self._drop_client()
            return False

    def _drop_client(self) -> None:
        if self.client is not None:
            self.client.close()
            self.client = None
        self.decoder = None

    def _unlink(self) -> None:
        if self.inode is not None:
            try:
                info = self.path.lstat()
                if (
                    stat.S_ISSOCK(info.st_mode)
                    and info.st_uid == os.getuid()
                    and info.st_ino == self.inode
                ):
                    self.path.unlink()
            except FileNotFoundError:
                pass
            self.inode = None

    def close(self) -> None:
        self._drop_client()
        if self.listener is not None:
            self.listener.close()
            self.listener = None
        self._unlink()

    def shutdown(self) -> None:
        self.close()
        if self.lock_fd >= 0:
            os.close(self.lock_fd)
            self.lock_fd = -1
