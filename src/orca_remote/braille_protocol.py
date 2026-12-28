"""Validated NVDA-BRAILLE messages and the native-driver protocol."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import StrEnum

from .wire import BRAILLE_CHANNEL as CHANNEL
from .wire import (
    MAX_CELLS,
    MAX_ROWS,
    ControlFrame,
    Framer,
    ProtocolError,
    parse_hello,
    require_fields,
)

# Arguments of the key action: Enter and Backspace.
KEYS = (1, 3)


class Action(StrEnum):
    PAN_LEFT = "pan_left"
    PAN_RIGHT = "pan_right"
    LINE_UP = "line_up"
    LINE_DOWN = "line_down"
    ROUTE = "route"
    FOCUS = "focus"
    DOTS = "dots"
    KEY = "key"


@dataclass(frozen=True)
class Input:
    action: Action
    argument: int = 0

    def validate(self, cells: int) -> None:
        """Checks the argument against the action for a display of ``cells`` cells."""
        if type(self.argument) is not int or not 0 < cells <= MAX_CELLS:
            raise ProtocolError("invalid braille argument or dimensions")
        if self.action == Action.KEY:
            if self.argument not in KEYS:
                raise ProtocolError("unsupported braille key")
            return
        limit = (
            cells - 1 if self.action == Action.ROUTE else 255 if self.action == Action.DOTS else 0
        )
        if not 0 <= self.argument <= limit:
            raise ProtocolError("braille argument out of range")

    def native(self, cells: int) -> bytes:
        self.validate(cells)
        return b"K" + struct.pack("<BH", list(Action).index(self.action) + 1, self.argument)


@dataclass(frozen=True)
class Message:
    kind: str
    value: int | bool | str | Input | tuple[int, int] | None = None


def decode_dimensions(data: object) -> tuple[int, int]:
    """[columns, rows] of one coherent display snapshot; [0, 0] means no display."""
    if not isinstance(data, list) or len(data) != 2 or any(type(item) is not int for item in data):
        raise ProtocolError("invalid braille dimensions")
    columns, rows = data
    if (columns, rows) != (0, 0) and (
        columns <= 0 or not 0 < rows <= MAX_ROWS or columns * rows > MAX_CELLS
    ):
        raise ProtocolError("unsupported braille dimensions")
    return columns, rows


MAX_SETTINGS = 64
_SETTING = {"id", "displayNameWithAccelerator", "displayName", "availableInSettingsRing"}
_NUMBERS = {"defaultVal", "minVal", "maxVal", "minStep", "normalStep", "largeStep"}


def _pair(value: object) -> tuple[object, dict[str, object]]:
    """The class name and the fields of an NVDA object."""
    if not isinstance(value, list) or len(value) != 2 or not isinstance(value[1], dict):
        raise ProtocolError("expected a class name and fields")
    return value[0], value[1]


def _is_text(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit


def _check_setting(value: object) -> str:
    name, fields = _pair(value)
    numeric = name == "NumericDriverSetting"
    if set(fields) != _SETTING | (_NUMBERS if numeric else {"defaultVal"}):
        raise ProtocolError("missing or unknown field of a setting")
    identifier, default = fields["id"], fields["defaultVal"]
    if (
        not isinstance(identifier, str)
        or not _is_text(identifier, 64)
        or not identifier.isidentifier()
        or identifier.startswith("_")
        or not _is_text(fields["displayNameWithAccelerator"], 512)
        or not _is_text(fields["displayName"], 512)
        or type(fields["availableInSettingsRing"]) is not bool
    ):
        raise ProtocolError("invalid field of a setting")
    if numeric:
        numbers = {key: number for key in _NUMBERS if type(number := fields[key]) is int}
        valid = len(numbers) == len(_NUMBERS) and (
            numbers["minVal"] <= numbers["defaultVal"] <= numbers["maxVal"]
        )
    elif name == "BooleanDriverSetting":
        valid = type(default) is bool
    else:
        valid = name == "DriverSetting" and (default in (None, "") or _is_text(default, 512))
    if not valid:
        raise ProtocolError("invalid kind or default of a setting")
    return identifier


def check_settings(value: object) -> None:
    """``supportedSettings`` of an NVDA client."""
    if not isinstance(value, list) or len(value) > MAX_SETTINGS:
        raise ProtocolError("invalid settings")
    if len({_check_setting(item) for item in value}) != len(value):
        raise ProtocolError("setting named twice")


def check_gesture_map(value: object) -> None:
    """``gestureMap`` of an NVDA client; None without one."""
    if value is None:
        return
    name, classes = _pair(value)
    if name != "GlobalGestureMap":
        raise ProtocolError("invalid gesture map")
    for scripts in classes.values():
        if not isinstance(scripts, dict):
            raise ProtocolError("invalid scripts of a gesture map")
        for gestures in scripts.values():
            names = gestures if isinstance(gestures, list) else [gestures]
            if not all(isinstance(gesture, str) for gesture in names):
                raise ProtocolError("invalid gestures of a gesture map")


class Decoder:
    """Server side: the client's protocol_version must come before anything else."""

    def __init__(self) -> None:
        self.framer = Framer()
        self.peer: str | None = None

    def feed(self, data: bytes) -> list[Message]:
        out: list[Message] = []
        for frame in self.framer.feed(data):
            if isinstance(frame, ControlFrame):
                self.peer = None
                out.append(Message("connected" if frame.connected else "disconnected"))
            elif self.peer is None:
                self.peer = parse_hello(frame.fields, CHANNEL).software
                out.append(Message("version", self.peer))
            else:
                message = self._message(frame.fields)
                if message is not None:
                    out.append(message)
        return out

    def _message(self, value: dict[str, object]) -> Message | None:
        kind = value.get("type")
        if kind == "attribute_request":
            require_fields(value, "attribute")
            attribute = value.get("attribute")
            if not isinstance(attribute, str) or len(attribute) > 64:
                raise ProtocolError("invalid braille attribute")
            return Message("request", attribute)
        if kind == "attribute_value":
            require_fields(value, "attribute", "value")
            attribute, data = value["attribute"], value["value"]
            if attribute == "displayDimensions":
                return Message("dimensions", decode_dimensions(data))
            # Client state this server has no use for.
            if attribute == "gestureMap":
                check_gesture_map(data)
                return None
            if attribute == "supportedSettings":
                check_settings(data)
                return None
            raise ProtocolError("unsupported braille attribute")
        if kind == "braille_input":
            if set(value) != {"type", "action", "argument"}:
                # Only the action form; the gesture form needs NVDA gesture maps.
                raise ProtocolError("unsupported braille input form")
            action_name = value.get("action")
            if not isinstance(action_name, str):
                raise ProtocolError("invalid braille action type")
            try:
                action = Action(action_name)
            except (TypeError, ValueError) as error:
                raise ProtocolError("unsupported braille action") from error
            argument = value.get("argument")
            if type(argument) is not int:
                raise ProtocolError("invalid braille argument")
            command = Input(action, argument)
            command.native(MAX_CELLS)
            return Message("input", command)
        raise ProtocolError("unsupported braille message")


class CellDecoder:
    """Only the newest validated native cell frame needs to be displayed."""

    def __init__(self, cells: int) -> None:
        if type(cells) is not int or not 0 < cells <= MAX_CELLS:
            raise ProtocolError("invalid native display size")
        self.cells = cells
        self.buffer = bytearray()

    def feed(self, data: bytes) -> bytes | None:
        if len(self.buffer) + len(data) > 8192:
            raise ProtocolError("native receive buffer too large")
        self.buffer.extend(data)
        latest: bytes | None = None
        while len(self.buffer) >= 3:
            if (
                self.buffer[0] != ord("D")
                or int.from_bytes(self.buffer[1:3], "little") != self.cells
            ):
                raise ProtocolError("native cell frame mismatch")
            end = self.cells + 3
            if len(self.buffer) < end:
                break
            latest = bytes(self.buffer[3:end])
            del self.buffer[:end]
        return latest
