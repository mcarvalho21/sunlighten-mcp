"""Minimal asyncio MQTT 3.1.1 client over WebSocket (subprotocol "mqtt"), one instance per user."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import ssl
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Literal
from urllib.parse import urlparse

import websockets
from websockets.asyncio.client import ClientConnection

from . import protocol as P

log = logging.getLogger(__name__)

OnMessage = Callable[[str, bytes], Awaitable[None] | None]

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}
_STD_PROXY_VARS = (
    "WSS_PROXY", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
    "HTTP_PROXY", "http_proxy",
)


def proxy_for_connect(url: str) -> str | Literal[True] | None:
    """Return the `proxy` argument for :func:`websockets.connect`.

    ``None`` connects directly (loopback URLs, or ``SUNLIGHTEN_MQTT_PROXY=direct``).
    ``True`` lets websockets use standard ``HTTP(S)_PROXY`` environment variables.
    A string is an explicit proxy URL. On Grok Bot boxes, that falls back to
    ``SAND_EGRESS_TUNNEL_PROXY_ADDR`` so MQTT on port 8083 can leave the box
    (direct connections to that port are reset by the egress path).
    """
    override = os.environ.get("SUNLIGHTEN_MQTT_PROXY", "").strip()
    if override.lower() in {"none", "off", "direct", "0"}:
        return None
    if override:
        return override if "://" in override else f"http://{override}"
    host = (urlparse(url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return None
    if any(os.environ.get(k) for k in _STD_PROXY_VARS):
        return True
    sand = os.environ.get("SAND_EGRESS_TUNNEL_PROXY_ADDR", "").strip()
    if sand:
        return sand if "://" in sand else f"http://{sand}"
    return True


class MqttAuthRejected(Exception):
    pass


class MqttError(Exception):
    pass


class MqttWsClient:
    def __init__(self, url: str, client_id: str, username: str, password: str, on_message: OnMessage,
                 keepalive: int = 45, connect_timeout: float = 10.0, ssl_context: ssl.SSLContext | None = None):
        self.url, self.client_id, self.username, self._password = url, client_id, username, password
        self.on_message, self.keepalive, self.connect_timeout = on_message, keepalive, connect_timeout
        self.ssl_context = ssl_context
        self._ws: ClientConnection | None = None
        self._tasks: list[asyncio.Task] = []
        self._packet_id = 1
        self._buf = bytearray()
        self._pending: deque[tuple[int, int, bytes]] = deque()
        self.connected = False
        self.closed = asyncio.Event()
        self.close_reason = ""

    async def connect(self) -> None:
        ssl_opt = (self.ssl_context or ssl.create_default_context()) if self.url.startswith("wss://") else None
        try:
            self._ws = await websockets.connect(
                self.url, subprotocols=["mqtt"],  # type: ignore[list-item]
                max_size=512 * 1024,
                open_timeout=self.connect_timeout, ping_interval=None, compression=None, ssl=ssl_opt,
                proxy=proxy_for_connect(self.url))
            await self._ws.send(P.build_connect(self.client_id, self.username, self._password, self.keepalive))
            connack = await asyncio.wait_for(self._read_packet(), self.connect_timeout)
        except (OSError, websockets.WebSocketException, asyncio.TimeoutError) as exc:
            await self._abort()
            raise MqttError(f"MQTT connect failed ({exc.__class__.__name__})") from None
        ptype, _flags, body = connack
        rc = body[1] if ptype == 2 and len(body) >= 2 else 255
        if rc in (4, 5):
            await self._abort()
            raise MqttAuthRejected(f"MQTT auth rejected (rc={rc})")
        if rc != 0:
            await self._abort()
            raise MqttError(f"MQTT broker refused connection (rc={rc})")
        self.connected = True
        self._tasks = [asyncio.create_task(self._rx_loop()), asyncio.create_task(self._ping_loop())]

    async def _read_packet(self) -> tuple[int, int, bytes]:
        assert self._ws is not None
        while not self._pending:
            self._pending.extend(P.split_packets(self._buf))
            if self._pending:
                break
            data = await self._ws.recv()
            self._buf.extend(data if isinstance(data, bytes) else data.encode())
        return self._pending.popleft()

    async def _rx_loop(self) -> None:
        try:
            while True:
                ptype, flags, body = await self._read_packet()
                if ptype == 3:
                    parsed = P.parse_publish(flags, body)
                    if not parsed:
                        continue
                    topic, pid, payload = parsed
                    if pid is not None and (flags >> 1) & 3 == 1 and self._ws is not None:
                        await self._ws.send(P.build_puback(pid))
                    try:
                        r = self.on_message(topic, payload)
                        if asyncio.iscoroutine(r):
                            await r
                    except Exception:
                        log.exception("mqtt on_message handler failed")
        except (websockets.WebSocketException, OSError, ValueError) as exc:
            self.close_reason = exc.__class__.__name__
        except asyncio.CancelledError:
            raise
        finally:
            self.connected = False
            self.closed.set()

    async def _ping_loop(self) -> None:
        with contextlib.suppress(Exception):
            while self.connected:
                await asyncio.sleep(self.keepalive * 0.65)
                if self._ws is not None:
                    await self._ws.send(P.PINGREQ)

    def _next_pid(self) -> int:
        pid = self._packet_id
        self._packet_id = (pid % 65535) + 1
        return pid

    async def subscribe(self, topic: str) -> None:
        if not self.connected or self._ws is None:
            raise MqttError("MQTT not connected")
        await self._ws.send(P.build_subscribe(self._next_pid(), topic))

    async def publish(self, topic: str, payload: str | bytes) -> None:
        if not self.connected or self._ws is None:
            raise MqttError("MQTT not connected")
        await self._ws.send(P.build_publish(topic, payload.encode() if isinstance(payload, str) else payload))

    async def _abort(self) -> None:
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        self.connected = False
        self.closed.set()

    async def close(self) -> None:
        was = self.connected
        self.connected = False
        for t in self._tasks:
            t.cancel()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                if was:
                    await self._ws.send(P.DISCONNECT)
                await self._ws.close()
        for t in self._tasks:
            with contextlib.suppress(BaseException):
                await t
        self.closed.set()


def make_client_id(email: str) -> str:
    return f"AA_{email}_{os.urandom(3).hex()}"
