"""Orca extension of the server role: speech and braille go to the connected computer."""

from __future__ import annotations

import gettext
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from gi.repository import Gio, GLib
from orca import (
    debug,
    extension,
    gsettings_registry,
    keybindings,
    language_utilities,
    speech_manager,
)
from orca.command import KeyboardCommand
from orca.extension import Extension, ExtensionPreference

from .braille_routing import BrailleRouting
from .braille_runtime import BrailleStatus
from .routing import REMOTE, RoutingPolicy
from .runtime import GlobalValues, GlobalVoiceFile, RuntimeStatus
from .speech_rules import languages_match, percent, ssip_value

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


def _stored_global_values(profile: str) -> GlobalValues:
    """What is saved in the global voice set, without key presses and settings of a program.

    Like Orca: the active profile, else the default profile, else Orca's own value.
    """
    registry = gsettings_registry.get_registry()
    path = registry.voice_set_sub_path("default")
    layers = [
        registry.get_settings("voice", name, path) for name in dict.fromkeys((profile, "default"))
    ]

    def value(key: str, top: int) -> int:
        layer = next((x for x in layers if x.get_user_value(key) is not None), layers[0])
        return ssip_value(layer.get_value(key).unpack(), top)

    return GlobalValues(
        rate=value("rate", 100),
        pitch=value("pitch", 10),
        range=value("pitch-range", 10),
        volume=value("volume", 10),
    )


