"""How the client role speaks a request: voice, values and groups (docs/protokoll.md).

Everything here is computed from the request, the voices of the local
synthesizer and the local screen reader's settings; nothing is sent.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cached_property
from xml.sax.saxutils import escape

from .speech_messages import (
    MAX_LANGUAGES,
    MAX_VOICE_NAME,
    MAX_VOICES,
    Break,
    Mark,
    Offsets,
    Output,
    Part,
    Phonemes,
    Speak,
    Text,
    Voice,
    is_language,
)
from .speech_rules import find_language, heard, languages_match, primary
from .speech_settings import SpeechSettings, VoiceSet

# Speech Dispatcher has neither phonemes nor tones nor sounds.
FEATURES = frozenset(
    ("rate", "pitch", "range", "volume", "characters", "break", "capitals")
)


@dataclass(frozen=True)
class Catalog:
    """The voices of one output module as Speech Dispatcher lists them:
    name, language, variant.
    """

    listed: tuple[tuple[str, str | None, str | None], ...] = ()

    @cached_property
    def names(self) -> frozenset[str]:
        return frozenset(name for name, _language, _variant in self.listed)

    @cached_property
    def voices(self) -> dict[str, tuple[str, str | None]]:
        """Language and variant of the voices that name a language."""
        result: dict[str, tuple[str, str | None]] = {}
        for name, language, variant in self.listed:
            code = (language or "").replace("_", "-")
            if is_language(code) and code.casefold() != "none":
                result.setdefault(name, (code, variant))
        return result

    @cached_property
    def languages(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(language for language, _variant in self.voices.values()))


def describe(catalog: Catalog, language: str) -> Output:
    """The ``output`` message; ``language`` is the one of the global voice."""
    first = find_language(language, catalog.languages)
    languages = tuple(dict.fromkeys(([first] if first else []) + list(catalog.languages)))
    offered = [
        (Voice(name, name, code), variant)
        for name, (code, variant) in catalog.voices.items()
        if name.isprintable() and 0 < len(name) <= MAX_VOICE_NAME
    ]
    if len(offered) > MAX_VOICES:
        # Mostly sound variants of the same voices, as espeak-ng lists them.
        offered = [entry for entry in offered if entry[1] in (None, "none")]
    voices = tuple(voice for voice, _variant in offered[:MAX_VOICES])
    return Output(languages[:MAX_LANGUAGES], voices, FEATURES)


@dataclass(frozen=True)
class Setting:
    """What Speech Dispatcher is set to for one message; values from 0 to 100."""

    module: str | None
    language: str
    voice: str | None
    rate: int
    pitch: int
    range: int
    volume: int
    punctuation: str = "none"
    capitals: str = "none"


@dataclass(frozen=True)
class Group:
    """One message for Speech Dispatcher: SSML, or the plain text of a character or key."""

    setting: Setting
    text: str
    marks: tuple[int, ...] = ()
    kind: str | None = None


@dataclass(frozen=True)
class _Choice:
    language: str
    voice: str | None
    values: VoiceSet


class Planner:
    """``language`` is the one of the global voice if the settings do not name it."""

    def __init__(self, settings: SpeechSettings, catalog: Catalog, language: str) -> None:
        self.settings = settings
        self.catalog = catalog
        self.language = settings.primary.language or language

    def plan(self, message: Speak, after: int = 0) -> list[Group]:
        """The groups for the parts after the mark ``after``; none if nothing is audible.

        Neighbouring texts with the same result share a group.  Marks and
        breaks belong to the group before them, at the start to the first.
        """
        groups: list[tuple[Setting, list[Part]]] = []
        leading: list[Part] = []
        for part in _parts_after(message.parts, after):
            if isinstance(part, (Mark, Break)) or not (part.text.strip() or message.kind):
                (groups[-1][1] if groups else leading).append(part)
                continue
            setting = self._setting(message, part)
            if groups and groups[-1][0] == setting:
                groups[-1][1].append(part)
            else:
                groups.append((setting, [*leading, part]))
                leading = []
        return [_group(setting, parts, message.kind) for setting, parts in groups]

    def explain(self, message: Speak) -> str:
        """For the log: how each text is spoken and what was replaced, without the text."""
        entries: list[str] = []
        for part in message.parts:
            if isinstance(part, (Mark, Break)):
                continue
            language, by = _wishes(message, part)
            choice, used = self._choose(language, message.voice), self._setting(message, part)
            values = ", ".join(
                f"{name} {getattr(choice.values, name)}"
                f"{getattr(message.by, name) + getattr(by, name):+d}={getattr(used, name)}"
                for name in ("rate", "pitch", "range", "volume")
            )
            entry = f"lang {language}: {used.language}, voice {used.voice or 'default'}, {values}"
            if message.voice is not None and message.voice != used.voice:
                entry += f", voice {message.voice} not used"
            if entry not in entries:
                entries.append(entry)
        return "; ".join(entries) or "no text"

    def _setting(self, message: Speak, part: Text | Phonemes) -> Setting:
        language, by = _wishes(message, part)
        choice = self._choose(language, message.voice)
        values, offset = choice.values, message.by
        return Setting(
            module=self.settings.module,
            language=choice.language,
            voice=choice.voice,
            rate=heard(values.rate, offset.rate, by.rate),
            pitch=heard(values.pitch, offset.pitch, by.pitch),
            range=heard(values.range, offset.range, by.range),
            volume=heard(values.volume, offset.volume, by.volume),
            punctuation=message.punctuation or "none",
            capitals=message.capitals or "none",
        )

    def _choose(self, language: str | None, wanted: str | None) -> _Choice:
        chosen = self.settings.sets.get(self.settings.chosen or "")
        own = chosen or self._set_for(language)
        values = own or self.settings.primary
        spoken = find_language(language, self.catalog.languages) if language else None
        if wanted is not None and language is not None and wanted in self.catalog.voices:
            code = self.catalog.voices[wanted][0]
            if languages_match(code, language):
                return _Choice(code, wanted, values)
        if own is not None:
            if own.voice in self.catalog.names:
                return self._named(own, language, values)
            # Orca shows the synthesizer's own choice under a name no module knows.
            known = find_language(own.language or language or "", self.catalog.languages)
            if known is not None:
                return _Choice(known, None, values)
        if language is not None and spoken is not None and not self._primary_speaks(language):
            return _Choice(spoken, None, values)
        return self._primary(values)

    def _set_for(self, language: str | None) -> VoiceSet | None:
        if language is None:
            return None
        sets = self.settings.sets
        same = [name for name in sets if languages_match(name, language)]
        for name in (language.casefold(), primary(language), *same):
            if name in sets:
                return sets[name]
        return None

    def _primary_speaks(self, language: str) -> bool:
        voice = self.settings.primary.voice
        if voice in self.catalog.names:
            return languages_match(self._voice_language(voice) or self.language, language)
        # Without a name, a region of the text that the synthesizer has comes first.
        return languages_match(self.language, language) and (
            "-" not in language
            or language.casefold() not in (code.casefold() for code in self.catalog.languages)
        )

    def _primary(self, values: VoiceSet) -> _Choice:
        if self.settings.primary.voice in self.catalog.names:
            return self._named(self.settings.primary, None, values)
        code = find_language(self.language, self.catalog.languages) or self.language
        return _Choice(code, None, values)

    def _named(self, voice: VoiceSet, language: str | None, values: VoiceSet) -> _Choice:
        code = self._voice_language(voice.voice) or voice.language or language or self.language
        return _Choice(code, voice.voice, values)

    def _voice_language(self, voice: str | None) -> str | None:
        return self.catalog.voices.get(voice or "", (None, None))[0]


def _wishes(message: Speak, part: Text | Phonemes) -> tuple[str | None, Offsets]:
    if isinstance(part, Text):
        return part.language or message.language, part.by
    return message.language, Offsets()


def _parts_after(parts: Sequence[Part], mark: int) -> Iterable[Part]:
    for position, part in enumerate(parts):
        if isinstance(part, Mark) and part.number == mark:
            return parts[position + 1 :]
    return parts


def _group(setting: Setting, parts: Sequence[Part], kind: str | None) -> Group:
    if kind is not None:
        return Group(setting, "".join(p.text for p in parts if isinstance(p, Text)), kind=kind)
    ssml = []
    for part in parts:
        match part:
            case Mark(number):
                ssml.append(f'<mark name="{number}"/>')
            case Break(milliseconds):
                ssml.append(f'<break time="{milliseconds}ms"/>')
            case Text(text, characters=True) if text.strip():
                ssml.append(f'<say-as interpret-as="characters">{escape(text)}</say-as>')
            case Text(text) | Phonemes(_, text):
                ssml.append(escape(text))
    marks = tuple(part.number for part in parts if isinstance(part, Mark))
    return Group(setting, "<speak>" + "".join(ssml) + "</speak>", marks)
