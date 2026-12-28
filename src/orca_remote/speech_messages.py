"""The messages of the channel NVDA-SPEECH as typed values (docs/protokoll.md).

``parse_client_message`` and ``parse_host_message`` check a decoded JSON object
completely before anything uses it; ``encode_message`` writes a value back.
Rules that depend on earlier messages (ascending utterance numbers, the number
of open utterances, a mark the open utterance does not have) belong to the
roles.  Nothing here reads, writes or speaks.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .speech_rules import primary
from .wire import MAX_TEXT, MAX_UTTERANCE, ProtocolError, encode

FEATURES = frozenset(
    (
        "rate",
        "pitch",
        "range",
        "volume",
        "characters",
        "break",
        "phonemes",
        "capitals",
        "tone",
        "sound",
        "attributes",
    )
)
PUNCTUATION = ("none", "some", "most", "all")
CAPITALS = ("spell", "icon")
KINDS = ("character", "key")
MAX_LANGUAGES = 512
MAX_VOICES = 1024
MAX_VOICE_ID = 512
MAX_VOICE_NAME = 256
MAX_FEATURES = 32
MAX_PARTS = 4096
MAX_KIND_TEXT = 128
MAX_PHONEMES = 1024
MAX_BREAK_MS = 10000
MAX_OPEN = 16
_LANGUAGE = re.compile(r"[A-Za-z0-9-]{1,64}")
_SOUND = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True)
class Voice:
    identifier: str
    name: str
    language: str


@dataclass(frozen=True)
class Output:
    """What the client can speak; replaces the one before."""

    languages: tuple[str, ...]
    voices: tuple[Voice, ...]
    features: frozenset[str]


@dataclass(frozen=True)
class Progress:
    utterance: int
    mark: int


@dataclass(frozen=True)
class Done:
    utterance: int
    cancelled: bool


@dataclass(frozen=True)
class Pong:
    pass


ClientMessage = Output | Progress | Done | Pong


@dataclass(frozen=True)
class Offsets:
    """Differences to the client's own values; 0 is the client's value."""

    rate: int = 0
    pitch: int = 0
    range: int = 0
    volume: int = 0


@dataclass(frozen=True)
class Text:
    text: str
    language: str | None = None
    by: Offsets = Offsets()
    characters: bool = False


@dataclass(frozen=True)
class Mark:
    number: int


@dataclass(frozen=True)
class Break:
    milliseconds: int


@dataclass(frozen=True)
class Phonemes:
    phonemes: str
    text: str


Part = Text | Mark | Break | Phonemes


@dataclass(frozen=True)
class Speak:
    utterance: int
    parts: tuple[Part, ...]
    language: str | None = None
    voice: str | None = None
    by: Offsets = Offsets()
    punctuation: str | None = None
    capitals: str | None = None
    kind: str | None = None


@dataclass(frozen=True)
class Cancel:
    pass


@dataclass(frozen=True)
class Pause:
    on: bool


@dataclass(frozen=True)
class Ping:
    pass


@dataclass(frozen=True)
class Tone:
    hertz: int
    milliseconds: int
    left: int
    right: int


@dataclass(frozen=True)
class Sound:
    name: str


HostMessage = Speak | Cancel | Pause | Ping | Tone | Sound

_Object = dict[str, object]


def is_language(value: str) -> bool:
    return _LANGUAGE.fullmatch(value) is not None


def has_control_characters(text: str, allowed: str = "") -> bool:
    return any(unicodedata.category(char) == "Cc" and char not in allowed for char in text)


def _fields(obj: _Object, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> None:
    names = set(obj)
    if not set(required) <= names or not names <= {*required, *optional}:
        raise ProtocolError("missing or unknown field")


def _integer(value: object, low: int, high: int) -> int:
    # A truth value is an int in Python, but not in the protocol.
    if type(value) is not int or not low <= value <= high:
        raise ProtocolError("invalid number")
    return value


def _boolean(value: object) -> bool:
    if type(value) is not bool:
        raise ProtocolError("invalid truth value")
    return value


def _choice(value: object, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ProtocolError("invalid choice")
    return value


def _printable(value: object, limit: int) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= limit or not value.isprintable():
        raise ProtocolError("invalid name")
    return value


def _language(value: object) -> str:
    if not isinstance(value, str) or not is_language(value):
        raise ProtocolError("invalid language")
    return value


def _list(value: object, limit: int) -> list[object]:
    if not isinstance(value, list) or len(value) > limit:
        raise ProtocolError("invalid list")
    return value


def _object(value: object) -> _Object:
    if not isinstance(value, dict):
        raise ProtocolError("expected object")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str) or has_control_characters(value, "\t\n"):
        raise ProtocolError("invalid text")
    return value


def _size(text: str) -> int:
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        # JSON can name half of a surrogate pair.
        raise ProtocolError("invalid text") from None


def _offsets(value: object) -> Offsets:
    fields = _object(value)
    _fields(fields, (), ("rate", "pitch", "range", "volume"))
    return Offsets(**{name: _integer(number, -100, 100) for name, number in fields.items()})


def parse_client_message(obj: _Object) -> ClientMessage:
    match obj.get("type"):
        case "output":
            return _parse_output(obj)
        case "progress":
            _fields(obj, ("type", "utterance", "mark"))
            return Progress(
                _integer(obj["utterance"], 1, MAX_UTTERANCE), _integer(obj["mark"], 1, MAX_UTTERANCE)
            )
        case "done":
            _fields(obj, ("type", "utterance", "reason"))
            reason = _choice(obj["reason"], ("end", "cancelled"))
            return Done(_integer(obj["utterance"], 1, MAX_UTTERANCE), reason == "cancelled")
        case "pong":
            _fields(obj, ("type",))
            return Pong()
    raise ProtocolError("unknown message")


def _parse_output(obj: _Object) -> Output:
    _fields(obj, ("type", "languages", "voices", "features"))
    languages = tuple(_language(item) for item in _list(obj["languages"], MAX_LANGUAGES))
    spoken = {primary(language) for language in languages}
    voices: list[Voice] = []
    for item in _list(obj["voices"], MAX_VOICES):
        fields = _object(item)
        _fields(fields, ("id", "name", "lang"))
        voice = Voice(
            _printable(fields["id"], MAX_VOICE_ID),
            _printable(fields["name"], MAX_VOICE_NAME),
            _language(fields["lang"]),
        )
        if primary(voice.language) not in spoken:
            raise ProtocolError("voice of an unnamed language")
        voices.append(voice)
    if len({voice.identifier for voice in voices}) != len(voices):
        raise ProtocolError("ambiguous voice identifier")
    features = [_printable(item, 32) for item in _list(obj["features"], MAX_FEATURES)]
    return Output(languages, tuple(voices), frozenset(features) & FEATURES)


def parse_host_message(obj: _Object) -> HostMessage:
    match obj.get("type"):
        case "speak":
            return _parse_speak(obj)
        case "cancel":
            _fields(obj, ("type",))
            return Cancel()
        case "pause":
            _fields(obj, ("type", "on"))
            return Pause(_boolean(obj["on"]))
        case "ping":
            _fields(obj, ("type",))
            return Ping()
        case "tone":
            _fields(obj, ("type", "hz", "ms", "left", "right"))
            return Tone(
                _integer(obj["hz"], 20, 20000),
                _integer(obj["ms"], 1, 2000),
                _integer(obj["left"], 0, 100),
                _integer(obj["right"], 0, 100),
            )
        case "sound":
            _fields(obj, ("type", "name"))
            name = obj["name"]
            if not isinstance(name, str) or not _SOUND.fullmatch(name):
                raise ProtocolError("invalid sound name")
            return Sound(name)
    raise ProtocolError("unknown message")


def _parse_part(obj: _Object) -> Part:
    if "mark" in obj:
        _fields(obj, ("mark",))
        return Mark(_integer(obj["mark"], 1, MAX_UTTERANCE))
    if "break" in obj:
        _fields(obj, ("break",))
        return Break(_integer(obj["break"], 0, MAX_BREAK_MS))
    if "phonemes" in obj:
        _fields(obj, ("phonemes", "text"))
        return Phonemes(_printable(obj["phonemes"], MAX_PHONEMES), _text(obj["text"]))
    _fields(obj, ("text",), ("lang", "by", "characters"))
    return Text(
        _text(obj["text"]),
        _language(obj["lang"]) if "lang" in obj else None,
        _offsets(obj["by"]) if "by" in obj else Offsets(),
        _boolean(obj["characters"]) if "characters" in obj else False,
    )


def _parse_speak(obj: _Object) -> Speak:
    _fields(
        obj,
        ("type", "utterance", "parts"),
        ("lang", "voice", "by", "punctuation", "capitals", "kind"),
    )
    message = Speak(
        utterance=_integer(obj["utterance"], 1, MAX_UTTERANCE),
        parts=tuple(_parse_part(_object(item)) for item in _list(obj["parts"], MAX_PARTS)),
        language=_language(obj["lang"]) if "lang" in obj else None,
        voice=_printable(obj["voice"], MAX_VOICE_ID) if "voice" in obj else None,
        by=_offsets(obj["by"]) if "by" in obj else Offsets(),
        punctuation=_choice(obj["punctuation"], PUNCTUATION) if "punctuation" in obj else None,
        capitals=_choice(obj["capitals"], CAPITALS) if "capitals" in obj else None,
        kind=_choice(obj["kind"], KINDS) if "kind" in obj else None,
    )
    if not message.parts:
        raise ProtocolError("empty utterance")
    texts = [part.text for part in message.parts if isinstance(part, (Text, Phonemes))]
    if sum(_size(text) for text in texts) > MAX_TEXT:
        raise ProtocolError("too much text")
    if sum(part.milliseconds for part in message.parts if isinstance(part, Break)) > MAX_BREAK_MS:
        raise ProtocolError("breaks too long")
    last = 0
    for part in message.parts:
        if isinstance(part, Mark):
            if part.number <= last:
                raise ProtocolError("marks must ascend")
            last = part.number
    if message.kind is not None:
        if len(message.parts) != 1 or not isinstance(message.parts[0], Text):
            raise ProtocolError("character or key needs exactly one text")
        if not is_kind_text(message.parts[0].text):
            raise ProtocolError("invalid character or key")
    return message


def is_kind_text(text: str) -> bool:
    """Whether the text can be sent as a character or key: it becomes part of a command line."""
    return 0 < len(text) <= MAX_KIND_TEXT and not has_control_characters(text)


def _offset_fields(by: Offsets) -> _Object:
    values = {"rate": by.rate, "pitch": by.pitch, "range": by.range, "volume": by.volume}
    return {name: value for name, value in values.items() if value}


def _part_fields(part: Part) -> _Object:
    match part:
        case Mark(number):
            return {"mark": number}
        case Break(milliseconds):
            return {"break": milliseconds}
        case Phonemes(phonemes, text):
            return {"phonemes": phonemes, "text": text}
        case Text(text, language, by, characters):
            fields: _Object = {"text": text}
            if language is not None:
                fields["lang"] = language
            if by != Offsets():
                fields["by"] = _offset_fields(by)
            if characters:
                fields["characters"] = True
            return fields


def encode_message(message: ClientMessage | HostMessage) -> bytes:
    """One line; what has its default is left out."""
    match message:
        case Output(languages, voices, features):
            return encode(
                "output",
                languages=list(languages),
                voices=[{"id": v.identifier, "name": v.name, "lang": v.language} for v in voices],
                features=sorted(features),
            )
        case Progress(utterance, mark):
            return encode("progress", utterance=utterance, mark=mark)
        case Done(utterance, cancelled):
            reason = "cancelled" if cancelled else "end"
            return encode("done", utterance=utterance, reason=reason)
        case Pong():
            return encode("pong")
        case Speak():
            fields: _Object = {"utterance": message.utterance}
            for name, value in (
                ("lang", message.language),
                ("voice", message.voice),
                ("punctuation", message.punctuation),
                ("capitals", message.capitals),
                ("kind", message.kind),
            ):
                if value is not None:
                    fields[name] = value
            if message.by != Offsets():
                fields["by"] = _offset_fields(message.by)
            return encode("speak", **fields, parts=[_part_fields(part) for part in message.parts])
        case Cancel():
            return encode("cancel")
        case Pause(on):
            return encode("pause", on=on)
        case Ping():
            return encode("ping")
        case Tone(hertz, milliseconds, left, right):
            return encode("tone", hz=hertz, ms=milliseconds, left=left, right=right)
        case Sound(name):
            return encode("sound", name=name)
