"""Reads the example files of the protocol (docs/protokoll.md, "Beispieldateien").

Only the standard library is used, so that every implementation can take this
directory as it is.
"""

from __future__ import annotations

import json
from pathlib import Path


def load(name: str) -> object:
    """The content of ``<name>.json`` with ``$text`` and ``$list`` written out."""
    path = Path(__file__).with_name(f"{name}.json")
    return expand(json.loads(path.read_text(encoding="utf-8")))


def expand(value: object) -> object:
    if isinstance(value, list):
        return [expand(item) for item in value]
    if isinstance(value, dict):
        if "$text" in value:
            return value["$text"] * value["count"]
        if "$list" in value:
            return [expand(numbered(value["$list"], n)) for n in range(1, value["count"] + 1)]
        return {key: expand(item) for key, item in value.items()}
    return value


def numbered(value: object, number: int) -> object:
    """``"#"`` becomes the number, ``#`` within a longer text its digits."""
    if isinstance(value, dict):
        return {key: numbered(item, number) for key, item in value.items()}
    if isinstance(value, list):
        return [numbered(item, number) for item in value]
    if isinstance(value, str):
        return number if value == "#" else value.replace("#", str(number))
    return value


def line(example: dict[str, object]) -> bytes:
    """The bytes of a message example, with the line end."""
    text = example.get("line")
    if text is None:
        text = json.dumps(example["message"], ensure_ascii=False)
    return str(text).encode("utf-8") + b"\n"
