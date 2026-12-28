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


class SchemaSource(Protocol):
    def lookup(self, schema_id: str, recursive: bool) -> object | None: ...


class SchemaSourceFactory(Protocol):
    def get_default(self) -> SchemaSource | None: ...
    def new_from_directory(
        self, directory: str, parent: SchemaSource | None, trusted: bool
    ) -> SchemaSource: ...


class FullSettingsFactory(SettingsFactory, Protocol):
    def new_full(self, schema: object, backend: None, path: str) -> Settings: ...


class GioModule(Protocol):
    Settings: FullSettingsFactory
    SettingsSchemaSource: SchemaSourceFactory


DEFAULT_APPLICATION_ID = "org.gnome.Orca"


def settings_root(application_id: str) -> str:
    """The dconf directory Orca derives from its application id."""
    return f"/{application_id.lower().replace('.', '/')}/"


class SchemaDirectorySettings:
    """Settings of an Orca build whose schemas are in its own directory."""

    def __init__(self, gio: GioModule, directory: str) -> None:
        self._settings = gio.Settings
        self._source = gio.SettingsSchemaSource.new_from_directory(
            directory, gio.SettingsSchemaSource.get_default(), False
        )

    def new_with_path(self, schema: str, path: str) -> Settings:
        found = self._source.lookup(schema, True)
        if found is None:
            raise RuntimeError(f"Orca-Einstellungsschema fehlt: {schema}")
        return self._settings.new_full(found, None, path)

    def sync(self) -> None:
        self._settings.sync()


def restore_profiles(
    profiles: list[str],
    factory: SettingsFactory,
    application_id: str = DEFAULT_APPLICATION_ID,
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
            root = f"{settings_root(application_id)}{profile}/"
            speech = factory.new_with_path(f"{application_id}.Speech", root + "speech/")
            if speech.get_string("synthesizer") != "orca-remote":
                continue
            extension = factory.new_with_path(
                f"{application_id}.Extensions", root + "extensions/orca-remote-control/"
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


def restore_user_profiles(
    application_id: str = DEFAULT_APPLICATION_ID, schema_directory: str | None = None
) -> Callable[[], None]:
    """Restore the profiles of one Orca build.

    schema_directory names the compiled schemas of a build that does not
    install them in the system schema directory.
    """
    result = subprocess.run(
        ["dconf", "list", settings_root(application_id)],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if len(result.stdout) > 65536:
        raise ValueError("Orca-Profilliste zu groß")
    profiles = [entry[:-1] for entry in result.stdout.splitlines() if entry.endswith("/")]
    gio = cast(GioModule, importlib.import_module("gi.repository.Gio"))
    factory: SettingsFactory = (
        gio.Settings if schema_directory is None else SchemaDirectorySettings(gio, schema_directory)
    )
    return restore_profiles(profiles, factory, application_id)
