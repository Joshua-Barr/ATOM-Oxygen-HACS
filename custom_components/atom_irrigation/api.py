"""Async client for the ATOM Oxygen local API.

Deliberately free of Home Assistant imports so it can be unit-tested (and reused)
on its own — see tests/test_api.py, which drives it against a fake device.

Contract with the controller:
  * REST on http://<host>:80/api/*, auth via ``X-API-Token: <64-hex>``.
  * ``GET /api/version`` is unauthenticated — used to identify the device.
  * Token is obtained once with ``POST /api/auth/login {"password"}`` or
    ``POST /api/pair {"pin"}`` (6-digit PIN on the device LCD, setup window only).
  * Zone control is WebSocket-only: ``ws://<host>/ws``. The device sends
    ``{"type":"auth_required"}``; the client must answer
    ``{"action":"auth","token":…}`` and receive ``{"type":"auth_ok"}`` (followed by a
    ``full_state`` snapshot) before any command is accepted. Commands are
    fire-and-forget — the outcome arrives as a ``zone_state`` / ``event`` broadcast.
  * The device keeps at most 4 WebSocket clients, so this client holds exactly one.

Socket budget — read before adding requests
-------------------------------------------
Each httpd server on the device has ``max_open_sockets = 4`` with ``lru_purge_enable``:
a 5th connection makes the server close its least-recently-used socket. ESP-IDF only
refreshes a socket's LRU stamp when it *receives* data (ESP-IDF's httpd_sess.c), never when the
server pushes, so a listen-only WebSocket is always the first one evicted. Hence:
  * REST calls are serialised (one at a time) and sent with ``Connection: close`` so
    no idle keep-alive socket sits on one of the four slots between polls.
  * The WebSocket sends a tiny ``{"action":"ping"}`` frame every ``WS_KEEPALIVE_SEC``
    (the firmware ignores unknown actions) purely to keep its LRU stamp fresh. A
    protocol-level ping doesn't work here: aiohttp skips heartbeats while frames keep
    arriving, and the device pushes every ~2 s.

Firmware installs
-----------------
``POST /ota`` takes the raw signed image. The server handles nothing else meanwhile, and the
device reboots right after answering. For its first ~12 s the new firmware is on trial: any
crash makes the device fall back to the old version, and heavy requests in that window have
caused one. ``paused`` therefore refuses every other request from the start of the upload
until the owner of the client clears it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)
# ~2 MB written to flash as it arrives, then a signature check before the answer.
INSTALL_TIMEOUT = aiohttp.ClientTimeout(total=600, sock_connect=10, sock_read=120)
INSTALL_CHUNK = 4096
# The device pushes sensor_data every ~2 s, so a silent socket for this long is dead.
WS_IDLE_TIMEOUT = 20.0
WS_AUTH_TIMEOUT = 10.0
WS_BACKOFF_MIN = 1.0
WS_BACKOFF_MAX = 60.0
WS_KEEPALIVE_SEC = 10.0


class AtomError(Exception):
    """Base error."""


class AtomConnectionError(AtomError):
    """Device unreachable / socket not ready."""


class AtomAuthError(AtomError):
    """Token, password or PIN rejected."""


class AtomRateLimitError(AtomError):
    """Login throttled or locked out (HTTP 429)."""


class AtomApiError(AtomError):
    """Device answered with an unexpected error."""


def _error_text(body: Any, fallback: str) -> str:
    if isinstance(body, dict) and isinstance(body.get("error"), str):
        return body["error"]
    return fallback


class AtomClient:
    """REST + WebSocket client for one ATOM controller."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int = 80,
        token: str | None = None,
    ) -> None:
        self._session = session
        self.host = host
        self.port = port
        self.token = token
        self._ws: AtomWebSocket | None = None
        # One REST request in flight at a time (see "Socket budget" above).
        self._rest_lock = asyncio.Lock()
        # Refuses all other requests while firmware is installed (see "Firmware installs").
        self.paused = False

    # ------------------------------------------------------------------ REST

    @property
    def base_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}" if self.port != 80 else f"http://{host}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        auth: bool = True,
    ) -> Any:
        headers: dict[str, str] = {"Connection": "close"}
        if auth:
            if not self.token:
                raise AtomAuthError("No API token")
            headers["X-API-Token"] = self.token
        async with self._rest_lock:
            if self.paused:  # checked here, so requests that were queued are refused too
                raise AtomConnectionError("a firmware update is being installed")
            return await self._send(method, path, headers, json=json_body)

    async def _send(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        *,
        timeout: aiohttp.ClientTimeout = REQUEST_TIMEOUT,
        **body_args: Any,
    ) -> Any:
        try:
            async with self._session.request(
                method,
                f"{self.base_url}{path}",
                headers=headers,
                timeout=timeout,
                **body_args,
            ) as resp:
                # A name cut off in the middle of a character isn't valid UTF-8.
                text = await resp.text(errors="replace")
                try:
                    body: Any = json.loads(text) if text else {}
                except ValueError:
                    body = text
                if resp.status in (401, 403):
                    raise AtomAuthError(_error_text(body, f"HTTP {resp.status}"))
                if resp.status == 429:
                    raise AtomRateLimitError(_error_text(body, "Too many attempts"))
                if resp.status >= 400:
                    raise AtomApiError(
                        f"{method} {path}: HTTP {resp.status} {_error_text(body, str(body)[:120])}"
                    )
                return body
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise AtomConnectionError(f"{method} {path}: {err!r}") from err

    async def get(self, path: str) -> Any:
        return await self._request("GET", path)

    async def post(self, path: str, body: Any | None = None) -> Any:
        # The firmware rejects empty bodies on several POST routes (content_len <= 0
        # → 400), so always send at least "{}".
        return await self._request("POST", path, json_body=body if body is not None else {})

    # Unauthenticated
    async def get_version(self) -> dict[str, Any]:
        return await self._request("GET", "/api/version", auth=False)

    async def login(self, password: str) -> str:
        body = await self._request(
            "POST", "/api/auth/login", json_body={"password": password}, auth=False
        )
        return self._take_token(body)

    async def pair(self, pin: str) -> str:
        body = await self._request("POST", "/api/pair", json_body={"pin": pin}, auth=False)
        return self._take_token(body)

    def _take_token(self, body: Any) -> str:
        token = body.get("token") if isinstance(body, dict) else None
        if not isinstance(token, str) or len(token) != 64:
            raise AtomApiError("Device returned no token")
        self.token = token
        return token

    # Authenticated reads
    async def get_system(self) -> dict[str, Any]:
        return await self.get("/api/system")

    async def get_outputs(self) -> dict[str, Any]:
        return await self.get("/api/outputs")

    async def get_sensors(self) -> dict[str, Any]:
        return await self.get("/api/sensors")

    async def get_config(self) -> dict[str, Any]:
        return await self.get("/api/config")

    async def get_rain_delay(self) -> dict[str, Any]:
        return await self.get("/api/rain-delay")

    async def get_faults(self) -> dict[str, Any]:
        return await self.get("/api/faults")

    async def get_sequence(self) -> dict[str, Any]:
        return await self.get("/api/sequence")

    # Authenticated actions
    async def set_rain_delay(self, hours: int) -> None:
        await self.post("/api/rain-delay", {"hours": int(hours)})

    async def clear_faults(self, zone: int | None = None) -> None:
        """Clear one zone's fault (0-based) or everything (also INA226 + guard latches)."""
        await self.post("/api/faults/clear", {} if zone is None else {"zone": zone + 1})

    async def ack_alarms(self) -> None:
        await self.post("/api/alarms/ack")

    async def run_program(self, steps: list[tuple[int, int]]) -> None:
        """Run a zone sequence. ``steps`` = [(zone 0-based, duration_sec), …]."""
        await self.post(
            "/api/sequence/run",
            {"steps": [{"zone": z, "duration_sec": d} for z, d in steps]},
        )

    async def stop_program(self) -> None:
        await self.post("/api/sequence/stop")

    async def refresh_weather(self) -> None:
        await self.post("/api/weather/refresh")

    async def reboot(self) -> None:
        await self.post("/api/system/reboot")

    async def install_firmware(
        self, image: bytes, on_progress: Callable[[int], None] | None = None
    ) -> None:
        """Upload a signed image; the device checks it, then reboots into it.

        Leaves ``paused`` set after a successful upload, because the device must be left
        alone while it restarts. The caller clears it. On failure it is cleared here.

        Raises AtomApiError if the device refuses the image. If the connection drops once
        the whole image has been sent, the outcome is unknown rather than failed (the
        reboot can cut the answer off), so that counts as sent: check the version after.
        """
        if not self.token:
            raise AtomAuthError("No API token")
        sent = 0

        async def chunks() -> AsyncIterator[bytes]:
            nonlocal sent
            for start in range(0, len(image), INSTALL_CHUNK):
                chunk = image[start : start + INSTALL_CHUNK]
                yield chunk
                sent += len(chunk)
                if on_progress:
                    on_progress(sent * 100 // len(image))

        self.paused = True
        try:
            async with self._rest_lock:
                await self._send(
                    "POST",
                    "/ota",
                    {
                        "Connection": "close",
                        "X-API-Token": self.token,
                        "Content-Type": "application/octet-stream",
                        # The device needs the length up front; it can't take chunked bodies.
                        "Content-Length": str(len(image)),
                    },
                    timeout=INSTALL_TIMEOUT,
                    data=chunks(),
                )
        except AtomConnectionError as err:
            if sent < len(image):
                self.paused = False
                raise
            _LOGGER.debug("No answer after the firmware upload: %s", err)
        except BaseException:
            self.paused = False
            raise

    # ------------------------------------------------------------- WebSocket

    def websocket(
        self,
        on_message: Callable[[dict[str, Any]], None],
        on_connection: Callable[[bool], None] | None = None,
        on_auth_failed: Callable[[], Awaitable[None] | None] | None = None,
    ) -> AtomWebSocket:
        self._ws = AtomWebSocket(self, on_message, on_connection, on_auth_failed)
        return self._ws

    async def send_command(self, action: str, **fields: Any) -> None:
        if self._ws is None:
            raise AtomConnectionError("WebSocket not started")
        await self._ws.send(action, **fields)

    async def request_snapshot(self) -> None:
        """Ask for a fresh ``full_state`` without reconnecting.

        The firmware answers every valid auth frame — even on an already-authed
        socket — with ``auth_ok`` followed by ``full_state``.
        Used to heal state the device never pushes: remote-zone auto-stops and
        schedule-group changes made from other clients.
        """
        if self._ws is None:
            raise AtomConnectionError("WebSocket not started")
        await self._ws.send("auth", token=self.token)


class AtomWebSocket:
    """Persistent, self-reconnecting, authenticated /ws connection."""

    def __init__(
        self,
        client: AtomClient,
        on_message: Callable[[dict[str, Any]], None],
        on_connection: Callable[[bool], None] | None,
        on_auth_failed: Callable[[], Awaitable[None] | None] | None,
    ) -> None:
        self._client = client
        self._on_message = on_message
        self._on_connection = on_connection
        self._on_auth_failed = on_auth_failed
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._authed = False
        self._stopping = False
        self._send_lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._authed and self._ws is not None and not self._ws.closed

    def _set_connected(self, value: bool) -> None:
        if self._on_connection:
            try:
                self._on_connection(value)
            except Exception:  # noqa: BLE001 — never let a callback kill the loop
                _LOGGER.exception("ATOM ws connection callback failed")

    async def run(self) -> None:
        """Connect/reconnect forever until ``stop()`` (or the token is rejected)."""
        backoff = WS_BACKOFF_MIN
        while not self._stopping:
            try:
                await self._session_once()
                backoff = WS_BACKOFF_MIN  # clean close after a good session
            except AtomAuthError:
                _LOGGER.warning("ATOM %s rejected the API token on /ws", self._client.host)
                if self._on_auth_failed:
                    res = self._on_auth_failed()
                    if asyncio.iscoroutine(res):
                        await res
                return
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("ATOM %s ws dropped: %r", self._client.host, err)
            finally:
                was = self._authed
                self._authed = False
                self._ws = None
                if was:
                    self._set_connected(False)
            if self._stopping:
                return
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, WS_BACKOFF_MAX)

    async def _session_once(self) -> None:
        url = self._client.base_url.replace("http://", "ws://", 1) + "/ws"
        async with self._client._session.ws_connect(  # noqa: SLF001
            url, timeout=aiohttp.ClientWSTimeout(ws_close=5), autoping=True
        ) as ws:
            self._ws = ws
            await ws.send_json({"action": "auth", "token": self._client.token})
            # Wait for auth_ok. The device may first send auth_required (on connect)
            # — that's expected, keep reading.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + WS_AUTH_TIMEOUT
            while True:
                msg = await ws.receive(timeout=max(0.1, deadline - loop.time()))
                data = self._decode(msg)
                if data is None:
                    continue
                kind = data.get("type")
                if kind == "auth_ok":
                    break
                if kind == "auth_error":
                    raise AtomAuthError("WebSocket token rejected")
                # anything else before auth_ok (auth_required) is ignored

            self._authed = True
            self._set_connected(True)
            _LOGGER.debug("ATOM %s ws authenticated", self._client.host)

            keepalive = asyncio.get_running_loop().create_task(self._keepalive())
            try:
                await self._read_loop(ws)
            finally:
                keepalive.cancel()

    async def _keepalive(self) -> None:
        """Send a frame now and then so the device's LRU purge doesn't pick us."""
        while True:
            await asyncio.sleep(WS_KEEPALIVE_SEC)
            try:
                await self.send("ping")
            except AtomConnectionError:
                return

    async def _read_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while not self._stopping:
            data = self._decode(await ws.receive(timeout=WS_IDLE_TIMEOUT))
            if data is None:
                continue
            kind = data.get("type")
            if kind == "auth_ok":
                continue  # reply to a request_snapshot(); the full_state follows
            if kind == "auth_required":
                # Device lost our auth (e.g. slot recycled) — re-authenticate.
                await self.send("auth", token=self._client.token)
                continue
            if kind == "auth_error":
                raise AtomAuthError("WebSocket token rejected")
            try:
                self._on_message(data)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("ATOM ws message handler failed: %s", kind)

    @staticmethod
    def _decode(msg: aiohttp.WSMessage) -> dict[str, Any] | None:
        if msg.type in (
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSED,
            aiohttp.WSMsgType.CLOSING,
            aiohttp.WSMsgType.ERROR,
        ):
            raise AtomConnectionError(f"ws closed ({msg.type.name})")
        if msg.type != aiohttp.WSMsgType.TEXT:
            return None
        try:
            data = json.loads(msg.data)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def send(self, action: str, **fields: Any) -> None:
        if not self.connected or self._ws is None:
            raise AtomConnectionError("ATOM controller WebSocket is not connected")
        async with self._send_lock:
            try:
                await self._ws.send_json({"action": action, **fields})
            except (aiohttp.ClientError, ConnectionResetError, RuntimeError) as err:
                raise AtomConnectionError(f"ws send failed: {err!r}") from err

    async def stop(self) -> None:
        self._stopping = True
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
