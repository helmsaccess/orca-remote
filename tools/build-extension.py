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
from orca_remote import NVDA_ADDON_VERSION, __version__


def copy_gui_adapters(source: Path, destination: Path) -> None:
    """Keep GUI helpers loadable under the official Orca 51.1 namespace contract."""
    for name in (
        "braille_routing.py",
        "braille_runtime.py",
        "braille_protocol.py",
        "wire.py",
        "routing.py",
        "runtime.py",
        "speech_rules.py",
    ):
        shutil.copyfile(source / name, destination / name)


SESSION_MODULES = (
    "session_keys.py",
    "session_errors.py",
    "session_guard.py",
    "connections.py",
    "connection_dialog.py",
    "speech_rules.py",
    "speech_settings.py",
    "session_state.py",
    "session_log.py",
    "x11.py",
)


def copy_session_modules(source: Path, destination: Path) -> None:
    """Flat adapters of the modules the client-role extension imports (same Orca contract)."""
    for name in SESSION_MODULES:
        shutil.copyfile(source / name, destination / name)


def copy_backend(source: Path, stage: Path) -> None:
    backend = stage / "_backend/orca_remote"
    backend.mkdir(parents=True)
    (stage / "_backend/__init__.py").write_text('"""Standalone child backend."""\n')
    for module in sorted(source.glob("*.py")):
        shutil.copyfile(module, backend / module.name)


def compile_catalogs(domain: str, stage: Path) -> None:
    """Ship the catalogues of a package and their compiled form where Orca looks for them."""
    catalogs = root / "orca_extension/po" / domain
    shutil.copytree(catalogs, stage / "po")
    for source in sorted(catalogs.glob("*.po")):
        target = stage / "locale" / source.stem / "LC_MESSAGES" / f"{domain}.mo"
        target.parent.mkdir(parents=True)
        subprocess.run(["msgfmt", "--check", "-o", str(target), str(source)], check=True, timeout=15)


def publish(stage: Path, target: Path) -> None:
    if target.is_symlink():
        raise SystemExit("Refusing a symlinked package output")
    if target.exists():
        shutil.rmtree(target)
    shutil.move(str(stage), target)


def with_versions(init: str) -> str:
    return init.replace('VERSION = "@VERSION@"', f'VERSION = "{__version__}"').replace(
        'NVDA_ADDON_VERSION = "@NVDA_ADDON_VERSION@"', f'NVDA_ADDON_VERSION = "{NVDA_ADDON_VERSION}"'
    )


def build_session(dist: Path) -> Path:
    """The client-role package: session extension, its flat modules and the session host."""
    with tempfile.TemporaryDirectory(prefix="orca-package-", dir=dist) as temporary:
        stage = Path(temporary) / "orca_remote_session"
        stage.mkdir()
        copy_backend(root / "src/orca_remote", stage)
        copy_session_modules(root / "src/orca_remote", stage)
        init = (root / "orca_extension/orca_remote_session.py").read_text()
        (stage / "__init__.py").write_text(
            with_versions(init)
        )
        shutil.copyfile(root / "COPYING", stage / "COPYING")
        compile_catalogs("orca_remote_session", stage)
        target = dist / "orca_remote_session"
        publish(stage, target)
    return target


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
        # Orca 51.1 supports direct package-helper imports but does not create the
        # synthetic top-level namespace needed by nested imports. Generate flat
        # GUI adapters from the same canonical sources; never patch its loader.
        copy_backend(root / "src/orca_remote", stage)
        copy_gui_adapters(root / "src/orca_remote", stage)
        init = (root / "orca_extension/orca_remote_control.py").read_text()
        (stage / "__init__.py").write_text(
            with_versions(init)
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
        compile_catalogs("orca_remote_control", stage)
        target = dist / "orca_remote_control"
        publish(stage, target)
    print(target)
    print(build_session(dist))


if __name__ == "__main__":
    main()
