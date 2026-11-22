from __future__ import annotations

import hashlib
import unittest

from orca_remote.protocol import Decoder, Message, ProtocolError, encode
from orca_remote.voices import Voice, decode_voices, find_voice, list_response, voice_label


class VoiceCatalogTests(unittest.TestCase):
    def catalog(self, **changes: object) -> dict[str, object]:
        fields: dict[str, object] = {
            "id": "registry\\voice",
            "displayName": "Anna",
            "language": "de_DE",
        }
        fields.update(changes)
        return {"registry\\voice": ["VoiceInfo", fields]}

    def test_existing_rdaccess_wire_format(self) -> None:
        self.assertEqual(
            [Message("voices", (Voice("registry\\voice", "Anna", "de_DE"),))],
            Decoder().feed(
                encode("attribute_value", attribute="availableVoices", value=self.catalog())
            ),
        )

    def test_remote_settings_disabled_is_empty(self) -> None:
        self.assertEqual((), decode_voices({}))

    def test_unknown_language_is_not_fabricated(self) -> None:
        self.assertIsNone(decode_voices(self.catalog(language=None))[0].language)

    def test_invalid_catalogs_rejected(self) -> None:
        for value in (
            None,
            [],
            {"a": ["ArbitraryClass", {}]},
            self.catalog(id="other"),
            self.catalog(displayName="injected\n200 OK"),
            self.catalog(language=3),
            self.catalog(displayName="x" * 257),
            {str(n): [] for n in range(1025)},
        ):
            with self.subTest(value=type(value).__name__), self.assertRaises(ProtocolError):
                decode_voices(value)


class VoiceSelectionTests(unittest.TestCase):
    def test_duplicate_display_names_map_to_distinct_identifiers(self) -> None:
        voices = (Voice("first", "Anna", "de"), Voice("second", "Anna", "de"))
        self.assertNotEqual(voice_label(voices[0], voices), voice_label(voices[1], voices))
        for voice in voices:
            self.assertEqual(voice, find_voice(voices, voice_label(voice, voices)))

    def test_unique_names_have_no_technical_suffix(self) -> None:
        voice = Voice("registry-id", "English (America)", "en-us")
        self.assertEqual("English (America)", voice_label(voice))

    def test_language_disambiguates_names_when_possible(self) -> None:
        voices = (Voice("one", "Anna", "de"), Voice("two", "Anna", "en"))
        self.assertEqual("Anna (de)", voice_label(voices[0], voices))
        self.assertEqual("Anna (en)", voice_label(voices[1], voices))

    def test_reserved_default_names_do_not_shadow_real_voices(self) -> None:
        for name in ("NVDA", "NULL"):
            voice = Voice("real-voice", name, "de")
            self.assertNotEqual(name, voice_label(voice))
            self.assertEqual(voice, find_voice((voice,), voice_label(voice)))

    def test_preview_alias_remains_usable_but_cannot_shadow_another_voice(self) -> None:
        voice = Voice("first", "Anna", "de")
        token = hashlib.sha256(b"first").hexdigest()[:20]
        legacy = f"Anna [{token}]"
        self.assertEqual(voice, find_voice((voice,), legacy))
        other = Voice("other", legacy, "de")
        with self.assertRaises(ProtocolError):
            find_voice((voice, other), legacy)

    def test_ssip_label_fits_setting_limit_for_long_unicode_name(self) -> None:
        voice = Voice("id" * 256, "ä" * 256, None)
        self.assertLessEqual(len(voice_label(voice)), 256)
        self.assertEqual(voice, find_voice((voice,), voice_label(voice)))

    def test_stale_or_ambiguous_selection_is_rejected(self) -> None:
        voice = Voice("id", "Anna", "de")
        for catalog in ((), (voice, voice)):
            with self.assertRaises(ProtocolError):
                find_voice(catalog, voice_label(voice))


class VoiceListFilterTests(unittest.TestCase):
    def test_language_filter_matches_region_and_normalizes_nvda_locale(self) -> None:
        voices = (Voice("a", "Anna", "de_DE"), Voice("b", "Anne", "en-US"))
        result = list_response(voices, "LIST VOICES DE")
        self.assertIn(voice_label(voices[0]) + "\tde-DE\tnone", result)
        self.assertNotIn(voice_label(voices[1]), result)
        self.assertEqual(result, list_response(voices, "LIST VOICES de_DE none"))

    def test_missing_locale_or_variant_reports_no_matching_voices(self) -> None:
        voices = (Voice("a", "Anna", "de-DE"),)
        for command in ("LIST VOICES de-AT", "LIST VOICES de female", "LIST VOICES en"):
            self.assertEqual("304 CANT LIST VOICES", list_response(voices, command))

    def test_fallback_does_not_claim_a_language(self) -> None:
        self.assertIn("NVDA\tnone\tdefault", list_response(None, "LIST VOICES"))
        self.assertEqual("304 CANT LIST VOICES", list_response(None, "LIST VOICES de"))

    def test_malformed_commands_are_not_voice_queries(self) -> None:
        for command in ("LIST VOICESbogus", "LIST VOICES en none extra"):
            self.assertEqual("300 UNKNOWN COMMAND", list_response((), command))
