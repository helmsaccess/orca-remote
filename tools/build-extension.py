#!/usr/bin/env python3
"""Build a self-contained Orca extension package from canonical sources."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "src"))
from orca_remote import __version__


def copy_gui_adapters(source: Path, destination: Path) -> None:
    """Keep GUI helpers loadable under the official Orca 51.1 namespace contract."""
    for name in (
        "braille_routing.py",
        "braille_runtime.py",
        "braille_protocol.py",
        "wire.py",
        "routing.py",
        "runtime.py",
    ):
        shutil.copyfile(source / name, destination / name)


def main() -> None:
    dist = root / "dist"
    if dist.is_symlink():
        raise SystemExit("Refusing a symlinked distribution directory")
    dist.mkdir(exist_ok=True)
    native = dist / "native"
    metadata = json.loads((native / "build.json").read_text())
    module = native / "libbrlttybnr.so"
    if (
        metadata.get("brltty") != "6.9.1"
        or metadata.get("artifact") != module.name
        or metadata.get("sha256") != hashlib.sha256(module.read_bytes()).hexdigest()
    ):
        raise SystemExit("A verified BRLTTY 6.9.1 native build is required")
    with tempfile.TemporaryDirectory(prefix="orca-package-", dir=dist) as temporary:
        stage = Path(temporary) / "orca_remote_control"
        backend = stage / "_backend/orca_remote"
        backend.mkdir(parents=True)
        (stage / "_backend/__init__.py").write_text('"""Standalone child backend."""\n')
        # Orca 51.1 supports direct package-helper imports but does not create the
        # synthetic top-level namespace needed by nested imports. Generate flat
        # GUI adapters from the same canonical sources; never patch its loader.
        copy_gui_adapters(root / "src/orca_remote", stage)
        for source in sorted((root / "src/orca_remote").glob("*.py")):
            shutil.copyfile(source, backend / source.name)
        init = (root / "orca_extension/orca_remote_control.py").read_text()
        (stage / "__init__.py").write_text(
            init.replace('VERSION = "@VERSION@"', f'VERSION = "{__version__}"')
        )
        (stage / "native").mkdir()
        for name in (module.name, "build.json"):
            shutil.copyfile(native / name, stage / "native" / name)
        # Ship the corresponding source/build instructions for the native binary
        # alongside the complete Python sources already included in the package.
        native_source = stage / "native/source"
        (native_source / "native").mkdir(parents=True)
        (native_source / "tools").mkdir()
        shutil.copyfile(root / "native/braille.c", native_source / "native/braille.c")
        shutil.copyfile(root / "native/README.md", native_source / "native/README.md")
        shutil.copyfile(
            root / "tools/build-braille-driver.py", native_source / "tools/build-braille-driver.py"
        )
        shutil.copyfile(root / "COPYING", stage / "COPYING")
        catalogs = root / "orca_extension/po"
        if catalogs.is_dir():
            shutil.copytree(catalogs, stage / "po")
            for source in sorted(catalogs.glob("*.po")):
                target = stage / "locale" / source.stem / "LC_MESSAGES/orca_remote_control.mo"
                target.parent.mkdir(parents=True)
                subprocess.run(
                    ["msgfmt", "--check", "-o", str(target), str(source)], check=True, timeout=15
                )
        target = dist / "orca_remote_control"
        if target.is_symlink():
            raise SystemExit("Refusing a symlinked package output")
        if target.exists():
            shutil.rmtree(target)
        shutil.move(str(stage), target)
    print(target)


if __name__ == "__main__":
    main()
