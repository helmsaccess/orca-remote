"""What the output module makes of a text and Speech Dispatcher's settings (docs/protokoll.md)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace

from .runtime import GlobalValues
from .speech_messages import (
    CAPITALS,
    MAX_PARTS,
    PUNCTUATION,
    Mark,
    Offsets,
    Output,
    Speak,
    Text,
    has_control_characters,
    is_kind_text,
    is_language,
)
from .speech_messages import Part as MessagePart
from .speech_rules import percent
from .utterance import Part
from .voices import find_voice
from .wire import MAX_TEXT, ProtocolError

# Field of the protocol, setting of Speech Dispatcher, Speech Dispatcher's default.
_VALUES = (
    ("rate", "rate", 0),
    ("pitch", "pitch", 0),
    ("range", "pitch_range", 0),
    ("volume", "volume", 100),
)
_KINDS = {"CHAR": "character", "KEY": "key"}


@dataclass(frozen=True)
class Request:
    """A ``speak`` message whose number is still open, with Speech Dispatcher's names of its
    marks after the module's own first one.  ``rest`` follows when it has been spoken: a
    text that is longer than one message may be.
    """

    message: Speak
    marks: tuple[tuple[int, str], ...]
    note: str
    rest: tuple[Speak, ...] = ()


def _percents(settings: Mapping[str, str], reference: GlobalValues) -> dict[str, tuple[int, int]]:
    """For each value what Orca sends and what is saved in its global voice set."""
    try:
        return {
            name: (percent(int(settings.get(setting, default))), percent(getattr(reference, name)))
            for name, setting, default in _VALUES
        }
    except ValueError as error:
        raise ProtocolError("invalid numeric speech setting") from error


def request(
    command: str,
    parts: Sequence[Part],
    settings: Mapping[str, str],
    output: Output,
    reference: GlobalValues,
) -> Request:
    """``command`` is SPEAK, CHAR or KEY of the module protocol."""
    kind = _KINDS.get(command)
    language: str | None = settings.get("language", "").replace("_", "-")
    if not language or language == "NULL" or not is_language(language):
        language = None
    voice = find_voice(output, settings.get("synthesis_voice", ""), language)
    punctuation = settings.get("punctuation_mode", "none")
    capitals = settings.get("cap_let_recogn", "none")
    values = _percents(settings, reference)
    by = Offsets(**{name: sent - saved for name, (sent, saved) in values.items()})
    content: list[MessagePart] = []
    marks: list[tuple[int, str]] = []
    if kind is not None:
        if len(parts) != 1 or not is_kind_text(parts[0].text):
            raise ProtocolError("invalid character or key")
        content.append(Text(parts[0].text))
    else:
        # The first mark tells when speaking begins.
        content.append(Mark(1))
        for part in parts:
            if part.text:
                content.append(Text(_clean(part.text)))
            if part.mark:
                marks.append((len(marks) + 2, part.mark))
                content.append(Mark(marks[-1][0]))
    first, *rest = _divide(content)
    message = Speak(
        utterance=0,
        parts=first,
        language=language,
        voice=voice.identifier if voice is not None else None,
        by=by,
        punctuation=punctuation if punctuation in PUNCTUATION else "none",
        capitals=capitals if capitals in CAPITALS else None,
        kind=kind,
    )
    shown = ", ".join(
        f"{name} {sent}-{saved}={sent - saved:+d}" for name, (sent, saved) in values.items()
    )
    note = f"lang {language}, voice {message.voice or 'default'}, {shown}"
    return Request(
        message, tuple(marks), note, tuple(replace(message, parts=parts) for parts in rest)
    )


def _divide(parts: Sequence[MessagePart]) -> Iterator[tuple[MessagePart, ...]]:
    """The parts of each message within the limits; a text is cut after a space."""
    found: list[MessagePart] = []
    size = 0
    for part in parts:
        if len(found) == MAX_PARTS:
            yield tuple(found)
            found, size = [], 0
        while isinstance(part, Text) and size + len(part.text.encode()) > MAX_TEXT:
            room = part.text.encode()[: MAX_TEXT - size].decode(errors="ignore")
            room = room[: room.rfind(" ") + 1] or ("" if size else room)
            if room:
                found.append(Text(room))
                part = Text(part.text[len(room) :])
            yield tuple(found)
            found, size = [], 0
        if isinstance(part, Text):
            size += len(part.text.encode())
        found.append(part)
    yield tuple(found)


def _clean(text: str) -> str:
    """Web pages and terminals can hold control characters, which the protocol does not allow."""
    if not has_control_characters(text, "\t\n"):
        return text
    return "".join(
        " " if has_control_characters(char, "\t\n") else char for char in text
    )
