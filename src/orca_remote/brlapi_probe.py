"""Bounded subprocess probe using the official installed Python BrlAPI binding."""

from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--cells", required=True, type=int)
    parser.add_argument("--auth-file", required=True, type=Path)
    args = parser.parse_args()
    if os.geteuid() == 0 or not 4101 < args.port <= 65535 or not 0 < args.cells <= 512:
        raise SystemExit("Invalid private BrlAPI probe parameters")
    info = args.auth_file.stat(follow_symlinks=False)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or info.st_size != 32
    ):
        raise SystemExit("Unsafe private BrlAPI key file")
    # This binding is intentionally isolated from Orca and from the I/O worker.
    # Its host/auth Cython parameters require bytes, not Python strings.
    import brlapi

    connection = brlapi.Connection(
        host=("127.0.0.1:" + str(args.port - 4101)).encode("ascii"),
        auth=os.fsencode(args.auth_file),
    )
    try:
        columns, rows = connection.displaySize
        if columns * rows != args.cells:
            raise SystemExit("Private BrlAPI geometry mismatch")
        print("ready")
    finally:
        connection.closeConnection()


if __name__ == "__main__":
    main()
