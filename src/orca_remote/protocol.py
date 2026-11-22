"""Validated speech messages over the shared bounded RDAccess framing."""

from __future__ import annotations

from dataclasses import dataclass

from .voices import Voice, decode_voices
from .wire import (
    MAX_FRAME,
    MAX_TEXT,
    ControlFrame,
    Framer,
    JsonFrame,
    LegacyFrame,
    ProtocolError,
    encode,
    legacy_version,
)

CHANNEL = "NVDA-SPEECH"
__all__ = ["CHANNEL", "MAX_FRAME", "MAX_TEXT", "Decoder", "Message", "ProtocolError", "encode"]


@dataclass(frozen=True)
class Message:
    kind: str
    value: int | str | bool | tuple[str, ...] | tuple[Voice, ...] | None = None
    utterance: int | None = None


class Decoder:
    def __init__(self) -> None:
        self.framer = Framer("S")

    def feed(self, data: bytes) -> list[Message]:
        out: list[Message] = []
        for frame in self.framer.feed(data):
            if isinstance(frame, ControlFrame):
                out.append(Message("connected" if frame.connected else "disconnected"))
            elif isinstance(frame, LegacyFrame):
                if frame.command == ord("x") and len(frame.payload) == 2:
                    out.append(Message("index", int.from_bytes(frame.payload, "little")))
                    continue
                version = legacy_version(frame)
                if version is not None:
                    out.append(Message("version", version))
            elif isinstance(frame, JsonFrame):
                out.extend(self._messages(frame.fields))
        return out

    def _messages(self, obj: dict[str, object]) -> list[Message]:
        out: list[Message] = []
        kind = obj.get("type")
        if kind == "protocol_version":
            version = obj.get("version")
            if type(version) is not int or version < 2 or obj.get("channel", CHANNEL) != CHANNEL:
                raise ProtocolError("incompatible version or channel")
            out.append(Message("version", version))
        elif kind == "index":
            index = obj.get("index")
            if type(index) is not int or not 0 <= index <= 2147483647:
                raise ProtocolError("invalid index")
            utterance = obj.get("utterance")
            if utterance is not None and (
                type(utterance) is not int or not 0 < utterance < 2147483647
            ):
                raise ProtocolError("invalid utterance identifier")
            out.append(Message("index", index, utterance))
        elif kind == "attribute_request":
            attr = obj.get("attribute")
            if not isinstance(attr, str) or len(attr) > 64:
                raise ProtocolError("invalid attribute")
            out.append(Message("request", attr))
        elif kind == "attribute_value":
            # Only a primitive capability allowlist crosses this boundary.
            if obj.get("attribute") == "protocolVersion":
                proto_value = obj.get("value")
                if type(proto_value) is not int or proto_value < 2:
                    raise ProtocolError("RDAccess v2 required")
                out.append(Message("version", proto_value))
            elif obj.get("attribute") == "orcaVoiceDefaults":
                voice_defaults = obj.get("value")
                if type(voice_defaults) is not bool:
                    raise ProtocolError("invalid voice defaults capability")
                out.append(Message("voice_defaults", voice_defaults))
            elif obj.get("attribute") == "orcaVoiceSelection":
                voice_selection = obj.get("value")
                if type(voice_selection) is not bool:
                    raise ProtocolError("invalid voice selection capability")
                out.append(Message("voice_selection", voice_selection))
            elif obj.get("attribute") == "availableVoices":
                out.append(Message("voices", decode_voices(obj.get("value"))))
            elif obj.get("attribute") == "orcaCharacterProcessing":
                character_processing = obj.get("value")
                if type(character_processing) is not bool:
                    raise ProtocolError("invalid character processing capability")
                out.append(Message("character_processing", character_processing))
            elif obj.get("attribute") == "orcaKeyProcessing":
                key_processing = obj.get("value")
                if type(key_processing) is not bool:
                    raise ProtocolError("invalid key processing capability")
                out.append(Message("key_processing", key_processing))
            elif obj.get("attribute") == "orcaTextProcessing":
                text_processing = obj.get("value")
                if type(text_processing) is not bool:
                    raise ProtocolError("invalid text processing capability")
                out.append(Message("text_processing", text_processing))
            elif obj.get("attribute") == "speechSessionReady":
                session_ready = obj.get("value")
                if type(session_ready) is not bool:
                    raise ProtocolError("invalid session readiness")
                out.append(Message("session_ready", session_ready))
            elif obj.get("attribute") == "speechUtteranceIds":
                correlated = obj.get("value")
                if type(correlated) is not bool:
                    raise ProtocolError("invalid correlation capability")
                out.append(Message("correlation", correlated))
            elif obj.get("attribute") == "supportedCommands":
                commands = obj.get("value")
                if (
                    not isinstance(commands, list)
                    or len(commands) > 128
                    or not all(isinstance(item, str) and len(item) < 64 for item in commands)
                ):
                    raise ProtocolError("invalid command capabilities")
                out.append(Message("commands", tuple(commands)))
        elif kind != "ping":
            raise ProtocolError("unsupported inbound message")
        return out
