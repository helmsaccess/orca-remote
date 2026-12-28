#!/usr/bin/env python3
"""Build deterministic user-installable release files without fetching dependencies."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from orca_remote import __version__

PACKAGES = ("orca_remote_control", "orca_remote_session")


def payload(*packages: Path) -> bytes:
    files: dict[str, bytes] = {}
    for package in packages:
        for path in sorted(package.rglob("*")):
            if path.is_symlink():
                raise ValueError("Symlink in release payload")
            if path.is_file():
                if "__pycache__" in path.parts or path.suffix == ".pyc":
                    raise ValueError("Bytecode cache in release payload")
                files[f"{package.name}/{path.relative_to(package).as_posix()}"] = (
                    path.read_bytes()
                )
    manifest = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    files["SHA256.json"] = json.dumps(manifest, sort_keys=True, indent=2).encode()
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, data in sorted(files.items()):
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o100600 << 16
            archive.writestr(entry, data)
    return output.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", action="store_true",
        help="Also build the source distribution using uv and cached build dependencies",
    )
    args = parser.parse_args()
    subprocess.run([sys.executable, str(ROOT / "tools/build-extension.py")], check=True, timeout=60)
    dist = ROOT / "dist"
    data = payload(*(dist / name for name in PACKAGES))
    sha = hashlib.sha256(data).hexdigest()
    name = f"orca-remote-{__version__}-opensuse-x86_64"
    names = [f"{name}.zip", f"{name}.run"]
    if args.source:
        names.append(f"orca_remote-{__version__}.tar.gz")
    for filename in (*names, "SHA256SUMS"):
        if (dist / filename).is_symlink():
            raise ValueError("Symlinked release output")
    # Finish every build step before replacing the previous release. In
    # particular, uv can create a partial source archive before failing.
    with tempfile.TemporaryDirectory(prefix=".release-", dir=dist) as directory:
        staged = Path(directory)
        (staged / names[0]).write_bytes(data)
        source = (ROOT / "tools/installer_bootstrap.py").read_text()
        source = source.replace("@SHA256@", sha).replace("@PAYLOAD@", base64.b64encode(data).decode())
        installer = staged / names[1]
        installer.write_text(source)
        installer.chmod(0o755)
        if args.source:
            subprocess.run(
                ["uv", "build", "--offline", "--sdist", "--out-dir", str(staged)],
                cwd=ROOT, check=True, timeout=120,
            )
        checksums = "".join(
            f"{hashlib.sha256((staged / filename).read_bytes()).hexdigest()}  {filename}\n"
            for filename in names
        )
        (staged / "SHA256SUMS").write_text(checksums)
        # Same-filesystem replacements; publish the manifest last. This is not
        # a multi-file transaction against power loss or concurrent readers.
        for filename in (*names, "SHA256SUMS"):
            (staged / filename).replace(dist / filename)
    print(dist / names[1])


if __name__ == "__main__":
    main()
