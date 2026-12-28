"""The arithmetic of speech values and the comparison of languages (docs/protokoll.md).

Values of the protocol are whole numbers from 0 to 100, Speech Dispatcher
counts from -100 to 100.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable


def percent(ssip: int) -> int:
    """A Speech Dispatcher value in the protocol's scale; halves are rounded up."""
    return (ssip + 101) // 2


def ssip(value: int) -> int:
    return value * 2 - 100


def ssip_value(value: float, top: int) -> int:
    """A value of Orca from 0 to ``top`` as Orca itself gives it to Speech Dispatcher."""
    return int(200 // top * max(0, min(top, value)) - 100)


def heard(local: int, *offsets: int) -> int:
    """The value to speak with: the local one moved by all offsets, limited once at the end."""
    return max(0, min(100, local + sum(offsets)))


def primary(language: str) -> str:
    """``en`` of ``en-US``."""
    return language.split("-", 1)[0].casefold()


def languages_match(one: str, other: str) -> bool:
    return primary(one) == primary(other)


def find_language(wanted: str, known: Iterable[str]) -> str | None:
    """The code to speak a language with, None if the list has not got it.

    That is the list's own code; if it has several other regions of the
    language, the part before the first hyphen, because the synthesizer knows
    best which of its regions is the usual one.
    """
    same = {code.casefold(): code for code in known if languages_match(wanted, code)}
    if len(same) == 1:
        return next(iter(same.values()))
    return same.get(wanted.casefold(), primary(wanted)) if same else None


def locale_language() -> str:
    """The language of this computer's messages, for example ``de``."""
    names = (os.environ.get(name) for name in ("LC_ALL", "LC_MESSAGES", "LANG"))
    code = re.split(r"[-_.@]", next(filter(None, names), "en"))[0].lower()
    return code if code.isascii() and code.isalpha() and code not in ("c", "posix") else "en"
