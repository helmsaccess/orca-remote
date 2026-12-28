"""Local output of the client role: Speech Dispatcher and BrlAPI."""

from __future__ import annotations

import contextlib
import sys
import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .client_protocol import OutputUnavailable
from .client_voice import Catalog, Group, Planner, Setting, describe
from .speech_messages import Output
from .speech_rules import ssip
from .speech_settings import SpeechSettings


@dataclass(frozen=True, eq=False)
class _Order:
    group: Group
    on_mark: Callable[[int], None]
    on_end: Callable[[bool], None]


class SpeechdSpeaker:
    """One SSIP connection with message priority.

    Message priority queues behind and in front of other clients (Orca)
    without cancelling them, like remote speech yields to local NVDA speech
    in rdAccess.  Cancel only affects this connection; SSIP PAUSE is not used.

    One thread sends every SSIP command after the start, so nobody else waits
    for Speech Dispatcher.  A cancel drops the waiting groups and is sent before
    the next one; a group handed over at that moment is cancelled with it.

    ``settings`` gives the settings of the local screen reader; it is asked for
    each request, so a change applies to the next one.  ``language`` is the one
    of the global voice while the settings do not name it.
    """

    def __init__(
        self,
        settings: Callable[[], SpeechSettings],
        language: str,
        name: str = "orca-remote-client",
    ) -> None:
        import speechd

        self.speechd = speechd
        self.settings = settings
        self.language = language
        self.name = name
        self.condition = threading.Condition()
        self.orders: deque[_Order] = deque()
        # Given to Speech Dispatcher and neither ended nor cancelled by the role yet.
        self.handed: list[_Order] = []
        self.cancelling = False
        self.refreshing = False
        # What the connection is set to; None before the first group.
        self.applied: Setting | None = None
        self.lost = False
        # The module the catalog belongs to, and the catalog.
        self.module: str | None = None
        self.catalog = Catalog()
        self._output: tuple[Catalog, str, Output] | None = None
        self._connect()
        self.thread = threading.Thread(target=self._run, name="orca-remote-ssip", daemon=True)
        self.thread.start()

    def _connect(self) -> None:
        self.client = self.speechd.SSIPClient(self.name, component="speech", user="remote")
        self.client.set_priority(self.speechd.Priority.MESSAGE)
        self.client.set_data_mode(self.speechd.DataMode.SSML)
        self.default_module = self.client.get_output_module()
        self._load(self.settings().module)

    # Called by the role.

    def output(self) -> Output:
        catalog = self.catalog
        language = self.settings().primary.language or self.language
        if self._output is None or self._output[:2] != (catalog, language):
            self._output = catalog, language, describe(catalog, language)
        return self._output[2]

    def refresh(self) -> None:
        with self.condition:
            self.refreshing = True
            self.condition.notify()

    def planner(self) -> Planner:
        return Planner(self.settings(), self.catalog, self.language)

    def speak(
        self,
        group: Group,
        on_mark: Callable[[int], None],
        on_end: Callable[[bool], None],
    ) -> None:
        with self.condition:
            self.orders.append(_Order(group, on_mark, on_end))
            self.condition.notify()

    def cancel(self) -> None:
        with self.condition:
            self.orders.clear()
            self.cancelling = True
            self.condition.notify()

    # The thread that owns the connection.

    def _run(self) -> None:
        while True:
            order: _Order | None = None
            with self.condition:
                self.condition.wait_for(
                    lambda: self.cancelling or self.refreshing or self.orders
                )
                cancelling, self.cancelling = self.cancelling, False
                refreshing, self.refreshing = self.refreshing, False
                if not cancelling and not refreshing:
                    order = self.orders.popleft()
            try:
                if cancelling:
                    self.client.cancel()
                    with self.condition:
                        self.handed.clear()
                if refreshing:
                    self._refresh()
                if order is not None:
                    self._hand_over(order)
            except self.speechd.SSIPCommunicationError:
                self._recover()

    def _refresh(self) -> None:
        module = self.settings().module
        if module != self.module:
            self._load(module)
        else:
            # The library tells the end of Speech Dispatcher only with a command.
            self.client.get_output_module()

    def _recover(self) -> None:
        """Speech Dispatcher has ended: what it had is lost; it may have other voices now."""
        if not self.lost:
            print("orca-remote-client: connection to Speech Dispatcher lost", file=sys.stderr)
        self.lost = True
        for order in list(self.handed):
            self._end(order, True)
        # Without success tried again with the next command, at the latest the next refresh.
        with contextlib.suppress(self.speechd.SSIPCommunicationError, self.speechd.SpawnError):
            self._connect()
            self.lost = False

    def _end(self, order: _Order, cancelled: bool) -> None:
        with self.condition:
            if order not in self.handed:
                return
            self.handed.remove(order)
        order.on_end(cancelled)

    def _load(self, module: str | None) -> None:
        self._set(self.client.set_output_module, module or self.default_module, "output module")
        self.applied = None
        self.catalog = Catalog(tuple(self.client.list_synthesis_voices()))
        self.module = module

    def _set(self, setter: Callable[[Any], object], value: object, what: str) -> None:
        try:
            setter(value)
        except self.speechd.SSIPCommandError:
            # Speech Dispatcher keeps its previous value; the text is still spoken.
            print(f"orca-remote-client: Speech Dispatcher refused the {what}", file=sys.stderr)

    def _apply(self, setting: Setting) -> None:
        """Sends what differs from the settings in effect.

        The order matters: with the language Speech Dispatcher may change the
        module, and with the module it forgets the voice.  Setting the module
        is also the only way back from a named voice to the module's own choice.
        """
        old = self.applied
        voice = old.voice if old is not None else None
        module = setting.module or self.default_module
        if old is None or setting.language != old.language:
            self._set(self.client.set_language, setting.language, "language")
        if (
            old is None
            or setting.language != old.language
            or setting.module != old.module
            or (voice is not None and setting.voice is None)
        ):
            self._set(self.client.set_output_module, module, "output module")
            voice = None
        if setting.voice is not None and setting.voice != voice:
            self._set(self.client.set_synthesis_voice, setting.voice, "voice")
        for name, setter in (
            ("rate", self.client.set_rate),
            ("pitch", self.client.set_pitch),
            ("range", self.client.set_pitch_range),
            ("volume", self.client.set_volume),
        ):
            value = getattr(setting, name)
            if old is None or value != getattr(old, name):
                self._set(setter, ssip(value), name)
        # The modes of the library are these words.
        if old is None or setting.punctuation != old.punctuation:
            self._set(self.client.set_punctuation, setting.punctuation, "punctuation")
        if old is None or setting.capitals != old.capitals:
            self._set(self.client.set_cap_let_recogn, setting.capitals, "capitals")
        self.applied = setting

    def _hand_over(self, order: _Order) -> None:
        types = self.speechd.CallbackType

        def callback(kind: object, index_mark: str | None = None) -> None:
            if kind == types.INDEX_MARK and index_mark is not None:
                order.on_mark(int(index_mark))
            elif kind == types.END:
                self._end(order, False)
            elif kind == types.CANCEL:
                self._end(order, True)

        group = order.group
        with self.condition:
            self.handed.append(order)
        try:
            self._apply(group.setting)
            if group.kind == "key":
                self.client.key(group.text)
            elif group.kind == "character":
                self.client.char(group.text)
            else:
                self.client.speak(
                    group.text,
                    callback=callback,
                    event_types=(types.INDEX_MARK, types.END, types.CANCEL),
                )
                return
        except (self.speechd.SSIPCommandError, self.speechd.SSIPDataError):
            print("orca-remote-client: Speech Dispatcher refused a text", file=sys.stderr)
            self._end(order, True)
            return
        # SSIP KEY and CHAR report no events: a key or character is complete
        # once it is queued, so the host never waits for it.
        self._end(order, False)