class OrcaRemoteControl(Extension):
    GROUP_LABEL = _("Orca Remote")
    DESCRIPTION = _("Speak and show braille on the computer that connects to this one by remote desktop.")
    VERSION = "@VERSION@"
    NVDA_ADDON_VERSION = "@NVDA_ADDON_VERSION@"
    AUTHOR = "Emanuel Helms"

    def __init__(self) -> None:
        super().__init__()
        self._timer: int | None = None
        self._runtime: RuntimeStatus | None = None
        self._output: int | None = None
        self._voice_file: GlobalVoiceFile | None = None
        # The profile and its values as last written for Speech Dispatcher's module.
        self._stored: tuple[str, GlobalValues] | None = None
        self._explain_stored = False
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
            ExtensionPreference.info(
                _(
                    "Speech and braille go to the screen reader of a computer that connects "
                    "to this computer by remote desktop: NVDA with the RD Access Orca Mod "
                    "add-on {addon} on Windows, or Orca with Orca Remote {version} on Linux. "
                    "Update both sides together."
                ).format(addon=self.NVDA_ADDON_VERSION, version=self.VERSION),
            ),
            ExtensionPreference.boolean("automatic", _("Use the speech of the connected computer automatically"), True),
            ExtensionPreference.boolean(
                "remote_braille", _("Use the braille display of the connected computer automatically"), True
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
                description=_("Use the speech of the connected computer"),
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
                description=_("Turn the braille display of the connected computer on or off"),
            ),
            KeyboardCommand(
                name="remote_status",
                function=self.report_status,
                group_label=self.GROUP_LABEL,
                description=_("Report speech and braille of the connected computer"),
            ),
        ]

    def _start(self) -> None:
        if self._timer is not None:
            return
        try:
            self._runtime = RuntimeStatus()
            self._voice_file = GlobalVoiceFile()
            self._braille_status = BrailleStatus()
        except (OSError, ValueError):
            self._runtime = None
            self._voice_file = None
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
        if self._voice_file is not None:
            self._voice_file.clear()
            self._voice_file = None
        self._stored = None
        self._explain_stored = False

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

    def on_speech_output(self, _output: object) -> None:
        # The module must know the values before the text that Orca speaks with them.
        self._publish_stored_values()

    def _publish_stored_values(self) -> None:
        if self._voice_file is None:
            return
        profile = gsettings_registry.get_registry().get_active_profile()
        stored = (profile, _stored_global_values(profile))
        if stored == self._stored:
            return
        try:
            self._voice_file.publish(stored[1])
        except OSError:
            return  # Tried again with the next text.
        if (
            self._stored is not None
            and self._stored[0] == profile
            and self.controller.get_value_internal("SpeechManager", "CurrentSynthesizer") == REMOTE
        ):
            self._explain_stored = True
        self._stored = stored

    def _explain_stored_values(self) -> None:
        """Saved global values have no effect in the session, which would look like a defect."""
        if not self._explain_stored:
            return
        self._explain_stored = False
        message = _("The global voice set of this computer is not used in the session.")
        if speech_manager.get_manager().get_voice_set_names():
            message += " " + _("Languages with their own voice set now sound different.")
        self.controller.present_message_internal(message)

    def _refresh_voices(self, output: int | None) -> None:
        """Orca keeps a list of voices until its synthesizer is selected again."""
        if output is None or output == self._output:
            return
        if self.controller.get_value_internal("SpeechManager", "CurrentSynthesizer") == REMOTE:
            self.controller.set_value_internal("SpeechManager", "CurrentSynthesizer", REMOTE)
        self._output = output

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
        output = self._runtime.output() if self._runtime else None
        try:
            self._explain_stored_values()
            self._publish_stored_values()
            if self.settings.get("automatic", default=True) is True:
                current = self.controller.get_value_internal("SpeechManager", "CurrentSynthesizer")
                if isinstance(current, str) and current:
                    target = self._policy.choose(output is not None, current)
                    if not self._policy.automatic:
                        self.settings.set("automatic", False)
                    if target is not None and self._select(target):
                        self._policy.applied(current, target)
                        self.settings.set("fallback", self._policy.fallback)
                        self._announce(
                            _("Speech of the connected computer is in use.")
                            if target == REMOTE
                            else _("Using local speech.")
                        )
            self._refresh_voices(output)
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
                        _("Braille display of the connected computer connected.")
                        if self._braille.active
                        else _("Braille display of the connected computer disconnected.")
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
                _("The connected computer is not ready to speak. Local speech remains active.")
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
            _("Braille display of the connected computer turned on.") if wanted else _("Braille display of the connected computer turned off.")
        )
        return True

    def _speech_details(self) -> list[str]:
        """What makes the session sound different from the connected computer."""
        manager = speech_manager.get_manager()
        profile = gsettings_registry.get_registry().get_active_profile()
        stored = _stored_global_values(profile)
        details = []
        for message, value, top, reference in (
            (_("Rate: {offset} compared with the connected computer."), manager.get_rate(), 100, stored.rate),
            (_("Pitch: {offset} compared with the connected computer."), manager.get_pitch(), 10, stored.pitch),
            (_("Intonation: {offset} compared with the connected computer."), manager.get_pitch_range(), 10, stored.range),
            (_("Volume: {offset} compared with the connected computer."), manager.get_volume(), 10, stored.volume),
        ):
            offset = percent(ssip_value(value, top)) - percent(reference)
            if offset:
                text = _("plus {number}") if offset > 0 else _("minus {number}")
                details.append(message.format(offset=text.format(number=abs(offset))))
        for name in manager.get_voice_set_names():
            family = manager.get_voice_set_voice("default", name).get("family") or {}
            if (language := family.get("lang")) and not languages_match(language, name):
                details.append(
                    _("The voice set {language} contains a voice for another language.").format(
                        language=language_utilities.get_language_display_name(
                            name, in_own_language=True
                        )
                    )
                )
        return details

    def report_status(self) -> bool:
        try:
            speech = self.controller.get_value_internal("SpeechManager", "CurrentSynthesizer")
        except (GLib.Error, OSError, RuntimeError, TypeError, ValueError):
            speech = None
        if speech == REMOTE:
            message = " ".join((_("Speech: connected computer."), *self._speech_details()))
        elif isinstance(speech, str) and speech:
            message = _("Speech: local.")
        else:
            message = _("Speech status unavailable.")
        info = self._braille.active
        if self._braille.pending_restore is not None:
            message += " " + _("Local braille could not be restored yet. Retrying.")
        elif info is not None:
            message += " " + _("Braille: connected computer, {cells} cells.").format(
                cells=info.columns * info.rows
            )
        elif self.settings.get("remote_braille", default=True) is not True:
            message += " " + _("The braille display of the connected computer is turned off.")
        elif self._backend_error:
            message += " " + _("The braille display of the connected computer could not be used. Check the installation.")
        else:
            message += " " + _("Waiting for the braille display of the connected computer.")
        self.controller.present_message_internal(message)
        return True
