"""Session-owned NVDA-BRAILLE transport with native BRLTTY flow control."""

from __future__ import annotations

import select
import threading
import time
from collections.abc import Callable
from subprocess import TimeoutExpired

from .braille_protocol import CHANNEL, Decoder, Input, Message
from .native_braille import NativeEndpoint
from .transport import Channel, Selectable
from .wire import encode

Geometry = tuple[int, int]
ServiceTick = Callable[[Geometry | None, bool], bool]
# Upper bound for one worker pass: service supervision and timers run at this granularity.
TICK = 0.02


class BrailleEngine:
    def __init__(
        self,
        factory: Callable[[], Channel],
        endpoint: NativeEndpoint,
        status: Callable[[bool], None] | None = None,
        service: ServiceTick | None = None,
        peer_timeout: float = 5,
        connect_timeout: float = 2,
    ) -> None:
        self.factory = factory
        self.endpoint = endpoint
        self.status = status
        self.service = service
        self.peer_timeout = peer_timeout
        self.connect_timeout = connect_timeout
        self.ready = threading.Event()
        self.peer_ready = threading.Event()
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, name="orca-remote-braille", daemon=True)
        self.version_seen = False
        self.capable = False
        self.requested = False
        self.peer_seen = False
        self.last_reply = 0.0
        self.dimensions: Geometry | None = None
        self.geometry: Geometry | None = None
        self.last_cells: bytes | None = None

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.stopping.set()
        self.thread.join(timeout=4)

    @property
    def negotiated(self) -> bool:
        return self.version_seen and self.capable and self.dimensions is not None

    def _geometry(self) -> Geometry | None:
        if not self.negotiated or self.dimensions is None:
            return None
        columns, rows = self.dimensions
        if columns > 0 and rows > 0:
            return columns, rows
        return None

    def _receive(self, channel: Channel, message: Message) -> None:
        self.peer_seen = True
        self.last_reply = time.monotonic()
        if message.kind == "connected":
            channel.write(encode("protocol_version", version=2, channel=CHANNEL))
        elif message.kind == "version":
            self.version_seen = True
            if not self.requested:
                self.requested = True
                channel.write(encode("attribute_value", attribute="orcaBrailleInput", value=True))
                self._request_dimensions(channel)
                channel.write(encode("attribute_request", attribute="orcaBrailleInput"))
        elif message.kind == "capability":
            self.capable = message.value is True
        elif message.kind == "dimensions" and isinstance(message.value, tuple):
            self.dimensions = message.value
        elif message.kind == "input" and isinstance(message.value, Input):
            if (
                self.ready.is_set()
                and self.geometry is not None
                and self._geometry() == self.geometry
            ):
                self.endpoint.send_input(message.value)
        elif message.kind == "request":
            values: dict[str, object] = {
                "protocolVersion": 2,
                "orcaBrailleInput": True,
                "timeSinceInput": 0,
                "supportedSettings": [],
                "capsLockToggle": None,
            }
            if isinstance(message.value, str) and message.value in values:
                channel.write(
                    encode("attribute_value", attribute=message.value, value=values[message.value])
                )
        elif message.kind == "disconnected":
            raise ConnectionError("Braille RDP client disconnected")

    @staticmethod
    def _request_dimensions(channel: Channel) -> None:
        channel.write(encode("attribute_request", attribute="orcaBrailleDimensions"))

    def _tick(self, channel: Channel) -> None:
        geometry = self._geometry()
        if geometry != self.geometry:
            self.endpoint.close()
            self.geometry = geometry
            self.last_cells = None
            self.ready.clear()
            self.peer_ready.clear()
            if geometry is not None:
                self.endpoint.open(*geometry)
                self.peer_ready.set()
        cells = self.endpoint.poll()
        if self.geometry is not None and cells is not None and cells != self.last_cells:
            channel.write(encode("display", cells=list(cells)))
            self.last_cells = cells
        service_ready = (
            self.service(self.geometry, self.endpoint.connected) if self.service else True
        )
        if self.geometry is not None and self.endpoint.connected and service_ready:
            self.ready.set()
        else:
            self.ready.clear()

    def _read(self, channel: Channel, timeout: float) -> bytes | None:
        if not isinstance(channel, Selectable):
            return channel.read(timeout)
        # Cells from the native driver end the wait as well; _tick forwards them.
        sources = [channel.fileno(), *self.endpoint.descriptors()]
        readable, _, _ = select.select(sources, [], [], timeout)
        return channel.read(timeout) if sources[0] in readable else None

    def _reset(self) -> None:
        self.ready.clear()
        self.peer_ready.clear()
        # Retire connection state before fallible external cleanup. A new peer
        # must negotiate again even if stopping a private service fails.
        self.version_seen = self.capable = self.requested = self.peer_seen = False
        self.last_reply = 0.0
        self.dimensions = None
        self.geometry = None
        self.last_cells = None
        cleanup: list[Callable[[], object]] = [self.endpoint.close]
        service = self.service
        if service is not None:
            cleanup.append(lambda: service(None, False))
        status = self.status
        if status is not None:
            cleanup.append(lambda: status(False))
        for action in cleanup:
            try:
                action()
            except (OSError, ValueError, RuntimeError, TimeoutExpired):
                # Independent teardown still runs; never log private error details.
                pass

    def _run(self) -> None:
        try:
            while not self.stopping.is_set():
                channel: Channel | None = None
                try:
                    channel = self.factory()
                    decoder = Decoder()
                    opened = time.monotonic()
                    ping_at = report_at = opened
                    while not self.stopping.is_set():
                        data = self._read(channel, TICK)
                        if data:
                            for message in decoder.feed(data):
                                self._receive(channel, message)
                        now = time.monotonic()
                        if not self.peer_seen and now - opened > self.connect_timeout:
                            raise TimeoutError("Braille channel has no RDP client")
                        if not self.negotiated and now - opened > 15:
                            raise TimeoutError("Braille capability negotiation expired")
                        if self.requested:
                            if now - self.last_reply > self.peer_timeout:
                                raise TimeoutError("Braille client heartbeat expired")
                            if now >= ping_at:
                                self._request_dimensions(channel)
                                ping_at = now + 0.5
                        self._tick(channel)
                        if self.status and now >= report_at:
                            self.status(self.ready.is_set())
                            report_at = now + 0.5
                except (OSError, ValueError, RuntimeError, TimeoutExpired):
                    # No remote text, device data, credentials, or exception arguments in logs.
                    pass
                finally:
                    try:
                        self._reset()
                    finally:
                        if channel is not None:
                            try:
                                channel.close()
                            except (OSError, ValueError, RuntimeError, TimeoutExpired):
                                pass
                self.stopping.wait(0.5)
        finally:
            self.endpoint.shutdown()
