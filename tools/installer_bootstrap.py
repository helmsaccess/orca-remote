#!/usr/bin/env python3
"""Standalone release bootstrap; generated payload is verified before import."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import stat
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

ARCHIVE_SHA256 = "@SHA256@"
PAYLOAD = b"@PAYLOAD@"
MAX_TOTAL = 32 * 1024 * 1024


def unpack(data: bytes, target: Path) -> Path:
    if len(data) > MAX_TOTAL or hashlib.sha256(data).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("Installationspaket beschädigt (SHA-256)")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        if len(entries) > 1024 or len(set(names)) != len(names):
            raise ValueError("Ungültige Paketdateiliste")
        if sum(entry.file_size for entry in entries) > MAX_TOTAL:
            raise ValueError("Installationspaket zu groß")
        for entry in entries:
            path = PurePosixPath(entry.filename)
            if (
                path.is_absolute()
                or ".." in path.parts
                or "\\" in entry.filename
                or not re.fullmatch(r"[A-Za-z0-9_./-]+", entry.filename)
                or stat.S_ISLNK(entry.external_attr >> 16)
                or entry.is_dir()
            ):
                raise ValueError("Unsicherer Paketpfad")
        manifest = json.loads(archive.read("SHA256.json"))
        if not isinstance(manifest, dict) or set(manifest) != set(names) - {"SHA256.json"}:
            raise ValueError("Ungültiges Paketmanifest")
        for name, expected in manifest.items():
            content = archive.read(name)
            if not isinstance(expected, str) or hashlib.sha256(content).hexdigest() != expected:
                raise ValueError("Prüfsummenfehler im Paket")
            destination = target / name
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with destination.open("xb") as stream:
                stream.write(content)
            destination.chmod(0o600)
    package = target / "orca_remote_control"
    if not (package / "_backend/orca_remote/user_install.py").is_file():
        raise ValueError("Installer fehlt im Paket")
    if not (target / "orca_remote_session/__init__.py").is_file():
        raise ValueError("Sitzungspaket fehlt im Paket")
    return package


def main() -> int:
    try:
        with tempfile.TemporaryDirectory(prefix="orca-remote-install-") as directory:
            package = unpack(base64.b64decode(PAYLOAD, validate=True), Path(directory))
            sys.dont_write_bytecode = True
            sys.path.insert(0, str(package / "_backend"))
            from orca_remote.user_install import main as install

            return install(package)
    except (ValueError, OSError, zipfile.BadZipFile, KeyError) as error:
        print(f"Installationspaket nicht verwendbar: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
