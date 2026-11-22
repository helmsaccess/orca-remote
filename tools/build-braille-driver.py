#!/usr/bin/env python3
"""Build the documented BRLTTY driver against an explicitly configured 6.9.1 SDK.

Does not download, patch or install BRLTTY. Build on the target distribution.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sdk", required=True, type=Path, help="Configured BRLTTY 6.9.1 source tree"
    )
    parser.add_argument(
        "--output", type=Path, help="Output directory, defaults to project dist/native"
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    sdk = args.sdk.resolve(strict=True)
    config = sdk / "config.h"
    if not config.is_file() or config.stat().st_size > 262144:
        parser.error("A configured, bounded config.h is required")
    match = re.search(r'^#define PACKAGE_VERSION "([^"]+)"$', config.read_text(), re.MULTILINE)
    if match is None or match[1] != "6.9.1":
        parser.error("This driver is currently bound to BRLTTY 6.9.1")
    if not (sdk / "Headers/brl_driver.h").is_file():
        parser.error("The matching BRLTTY headers are required")
    out = args.output or root / "dist/native"
    out.mkdir(parents=True, exist_ok=True)
    artifact = out / "libbrlttybnr.so"
    environment = dict(os.environ)
    # Keep BRLTTY's required driver date/time strings reproducible.
    environment.setdefault("SOURCE_DATE_EPOCH", "1794749233")
    command = [
        "gcc",
        "-std=gnu11",
        "-O2",
        "-fPIC",
        "-shared",
        "-fstack-protector-strong",
        "-D_FORTIFY_SOURCE=3",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-DHAVE_CONFIG_H",
        "-DDRIVER_CODE=nr",
        "-DDRIVER_NAME=OrcaRemote",
        '-DDRIVER_COMMENT="RDP braille bridge"',
        '-DDRIVER_VERSION="0.2.0"',
        '-DDRIVER_DEVELOPERS="Orca Remote contributors"',
        "-I",
        str(sdk),
        "-I",
        str(sdk / "Headers"),
        "-Wl,-z,relro,-z,now,-z,noexecstack",
        str(root / "native/braille.c"),
        "-o",
        str(artifact),
    ]
    subprocess.run(command, check=True, timeout=60, env=environment)
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    (out / "build.json").write_text(
        json.dumps({"brltty": match[1], "artifact": artifact.name, "sha256": digest}, indent=2)
        + "\n"
    )
    print(json.dumps({"brltty": match[1], "artifact": str(artifact), "sha256": digest}))


if __name__ == "__main__":
    main()
