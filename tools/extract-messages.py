#!/usr/bin/env python3
"""Regenerate the message templates of both extension packages and merge them into the catalogues."""

from __future__ import annotations

import subprocess
from pathlib import Path

root = Path(__file__).resolve().parents[1]
SESSION_SOURCES = (
    "src/orca_remote/session_keys.py",
    "src/orca_remote/session_errors.py",
    "src/orca_remote/connections.py",
    "src/orca_remote/connection_dialog.py",
    "orca_extension/orca_remote_session.py",
)
# Gettext domain (the package name) -> the sources that mark its messages.
DOMAINS = {
    "orca_remote_control": ("orca_extension/orca_remote_control.py",),
    "orca_remote_session": SESSION_SOURCES,
}


def catalog_directory(domain: str) -> Path:
    return root / "orca_extension/po" / domain


def main() -> None:
    for domain, sources in DOMAINS.items():
        directory = catalog_directory(domain)
        template = directory / f"{domain}.pot"
        subprocess.run(
            [
                "xgettext",
                "--language=Python",
                "--keyword=_",
                "--keyword=N_",
                "--from-code=UTF-8",
                "--add-location=file",
                f"--package-name={domain}",
                "--package-version=",
                "--no-wrap",
                "-o",
                str(template),
                *sources,
            ],
            check=True,
            cwd=root,
            timeout=60,
        )
        for catalog in sorted(directory.glob("*.po")):
            subprocess.run(
                ["msgmerge", "--update", "--backup=none", "--no-wrap", str(catalog), str(template)],
                check=True,
                timeout=60,
            )
        print(template)


if __name__ == "__main__":
    main()
