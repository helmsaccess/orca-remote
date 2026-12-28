"""The client's voices in the list Speech Dispatcher and Orca show."""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass

from .speech_messages import Output, Voice
from .speech_rules import languages_match, locale_language


@dataclass(frozen=True)
class Entry:
    """A line of the list; without a voice it stands for the client's own choice."""

    label: str
    language: str
    voice: Voice | None = None


def default_label() -> str:
    """The name of the client's own choice, in the language of this computer."""
    return "Standardstimme" if locale_language() == "de" else "Default voice"


def voice_labels(voices: tuple[Voice, ...]) -> tuple[str, ...]:
    """Readable SSIP names; qualify only real collisions or reserved names."""
    bases = [voice.name[:180] for voice in voices]
    counts = Counter(bases)
    qualified = [
        f"{base} ({voice.language})" if counts[base] > 1 else base
        for voice, base in zip(voices, bases, strict=True)
    ]
    counts = Counter(qualified)
    labels = []
    for voice, label in zip(voices, qualified, strict=True):
        if counts[label] > 1 or label in (default_label(), "NULL"):
            token = hashlib.sha256(voice.identifier.encode("utf-8")).hexdigest()[:20]
            label = f"{voice.name[:180]} [{token}]"
        labels.append(label)
    return tuple(labels)


def entries(output: Output | None) -> list[Entry]:
    """For each language first the client's own choice, then its voices.

    Orca takes the first voice of a language when it switches to it by itself.
    """
    default = default_label()
    if output is None or not output.languages:
        return [Entry(default, locale_language())]
    labels = dict(zip(output.voices, voice_labels(output.voices), strict=True))
    languages = dict.fromkeys((*output.languages, *(voice.language for voice in output.voices)))
    result = []
    for language in languages:
        result.append(Entry(default, language))
        result.extend(
            Entry(label, language, voice)
            for voice, label in labels.items()
            if voice.language == language
        )
    return result


def find_voice(output: Output, label: str, language: str | None) -> Voice | None:
    """The voice of this label if it speaks the language; None means the client's own choice.

    Speech Dispatcher keeps a voice name when only the language changes, and a
    profile can hold the name of a voice of another synthesizer or client.
    """
    if language is None:
        return None
    for voice, name in zip(output.voices, voice_labels(output.voices), strict=True):
        if name == label:
            return voice if languages_match(voice.language, language) else None
    return None


def list_response(output: Output | None, command: str) -> str:
    """Speech Dispatcher 0.12 LIST VOICES [language [variant]] response."""
    fields = command.split()
    if fields[:2] != ["LIST", "VOICES"] or not 2 <= len(fields) <= 4:
        return "300 UNKNOWN COMMAND"
    language = fields[2].replace("_", "-").casefold() if len(fields) >= 3 else None
    variant = fields[3].casefold() if len(fields) == 4 else None
    rows = []
    for entry in entries(output):
        code = entry.language.casefold()
        if language is not None and language not in (code, code.split("-", 1)[0]):
            continue
        if variant is not None and variant != "none":
            continue
        rows.append(f"200-{entry.label}\t{entry.language}\tnone")
    return "\n".join([*rows, "200 OK VOICE LIST SENT"]) if rows else "304 CANT LIST VOICES"
