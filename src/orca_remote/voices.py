"""Decode the existing rdAccess VoiceInfo JSON schema without instantiating objects."""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass

from .wire import ProtocolError


@dataclass(frozen=True)
class Voice:
    identifier: str
    name: str
    language: str | None


def _field(value: object, limit: int) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ProtocolError("invalid voice field")
    if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value):
        raise ProtocolError("control character in voice field")
    return value


def decode_voices(value: object) -> tuple[Voice, ...]:
    """Accept only bounded VoiceInfo records from availableVoices.

    An empty mapping is valid: rdAccess uses it when remote settings are disabled.
    Display names need not be unique; the mapping key and VoiceInfo.id must agree.
    """
    if not isinstance(value, dict) or len(value) > 1024:
        raise ProtocolError("invalid voice catalog")
    voices: list[Voice] = []
    for identifier, record in value.items():
        identifier = _field(identifier, 512)
        if not isinstance(record, list) or len(record) != 2 or record[0] != "VoiceInfo":
            raise ProtocolError("invalid voice record")
        fields = record[1]
        if not isinstance(fields, dict) or fields.get("id") != identifier:
            raise ProtocolError("voice identifier mismatch")
        name = _field(fields.get("displayName"), 256)
        language = fields.get("language")
        if language is not None:
            language = _field(language, 64)
        voices.append(Voice(identifier, name, language))
    return tuple(voices)


def voice_labels(voices: tuple[Voice, ...]) -> tuple[str, ...]:
    """Readable SSIP names; qualify only real collisions or reserved default names."""
    bases = [voice.name[:180] for voice in voices]
    counts = Counter(bases)
    qualified = []
    for voice, base in zip(voices, bases, strict=True):
        if counts[base] > 1:
            base = f"{base} ({voice.language or 'none'})"
        qualified.append(base)
    counts = Counter(qualified)
    labels = []
    for voice, label in zip(voices, qualified, strict=True):
        if counts[label] > 1 or label in ("NVDA", "NULL"):
            token = hashlib.sha256(voice.identifier.encode("utf-8")).hexdigest()[:20]
            label = f"{voice.name[:180]} [{token}]"
        labels.append(label)
    if len(set(labels)) != len(labels):
        raise ProtocolError("ambiguous voice labels")
    return tuple(labels)


def voice_label(voice: Voice, catalog: tuple[Voice, ...] | None = None) -> str:
    voices = catalog if catalog is not None else (voice,)
    return voice_labels(voices)[voices.index(voice)]


def find_voice(voices: tuple[Voice, ...], label: str) -> Voice:
    matches = []
    for voice, name in zip(voices, voice_labels(voices), strict=True):
        # Preserve old preview names, but never let an alias shadow another voice.
        token = hashlib.sha256(voice.identifier.encode("utf-8")).hexdigest()[:20]
        legacy = f"{voice.name[:180]} [{token}]"
        if label in (name, legacy):
            matches.append(voice)
    if len(matches) != 1:
        raise ProtocolError("unknown or ambiguous synthesis voice")
    return matches[0]


def list_response(voices: tuple[Voice, ...] | None, command: str) -> str:
    """Speech Dispatcher 0.12 LIST VOICES [language [variant]] response."""
    fields = command.split()
    if fields[:2] != ["LIST", "VOICES"] or not 2 <= len(fields) <= 4:
        return "300 UNKNOWN COMMAND"
    language = fields[2].replace("_", "-").casefold() if len(fields) >= 3 else None
    variant = fields[3].casefold() if len(fields) == 4 else None
    entries = (
        [
            (label, (v.language or "none").replace("_", "-"), "none")
            for v, label in zip(voices, voice_labels(voices), strict=True)
        ]
        if voices
        else [("NVDA", "none", "default")]
    )
    rows = []
    for name, lang, var in entries:
        normalized = lang.casefold()
        if language is not None and language not in (normalized, normalized.split("-", 1)[0]):
            continue
        if variant is not None and variant != var.casefold():
            continue
        rows.append(f"200-{name}\t{lang}\t{var}")
    return "\n".join([*rows, "200 OK VOICE LIST SENT"]) if rows else "304 CANT LIST VOICES"
