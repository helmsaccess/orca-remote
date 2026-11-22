"""Validated NVDA-BRAILLE messages and the private native-driver protocol."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import StrEnum

from .wire import ControlFrame, Framer, JsonFrame, LegacyFrame, ProtocolError, legacy_version

CHANNEL = "NVDA-BRAILLE"
MAX_CELLS = 512
MAX_ROWS = 16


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

    def native(self, cells: int) -> bytes:
        if type(self.argument) is not int or not 0 < cells <= MAX_CELLS:
            raise ProtocolError("invalid braille argument or dimensions")
        limit = (
            cells - 1 if self.action == Action.ROUTE else 255 if self.action == Action.DOTS else 0
        )
        if self.action == Action.KEY:
            if not 1 <= self.argument <= 8:
                raise ProtocolError("unsupported braille key")
        elif not 0 <= self.argument <= limit:
            raise ProtocolError("braille argument out of range")
        return b"K" + struct.pack("<BH", list(Action).index(self.action) + 1, self.argument)


@dataclass(frozen=True)
class Message:
    kind: str
    value: int | bool | str | Input | tuple[int, int] | None = None


class Decoder:
    def __init__(self) -> None:
        self.framer = Framer("B")

    def feed(self, data: bytes) -> list[Message]:
        out: list[Message] = []
        for frame in self.framer.feed(data):
            if isinstance(frame, ControlFrame):
                out.append(Message("connected" if frame.connected else "disconnected"))
            elif isinstance(frame, LegacyFrame):
                version = legacy_version(frame)
                if version is not None:
                    out.append(Message("version", version))
            elif isinstance(frame, JsonFrame):
                message = self._message(frame.fields)
                if message is not None:
                    out.append(message)
        return out

    def _message(self, value: dict[str, object]) -> Message | None:
        kind = value.get("type")
        if kind == "protocol_version":
            version = value.get("version")
            if type(version) is not int or version < 2 or value.get("channel", CHANNEL) != CHANNEL:
                raise ProtocolError("incompatible braille protocol")
            return Message("version", version)
        if kind == "attribute_request":
            attribute = value.get("attribute")
            if not isinstance(attribute, str) or len(attribute) > 64:
                raise ProtocolError("invalid braille attribute")
            return Message("request", attribute)
        if kind == "attribute_value":
            attribute, data = value.get("attribute"), value.get("value")
            if attribute == "protocolVersion":
                if type(data) is not int or data < 2:
                    raise ProtocolError("RDAccess v2 required")
                return Message("version", data)
            if attribute == "orcaBrailleInput":
                if type(data) is not bool:
                    raise ProtocolError("invalid braille capability")
                return Message("capability", data)
            if attribute == "orcaBrailleDimensions":
                if (
                    not isinstance(data, list)
                    or len(data) != 2
                    or any(type(item) is not int for item in data)
                ):
                    raise ProtocolError("invalid atomic braille dimensions")
                columns, rows = data
                if (columns, rows) != (0, 0) and (
                    columns <= 0 or not 0 < rows <= MAX_ROWS or columns * rows > MAX_CELLS
                ):
                    raise ProtocolError("unsupported atomic braille dimensions")
                return Message("dimensions", (columns, rows))
            if attribute in ("numCells", "numCols", "numRows"):
                limit = MAX_ROWS if attribute == "numRows" else MAX_CELLS
                if type(data) is not int or not 0 <= data <= limit:
                    raise ProtocolError("invalid braille dimensions")
                return Message(str(attribute), data)
            # Do not decode peer-defined gesture maps, classes, or settings.
            return None
        if kind == "braille_input":
            action_name = value.get("action")
            if not isinstance(action_name, str):
                raise ProtocolError("invalid braille action type")
            try:
                action = Action(action_name)
            except (TypeError, ValueError) as error:
                raise ProtocolError("unsupported braille action") from error
            argument = value.get("argument", 0)
            if type(argument) is not int:
                raise ProtocolError("invalid braille argument")
            command = Input(action, argument)
            command.native(MAX_CELLS)
            return Message("input", command)
        if kind == "ping":
            return None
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
