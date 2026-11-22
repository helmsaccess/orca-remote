"""Respectful Orca BrlAPI switching using its documented controller properties."""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Protocol

from .braille_runtime import EndpointInfo


class Controller(Protocol):
    def get_value_internal(self, module: str, name: str) -> object: ...
    def set_value_internal(self, module: str, name: str, value: object) -> bool: ...


class BrailleRouting:
    def __init__(self, controller: Controller, environment: MutableMapping[str, str]) -> None:
        self.controller = controller
        self.environment = environment
        self.active: EndpointInfo | None = None
        self.automatic = True
        self.previous_enabled = False
        self.pending_restore: bool | None = None
        self.previous_environment: dict[str, str | None] | None = None
        self.unready_since: float | None = None

    def _enabled(self) -> bool:
        return self.controller.get_value_internal("BraillePresenter", "BrailleIsEnabled") is True

    def _set_enabled(self, enabled: bool) -> bool:
        return self.controller.set_value_internal("BraillePresenter", "BrailleIsEnabled", enabled)

    def _restore_environment(self) -> None:
        if self.previous_environment is not None:
            for key, value in self.previous_environment.items():
                if value is None:
                    self.environment.pop(key, None)
                else:
                    self.environment[key] = value
            self.previous_environment = None

    def _restore_enabled(self, enabled: bool) -> bool:
        self.pending_restore = enabled
        if not self._set_enabled(enabled):
            return False
        self.pending_restore = None
        return True

    def restore(self, keep_disabled: bool = False) -> bool:
        if self.active is None:
            if self.pending_restore is not None:
                return self._restore_enabled(False if keep_disabled else self.pending_restore)
            return False
        if not self._set_enabled(False):
            return False
        self._restore_environment()
        restored = self._restore_enabled(False if keep_disabled else self.previous_enabled)
        self.active = None
        self.unready_since = None
        return restored

    def update(self, info: EndpointInfo | None, now: float) -> bool:
        if self.pending_restore is not None and not self._restore_enabled(self.pending_restore):
            return False
        if not self.automatic:
            return False
        if self.active is not None and not self._enabled():
            # A deliberate native Orca preference change is authoritative.
            self.automatic = False
            # This explicit preference supersedes the value saved at attachment.
            # Retain it even if detaching fails and the extension retries later.
            self.previous_enabled = False
            return self.restore(keep_disabled=True)
        if info is None:
            if self.active is None:
                return False
            if self.unready_since is None:
                self.unready_since = now
            if now - self.unready_since < 1:
                return False
            return self.restore()
        self.unready_since = None
        if self.active is not None and (
            self.active.port,
            self.active.backend_pid,
            self.active.auth,
        ) == (info.port, info.backend_pid, info.auth):
            # Orca 51.1 does not adopt a changed native display width reliably.
            # Reconnect through its public property, keeping the authenticated
            # BrlAPI endpoint and all original settings intact. No internal state writes.
            resized = (self.active.columns, self.active.rows) != (info.columns, info.rows)
            if resized:
                if not self._set_enabled(False):
                    return False
                if not self._set_enabled(True):
                    # A failed reconnect is not a deliberate user preference.
                    # Restore the original endpoint and allow the next update to retry.
                    self._restore_environment()
                    self._restore_enabled(self.previous_enabled)
                    self.active = None
                    return False
            self.active = info
            return resized
        if self.previous_environment is None:
            self.previous_environment = {
                key: self.environment.get(key) for key in ("BRLAPI_HOST", "BRLAPI_AUTH")
            }
            self.previous_enabled = self._enabled()
        if not self._set_enabled(False):
            if self.active is None:
                self._restore_environment()
            return False
        self.environment["BRLAPI_HOST"] = info.host
        self.environment["BRLAPI_AUTH"] = str(info.auth)
        if not self._set_enabled(True):
            self._restore_environment()
            self._restore_enabled(self.previous_enabled)
            self.active = None
            return False
        self.active = info
        return True

    def disable(self) -> None:
        self.restore()
        self.automatic = False

    def cleanup_environment(self) -> None:
        """Orca shutdown only: do not call possibly torn-down controller services."""
        self._restore_environment()
        self.active = None
