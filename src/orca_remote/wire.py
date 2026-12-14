"""Shared bounded wire framing; no reconstruction of remote Python objects."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal

MAX_FRAME = 262144
MAX_TEXT = 65536


class ProtocolError(ValueError):
    """Invalid peer data. Exception arguments never contain payloads."""


def encode(kind: str, **fields: object) -> bytes:
    data = (
        json.dumps({"type": kind, **fields}, ensure_ascii=False, allow_nan=False).encode() + b"\n"
    )
    if len(data) > MAX_FRAME:
        raise ProtocolError("outbound frame too large")
    return data


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("duplicate field")
        result[key] = value
    return result


def _invalid_constant(_value: str) -> None:
    raise ProtocolError("non-finite JSON value")


@dataclass(frozen=True)
class ControlFrame:
    connected: bool


@dataclass(frozen=True)
class LegacyFrame:
    command: int
    payload: bytes


@dataclass(frozen=True)
class JsonFrame:
    fields: dict[str, object]


Frame = ControlFrame | LegacyFrame | JsonFrame


def legacy_attribute(frame: LegacyFrame) -> tuple[Literal["version", "request"], int | str] | None:
    """Decode the legacy attribute frames a client may send before it switches to JSON."""
    if frame.command != ord("@") or not frame.payload.startswith(b"`"):
        raise ProtocolError("legacy data is not supported")
    key, separator, value = frame.payload[1:].partition(b"`")
    if not separator:
        raise ProtocolError("invalid legacy attribute")
    if not value:
        # An empty value is a request. The client asks once and never repeats it.
        if len(key) > 64 or not key.isascii():
            raise ProtocolError("invalid legacy attribute")
        return "request", key.decode("ascii")
    if key == b"protocolVersion":
        if len(value) != 1 or value[0] < 2:
            raise ProtocolError("RDAccess v2 required")
        return "version", value[0]
    # In particular, never unpickle gesture maps, settings or model metadata.
    return None


class Framer:
    def __init__(self, driver: Literal["S", "B"]) -> None:
        self.driver = ord(driver)
        self.buffer = bytearray()

    def feed(self, data: bytes) -> list[Frame]:
        if len(self.buffer) + len(data) > MAX_FRAME:
            raise ProtocolError("receive buffer too large")
        self.buffer.extend(data)
        out: list[Frame] = []
        while self.buffer:
            first = self.buffer[0]
            if first in (10, 13, 17, 19):
                del self.buffer[0]
                if first in (17, 19):
                    out.append(ControlFrame(first == 17))
            elif first == self.driver:
                if len(self.buffer) < 4:
                    break
                size = int.from_bytes(self.buffer[2:4], "little")
                if len(self.buffer) < size + 4:
                    break
                out.append(LegacyFrame(self.buffer[1], bytes(self.buffer[4 : size + 4])))
                del self.buffer[: size + 4]
            elif first == ord("{"):
                end = self.buffer.find(b"\n")
                if end < 0:
                    break
                line = bytes(self.buffer[:end])
                del self.buffer[: end + 1]
                try:
                    value = json.loads(
                        line.decode("utf-8"),
                        object_pairs_hook=_unique,
                        parse_constant=_invalid_constant,
                    )
                except (ValueError, UnicodeError, RecursionError) as error:
                    raise ProtocolError("invalid JSON") from error
                if not isinstance(value, dict):
                    raise ProtocolError("expected object")
                out.append(JsonFrame(value))
            else:
                raise ProtocolError("unsupported framing")
        return out
