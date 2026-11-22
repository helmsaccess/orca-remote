"""Official Orca 51 extension for automatic NVDA speech and native braille."""

from __future__ import annotations

import gettext
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from gi.repository import Gio, GLib
from orca import debug, extension, gsettings_registry, keybindings
from orca.command import KeyboardCommand
from orca.extension import Extension, ExtensionPreference

from .braille_routing import BrailleRouting
from .braille_runtime import BrailleStatus
from .routing import REMOTE, RoutingPolicy
from .runtime import RuntimeStatus

# Orca 51.1 also works with the standard gettext fallback when the convenience
# helper from newer official extension documentation is not available yet.
_get_translation = getattr(extension, "get_translation", None)
_translation = (
    _get_translation(__file__)
    if _get_translation is not None
    else gettext.translation(
        "orca_remote_control", str(Path(__file__).parent / "locale"), fallback=True
    )
)
_ = _translation.gettext


class OrcaRemoteControl(Extension):
    GROUP_LABEL = _("Orca Remote")
    DESCRIPTION = _("Use local NVDA speech and braille over Remote Desktop.")
    VERSION = "@VERSION@"
    AUTHOR = "Emanuel Helms"

    def __init__(self) -> None:
        super().__init__()
        self._timer: int | None = None
        self._runtime: RuntimeStatus | None = None
        self._braille_status: BrailleStatus | None = None
        self._policy = RoutingPolicy()
        self._braille = BrailleRouting(self.controller, os.environ)
        self._backend: subprocess.Popen[bytes] | None = None
        self._backend_stop_at: float | None = None
        self._backend_retry_at = 0.0
        self._backend_error = False
        self._tick_error = False

    def get_preferences(self) -> list[ExtensionPreference]:
        return [
            ExtensionPreference.boolean("automatic", _("Automatically use NVDA speech"), True),
            ExtensionPreference.boolean(
                "remote_braille", _("Use NVDA braille automatically"), True
            ),
            ExtensionPreference.boolean(
                "announce_connections", _("Announce connection changes"), True
            ),
        ]

    def _get_commands(self) -> list[KeyboardCommand]:
        return [
            KeyboardCommand(
                name="remote_speech",
                function=self.remote,
                group_label=self.GROUP_LABEL,
                description=_("Use NVDA speech automatically"),
            ),
            KeyboardCommand(
                name="local_speech",
                function=self.local,
                group_label=self.GROUP_LABEL,
                description=_("Return to local speech"),
                desktop_keybinding=keybindings.KeyBinding(
                    "F12", keybindings.ORCA_SHIFT_MODIFIER_MASK
                ),
                laptop_keybinding=keybindings.KeyBinding(
                    "F12", keybindings.ORCA_SHIFT_MODIFIER_MASK
                ),
            ),
            KeyboardCommand(
                name="toggle_remote_braille",
                function=self.toggle_braille,
                group_label=self.GROUP_LABEL,
                description=_("Toggle NVDA braille"),
            ),
            KeyboardCommand(
                name="remote_status",
                function=self.report_status,
                group_label=self.GROUP_LABEL,
                description=_("Report remote speech and braille status"),
            ),
        ]

    def _start(self) -> None:
        if self._timer is not None:
            return
        try:
            self._runtime = RuntimeStatus()
            self._braille_status = BrailleStatus()
        except (OSError, ValueError):
            self._runtime = None
            self._braille_status = None
        fallback = self.settings.get("fallback", default="espeak-ng")
        self._policy = RoutingPolicy(
            fallback if isinstance(fallback, str) and fallback else "espeak-ng"
        )
        self._braille.automatic = self.settings.get("remote_braille", default=True) is True
        self._timer = GLib.timeout_add(500, self._tick)

    def _stop(self) -> None:
        if self._timer is not None:
            GLib.source_remove(self._timer)
            self._timer = None

    def on_ready(self) -> None:
        self._start()

    def on_enabled(self) -> None:
        self._start()

    def on_disabled(self) -> None:
        self._stop()
        self._braille.disable()
        self._stop_backend()
        if self.controller.get_value_internal("SpeechManager", "CurrentSynthesizer") == REMOTE:
            self._select(self._policy.fallback)

    def on_shutdown(self) -> None:
        # Official shutdown contract: cleanup only, no possibly torn-down services.
        self._stop()
        self._braille.cleanup_environment()
        self._stop_backend(shutdown=True)

    def _select(self, synthesizer: str) -> bool:
        registry = gsettings_registry.get_registry()
        profile = registry.get_settings("speech", registry.get_active_profile())
        if profile is None:
            return False
        previous_active = self.controller.get_value_internal("SpeechManager", "CurrentSynthesizer")
        # Persist recovery before selecting remote speech in the profile. A crash
        # between these writes must not lose the user's previous local module.
        if synthesizer == REMOTE and isinstance(previous_active, str) and previous_active != REMOTE:
            if not previous_active or not self.settings.set("fallback", previous_active):
                return False
            Gio.Settings.sync()
        found, previous = registry.get_runtime_value("speech", "synthesizer")
        self.controller.execute_command_internal("SpeechManager", "InterruptSpeech")
        registry.set_runtime_value("speech", "synthesizer", synthesizer)
        selected = False
        try:
            active = bool(
                self.controller.set_value_internal(
                    "SpeechManager", "CurrentSynthesizer", synthesizer
                )
            )
            # Orca deliberately ignores runtime values while building preferences.
            # Use its public profile API so the native dialog sees the same module.
            selected = active and profile.set_string("synthesizer", synthesizer)
            return selected
        finally:
            if not selected:
                if found:
                    registry.set_runtime_value("speech", "synthesizer", previous)
                else:
                    registry.remove_runtime_value("speech", "synthesizer")
                if isinstance(previous_active, str) and previous_active:
                    current = self.controller.get_value_internal(
                        "SpeechManager", "CurrentSynthesizer"
                    )
                    if current != previous_active:
                        self.controller.set_value_internal(
                            "SpeechManager", "CurrentSynthesizer", previous_active
                        )

    def _announce(self, message: str) -> None:
        if self.settings.get("announce_connections", default=True) is True:
            self.controller.present_message_internal(message)

    def _stop_backend(self, shutdown: bool = False) -> None:
        process = self._backend
        if process is None or self._backend_stop_at is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        self._backend_stop_at = time.monotonic() + 8
        deadline = self._backend_stop_at
        if shutdown:
            return

        def reap() -> bool:
            process.poll()
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return False
            if time.monotonic() >= deadline:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return False
            return True

        GLib.timeout_add(250, reap)

    def _ensure_backend(self, now: float) -> None:
        if self._backend is not None:
            if self._backend.poll() is None:
                return
            self._backend_error = self._backend_stop_at is None and self._backend.returncode != 0
            # The helper owns a new process group; its BRLTTY/probe children stay
            # in that group so an unexpected helper exit cannot leave them behind.
            try:
                os.killpg(self._backend.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            self._backend = None
            self._backend_stop_at = None
            self._backend_retry_at = now + 3
        if now < self._backend_retry_at or self._braille_status is None:
            return
        package = Path(__file__).resolve().parent
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(package / "_backend")
        # The new process is a session helper, not another Orca instance. Its own
        # parent watcher ensures cleanup if Orca unexpectedly disappears.
        try:
            self._backend_error = False
            self._backend = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "orca_remote.braille_bridge",
                    "--driver-directory",
                    str(package / "native"),
                    "--parent-pid",
                    str(os.getpid()),
                ],
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            self._backend_error = True
            self._backend_retry_at = now + 10

    def _tick(self) -> bool:
        # GLib removes a timeout when an exception escapes its callback. A transient
        # Orca settings/controller failure must not permanently disable recovery.
        try:
            self._update_connection()
        except (GLib.Error, OSError, RuntimeError, TypeError, ValueError):
            if not self._tick_error:
                debug.print_message(
                    debug.LEVEL_WARNING,
                    "ORCA REMOTE: Connection update failed; retrying on the next timer tick.",
                )
            self._tick_error = True
        else:
            self._tick_error = False
        return True

    def _update_connection(self) -> None:
        now = time.monotonic()
        try:
            if self.settings.get("automatic", default=True) is True:
                current = self.controller.get_value_internal("SpeechManager", "CurrentSynthesizer")
                if isinstance(current, str) and current:
                    target = self._policy.choose(
                        self._runtime.ready() if self._runtime else False, current
                    )
                    if not self._policy.automatic:
                        self.settings.set("automatic", False)
                    if target is not None and self._select(target):
                        self._policy.applied(current, target)
                        self.settings.set("fallback", self._policy.fallback)
                        self._announce(
                            _("NVDA speech connected.")
                            if target == REMOTE
                            else _("Using local speech.")
                        )
        finally:
            # A failed speech controller must not strand local Braille recovery
            # or stop maintenance of the independent Braille connection. The
            # timer still records the speech failure and retries next tick.
            wanted = self.settings.get("remote_braille", default=True) is True
            if wanted:
                self._braille.automatic = True
                self._ensure_backend(now)
                was_active = self._braille.active is not None
                info = self._braille_status.read() if self._braille_status else None
                changed = self._braille.update(info, now)
                if not self._braille.automatic:
                    self.settings.set("remote_braille", False)
                    self._stop_backend()
                elif changed and (self._braille.active is not None) != was_active:
                    self._announce(
                        _("NVDA braille connected.")
                        if self._braille.active
                        else _("NVDA braille disconnected.")
                    )
            else:
                if self._braille.active is not None or self._braille.pending_restore is not None:
                    self._braille.disable()
                self._stop_backend()

    def remote(self) -> bool:
        self.settings.set("automatic", True)
        self._policy.automatic = True
        self._policy.last_applied = None
        if self._runtime and self._runtime.ready():
            self._tick()
        else:
            self.controller.present_message_internal(
                _("NVDA speech is not ready. Local speech remains active.")
            )
        return True

    def local(self) -> bool:
        self.settings.set("automatic", False)
        self._policy.automatic = False
        selected = self._select(self._policy.fallback)
        self.controller.present_message_internal(
            _("Using local speech.")
            if selected
            else _("Could not switch to local speech. Check Orca speech settings.")
        )
        return True

    def toggle_braille(self) -> bool:
        wanted = self.settings.get("remote_braille", default=True) is not True
        self.settings.set("remote_braille", wanted)
        self._braille.automatic = wanted
        if not wanted:
            self._braille.disable()
            self._stop_backend()
        else:
            self._tick()
        self.controller.present_message_internal(
            _("NVDA braille enabled.") if wanted else _("NVDA braille disabled.")
        )
        return True

    def report_status(self) -> bool:
        try:
            speech = self.controller.get_value_internal("SpeechManager", "CurrentSynthesizer")
        except (GLib.Error, OSError, RuntimeError, TypeError, ValueError):
            speech = None
        if speech == REMOTE:
            message = _("Speech: NVDA.")
        elif isinstance(speech, str) and speech:
            message = _("Speech: local.")
        else:
            message = _("Speech status unavailable.")
        info = self._braille.active
        if self._braille.pending_restore is not None:
            message += " " + _("Local braille could not be restored yet. Retrying.")
        elif info is not None:
            message += " " + _("Braille: NVDA, {cells} cells.").format(
                cells=info.columns * info.rows
            )
        elif self.settings.get("remote_braille", default=True) is not True:
            message += " " + _("Remote braille is disabled.")
        elif self._backend_error:
            message += " " + _("Remote braille could not start. Check the installation.")
        else:
            message += " " + _("Waiting for an NVDA braille display.")
        self.controller.present_message_internal(message)
        return True
