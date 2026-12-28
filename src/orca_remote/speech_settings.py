"""Speech settings of the local screen reader for the speech of a remote session.

The Orca that hosts a session speaks through Speech Dispatcher with the output
module and voice sets of its active profile.  Remote speech is to sound the
same, so the session extension writes those settings to a file in the private
runtime directory whenever they change, and the client role reads the file
before it speaks.  Values are in the scale of the protocol, 0 to 100.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .speech_rules import percent, ssip_value

SPEECH_FILE = "speech.json"
SPEECH_DISPATCHER = "Speech Dispatcher"
# Orca Remote's own output module sends speech to another computer; a screen
# reader that is itself controlled through it has no local voice to offer.
REMOTE_MODULE = "orca-remote"
MAX_NAME = 255
MAX_FILE = 65536


@dataclass(frozen=True)
class VoiceSet:
    """A voice with its values; without a name, the synthesizer's own choice for the language."""

    language: str | None = None
    voice: str | None = None
    rate: int = 50
    pitch: int = 50
    range: int = 50
    volume: int = 100


@dataclass(frozen=True)
class SpeechSettings:
    """``sets`` are the voice sets by their language, ``chosen`` names the one the user
    selected by hand for all text.  Without a module, Speech Dispatcher's default speaks.
    """

    module: str | None = None
    primary: VoiceSet = VoiceSet()
    sets: Mapping[str, VoiceSet] = field(default_factory=dict)
    chosen: str | None = None


@dataclass(frozen=True)
class SpeechOptions:
    """Values given on the command line, which replace those of the settings."""

    module: str | None = None
    voice: str | None = None
    rate: int | None = None
    pitch: int | None = None
    volume: int | None = None

    def over(self, settings: SpeechSettings) -> SpeechSettings:
        # A voice belongs to its module.
        other_module = self.module is not None and self.module != settings.module

        def changed(voice: VoiceSet) -> VoiceSet:
            return replace(
                voice,
                voice=None if other_module else voice.voice,
                rate=voice.rate if self.rate is None else self.rate,
                pitch=voice.pitch if self.pitch is None else self.pitch,
                volume=voice.volume if self.volume is None else self.volume,
            )

        primary = changed(settings.primary)
        if self.voice is not None:
            primary = replace(primary, voice=self.voice)
        return replace(
            settings,
            module=self.module or settings.module,
            primary=primary,
            sets={name: changed(voice) for name, voice in settings.sets.items()},
        )


def _name(value: object) -> str | None:
    """A module or voice name that is safe in an SSIP command line, or None."""
    if not isinstance(value, str) or not 0 < len(value) <= MAX_NAME:
        return None
    return value if value.isprintable() else None


def voice_from_orca(voice: Mapping[str, object], base: VoiceSet, named: bool) -> VoiceSet:
    """The voice of an Orca ``ACSS`` mapping; what it does not set comes from ``base``."""

    def value(key: str, top: int, other: int) -> int:
        number = voice.get(key)
        return percent(ssip_value(number, top)) if isinstance(number, (int, float)) else other

    family = voice.get("family")
    if not isinstance(family, Mapping):
        family = {}
    language, dialect = _name(family.get("lang")), _name(family.get("dialect"))
    if language and dialect and "-" not in language:
        language += "-" + dialect
    return VoiceSet(
        language=language or base.language,
        voice=_name(family.get("name")) if named else None,
        rate=value("rate", 100, base.rate),
        pitch=value("average-pitch", 10, base.pitch),
        range=value("pitch-range", 10, base.range),
        volume=value("gain", 10, base.volume),
    )


def module_from_orca(server: object, synthesizer: object) -> str | None:
    """The output module of Orca's speech server and synthesizer, if it speaks locally."""
    module = _name(synthesizer) if server == SPEECH_DISPATCHER else None
    return None if module == REMOTE_MODULE else module


def write_settings(path: Path, settings: SpeechSettings) -> None:
    """Replaces the file atomically, so the client never reads half of it."""
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(asdict(settings), handle)
    os.replace(temporary, path)


def _object(value: object, names: set[str] | None = None) -> dict[str, object]:
    if not isinstance(value, dict) or (names is not None and set(value) != names):
        raise ValueError("unexpected fields")
    return value


def _optional_name(value: object) -> str | None:
    if value is not None and _name(value) is None:
        raise ValueError("invalid name")
    return _name(value)


def _voice(value: object) -> VoiceSet:
    data = _object(value, {"language", "voice", "rate", "pitch", "range", "volume"})

    def level(name: str) -> int:
        number = data[name]
        if type(number) is not int or not 0 <= number <= 100:
            raise ValueError("invalid value")
        return number

    return VoiceSet(
        _optional_name(data["language"]),
        _optional_name(data["voice"]),
        level("rate"),
        level("pitch"),
        level("range"),
        level("volume"),
    )


def parse_settings(text: str) -> SpeechSettings | None:
    """The settings of a file's content; None if it is not such a file."""
    try:
        data = _object(json.loads(text), {"module", "primary", "sets", "chosen"})
        return SpeechSettings(
            _optional_name(data["module"]),
            _voice(data["primary"]),
            {name: _voice(voice) for name, voice in _object(data["sets"]).items()},
            _optional_name(data["chosen"]),
        )
    except ValueError:
        return None


class SettingsFile:
    """The settings in a file, read again only after the file was replaced."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._stamp: tuple[int, int, int] | None = None
        self._settings: SpeechSettings | None = None

    def current(self) -> SpeechSettings | None:
        """The file's settings; None without a usable file of this user."""
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            self._stamp = self._settings = None
            return None
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
            if stamp != self._stamp:
                self._stamp = stamp
                usable = (
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == os.getuid()
                    and not info.st_mode & 0o077
                )
                data = handle.read(MAX_FILE + 1) if usable else b""
                try:
                    text = data.decode("utf-8") if 0 < len(data) <= MAX_FILE else ""
                except UnicodeDecodeError:
                    text = ""
                self._settings = parse_settings(text)
        return self._settings
