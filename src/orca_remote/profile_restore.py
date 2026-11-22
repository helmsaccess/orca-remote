"""Restore only Orca profiles still selecting our removed speech module."""

from __future__ import annotations

import importlib
import re
import subprocess
from collections.abc import Callable
from typing import Protocol, cast


class Variant(Protocol):
    def unpack(self) -> object: ...


class Settings(Protocol):
    def get_user_value(self, key: str) -> Variant | None: ...
    def get_string(self, key: str) -> str: ...
    def set_string(self, key: str, value: str) -> bool: ...


class SettingsFactory(Protocol):
    def new_with_path(self, schema: str, path: str) -> Settings: ...
    def sync(self) -> None: ...


class GioModule(Protocol):
    Settings: SettingsFactory


def restore_profiles(
    profiles: list[str],
    factory: SettingsFactory,
) -> Callable[[], None]:
    changed: list[tuple[Settings, str]] = []

    def rollback() -> None:
        for settings, fallback in reversed(changed):
            if settings.get_string("synthesizer") == fallback and not settings.set_string(
                "synthesizer", "orca-remote"
            ):
                raise RuntimeError("Orca-Profil konnte nicht zurückgesetzt werden")
        factory.sync()

    try:
        if len(profiles) > 1024:
            raise ValueError("Zu viele Orca-Profile")
        for profile in profiles:
            if not re.fullmatch(r"[a-z0-9_-]{1,128}", profile):
                raise ValueError("Ungültiger Orca-Profilname")
            root = f"/org/gnome/orca/{profile}/"
            speech = factory.new_with_path("org.gnome.Orca.Speech", root + "speech/")
            if speech.get_string("synthesizer") != "orca-remote":
                continue
            extension = factory.new_with_path(
                "org.gnome.Orca.Extensions", root + "extensions/orca-remote-control/"
            )
            stored = extension.get_user_value("settings")
            values = stored.unpack() if stored is not None else None
            if not isinstance(values, dict):
                raise RuntimeError("Lokale Rückfallstimme im Orca-Profil fehlt")  # noqa: TRY004 - invalid stored configuration
            fallback = values.get("fallback")
            if (
                not isinstance(fallback, str)
                or fallback == "orca-remote"
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", fallback)
            ):
                raise ValueError("Ungültige lokale Rückfallstimme")
            if not speech.set_string("synthesizer", fallback):
                raise RuntimeError("Orca-Profil ist nicht beschreibbar")
            changed.append((speech, fallback))
        factory.sync()
    except BaseException:
        rollback()
        raise
    return rollback


def restore_user_profiles() -> Callable[[], None]:
    result = subprocess.run(
        ["dconf", "list", "/org/gnome/orca/"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if len(result.stdout) > 65536:
        raise ValueError("Orca-Profilliste zu groß")
    profiles = [entry[:-1] for entry in result.stdout.splitlines() if entry.endswith("/")]
    gio = cast(GioModule, importlib.import_module("gi.repository.Gio"))
    return restore_profiles(profiles, gio.Settings)
