"""Translate SSML marks into explicit NVDA index commands, without entities."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from .protocol import MAX_TEXT, ProtocolError

MARK = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")


@dataclass(frozen=True)
class Part:
    text: str = ""
    mark: str = ""


def parse(text: str) -> list[Part]:
    if len(text.encode("utf-8")) > MAX_TEXT:
        raise ProtocolError("utterance too large")
    if "<!" in text or "<?" in text:
        raise ProtocolError("XML declarations and entities are not supported")
    if not text.lstrip().startswith("<"):
        return [Part(text=text)]
    try:
        root = ET.fromstring("<remote>" + text + "</remote>")
    except ET.ParseError as error:
        raise ProtocolError("malformed SSML") from error
    out: list[Part] = []

    def walk(node: ET.Element, depth: int = 0) -> None:
        if depth > 32:
            raise ProtocolError("SSML too deep")
        if node.text:
            out.append(Part(text=node.text))
        for child in node:
            if child.tag == "mark":
                name = child.get("name", "")
                if not MARK.fullmatch(name):
                    raise ProtocolError("invalid index mark")
                out.append(Part(mark=name))
            elif child.tag in ("speak", "s", "p", "voice", "prosody", "emphasis", "say-as"):
                walk(child, depth + 1)
            else:
                raise ProtocolError("unsupported SSML element")
            if child.tail:
                out.append(Part(text=child.tail))

    walk(root)
    if len(out) > 2048:
        raise ProtocolError("too many SSML segments")
    return out