# BrlAPI key codes (brlapi_keycodes.h): commands of type KEY_TYPE_CMD, keyboard
# symbols of type KEY_TYPE_SYM.
_KEY_TYPE_CMD = 0x20000000
_KEY_TYPE_SYM = 0x00000000
_COMMANDS = {
    0x17: "pan_left",  # BRL_CMD_FWINLT
    0x18: "pan_right",  # BRL_CMD_FWINRT
    0x01: "line_up",  # BRL_CMD_LNUP
    0x02: "line_down",  # BRL_CMD_LNDN
    0x1D: "focus",  # BRL_CMD_HOME
}
_BLOCK_ROUTE = 0x10000  # BRL_CMD_BLK(ROUTE)
_BLOCK_PASSDOTS = 0x220000  # BRL_CMD_BLK(PASSDOTS)
_SYMBOL_KEYS = {0xFF0D: 1, 0xFF08: 3}  # XK_Return: enter, XK_BackSpace: backspace


def key_action(key: dict[str, int]) -> tuple[str, int] | None:
    """The braille action for an expanded BrlAPI key code; None for other keys."""
    kind, command, argument = key.get("type"), key.get("command"), key.get("argument", 0)
    if kind == _KEY_TYPE_CMD:
        if command in _COMMANDS and argument == 0:
            return _COMMANDS[command], 0
        if command == _BLOCK_ROUTE:
            return "route", argument
        if command == _BLOCK_PASSDOTS:
            return "dots", argument & 0xFF
    elif kind == _KEY_TYPE_SYM and command is not None:
        symbol = command | argument
        if symbol in _SYMBOL_KEYS:
            return "key", _SYMBOL_KEYS[symbol]
    return None


class BrlapiDisplay:
    """Writes the server's dot patterns unchanged to the local display.

    The connection enters tty mode below the given X window, so BRLTTY shows
    these cells only while that window (the RDP client) has the focus that
    xbrlapi reports; otherwise Orca keeps the display.
    """

    def __init__(self, window: int | None = None) -> None:
        try:
            import brlapi
        except ImportError:
            raise OutputUnavailable("no BrlAPI binding for Python") from None

        self.brlapi = brlapi
        try:
            self.connection = brlapi.Connection()
        except (brlapi.OperationError, OSError) as error:
            raise OutputUnavailable(f"no BrlAPI connection ({type(error).__name__})") from None
        try:
            columns, rows = self.connection.displaySize
            self.dimensions = (int(columns), int(rows))
            if window is None:
                self.connection.enterTtyModeWithPath()
            else:
                self.connection.enterTtyModeWithPath([window])
        except (brlapi.OperationError, OSError) as error:
            self.connection.closeConnection()
            raise OutputUnavailable(f"no braille display ({type(error).__name__})") from None

    def size(self) -> tuple[int, int]:
        return self.dimensions

    def write(self, cells: Sequence[int]) -> None:
        self.connection.writeDots(bytes(cells))

    def read_action(self, timeout: float) -> tuple[str, int] | None:
        code = self.connection.readKeyWithTimeout(int(timeout * 1000))
        if code is None:
            return None
        return key_action(self.brlapi.expandKeyCode(code))

    def close(self) -> None:
        self.connection.leaveTtyMode()
        self.connection.closeConnection()
