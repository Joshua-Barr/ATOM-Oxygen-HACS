"""Coordinator: REST poll backstop + live WebSocket push for one ATOM controller.

Update model
------------
* The WebSocket is the primary feed: ``full_state`` on (re)auth, then ``zone_state``,
  ``sensor_data`` (≈2 s heartbeat), ``accessory_state``, ``remote_zone_state``,
  ``event``, ``clock`` and ``config_update`` pushes. Each one mutates ``self.data``
  in place and calls ``async_update_listeners()``.
  (Not ``async_set_updated_data`` — that reschedules the poll timer, and with a 2 s
  heartbeat the REST poll would never run.)
* The REST poll (``SCAN_INTERVAL``) covers what the device never pushes: rain delay,
  faults, sequencer, io_mode/system — and zones/sensors too while the socket is down.
* Changes the entity set depends on (sensor types, accessory mask, remote zones)
  trigger a config-entry reload so platforms rebuild cleanly.
* While firmware is installed both feeds stop and the last known state stays up.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    AtomAuthError,
    AtomClient,
    AtomConnectionError,
    AtomError,
    AtomWebSocket,
)
from .const import (
    DEFAULT_RUN_MIN,
    DOMAIN,
    EVENT_DEVICE_EVENT,
    NUM_GROUPS,
    SCAN_INTERVAL,
    SNAPSHOT_INTERVAL,
    WS_EMERGENCY_STOP,
)

_LOGGER = logging.getLogger(__name__)

# After a firmware upload the device restarts and must be left alone until it has confirmed
# the new version (~4 s to boot plus 12 s on trial). Then give Wi-Fi time to come back.
INSTALL_QUIET_SEC = 30
INSTALL_RETURN_SEC = 180
INSTALL_POLL_SEC = 5

type AtomConfigEntry = ConfigEntry[AtomCoordinator]


@dataclass
class ZoneState:
    channel: int
    name: str = ""
    active: bool = False
    run_time_sec: int = 0
    remaining_sec: int = 0
    ends_at: datetime | None = None
    soaking: bool = False
    seq: bool = False


@dataclass
class RemoteZoneState:
    index: int
    name: str = ""
    active: bool = False
    remaining_sec: int = 0
    ends_at: datetime | None = None
    node_addr: int = 0
    node_channel: int = 0


@dataclass
class SensorState:
    channel: int
    type: int
    value: float | None = None
    units: str = ""
    alarm_high: bool = False
    alarm_low: bool = False
    calibrated: bool = False


@dataclass
class AtomData:
    system: dict[str, Any] = field(default_factory=dict)
    zones: dict[int, ZoneState] = field(default_factory=dict)
    remote_zones: dict[int, RemoteZoneState] = field(default_factory=dict)
    sensors: dict[int, SensorState] = field(default_factory=dict)
    accessories: list[int] = field(default_factory=list)  # DC PWM duty 0-100
    accessories_available: bool = False
    accessory_mask: int = 0  # zone channels repurposed as on/off accessories
    master_active: bool = False
    safety_enabled: bool = True
    hw_config_fault: bool = False
    overcurrent_fault: bool = False
    current_sense_ok: bool = False
    rail_current_ma: float | None = None
    rail_bus_mv: float | None = None
    group_enabled: list[bool] = field(default_factory=list)
    group_labels: list[str] = field(default_factory=list)
    clock_valid: bool = False
    last_skip: dict[str, Any] | None = None
    guard: dict[str, Any] = field(default_factory=dict)
    rain_delay_remaining_sec: int = 0
    faults: dict[str, Any] = field(default_factory=dict)
    sequence: dict[str, Any] = field(default_factory=dict)
    last_event: dict[str, Any] | None = None
    ws_connected: bool = False

    @property
    def io_mode(self) -> bool:
        return bool(self.system.get("io_mode"))

    def zone_fault(self, channel: int) -> str | None:
        for z in self.faults.get("zones", []) or []:
            if z.get("zone") == channel + 1 and z.get("fault_mask"):
                return z.get("fault") or "fault"
        return None

    def zone_guard_reason(self, channel: int) -> str | None:
        for z in self.guard.get("zones", []) or []:
            if z.get("zone") == channel + 1:
                return z.get("reason")
        return None


def _ends_at(remaining: int) -> datetime | None:
    return dt_util.utcnow() + timedelta(seconds=remaining) if remaining > 0 else None


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


class AtomCoordinator(DataUpdateCoordinator[AtomData]):
    """Owns the client, the socket and the shared state for one config entry."""

    config_entry: AtomConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: AtomConfigEntry, client: AtomClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {client.host}",
            update_interval=SCAN_INTERVAL,
        )
        self.client = client
        self._state = AtomData()
        self._ws: AtomWebSocket | None = None
        self._ws_task: asyncio.Task | None = None
        # Entity-set fingerprint taken at setup; a change → reload the entry.
        self._shape: tuple | None = None
        # Duration used when a valve is opened without one (valve.open, dashboards).
        # Owned by the "Manual run duration" number entity, which restores it.
        self.default_run_sec: int = DEFAULT_RUN_MIN * 60
        self._last_snapshot = 0.0  # monotonic time of the last full_state
        self._installing = False
        self._closed = False

    # ------------------------------------------------------------- lifecycle

    async def _async_setup(self) -> None:
        """One-shot initial fetch so platforms see the full device shape up front."""
        try:
            system, outputs, sensors, config = await asyncio.gather(
                self.client.get_system(),
                self.client.get_outputs(),
                self.client.get_sensors(),
                self.client.get_config(),
            )
        except AtomAuthError as err:
            raise self._translated(ConfigEntryAuthFailed, err) from err
        except AtomError as err:
            raise self._translated(UpdateFailed, err) from err

        s = self._state
        s.system = system
        self._apply_config(config)
        self._apply_outputs(outputs)
        for item in sensors.get("sensors", []):
            ch = item.get("channel")
            if isinstance(ch, int):
                s.sensors[ch] = SensorState(
                    channel=ch,
                    type=int(item.get("type", 0xFF)),
                    value=_num(item.get("value")),
                    units=item.get("units") or "",
                    calibrated=bool(item.get("calibrated")),
                )
        self._shape = self._fingerprint()

    async def _async_update_data(self) -> AtomData:
        s = self._state
        if self._installing:
            return s
        try:
            calls = [
                self.client.get_system(),
                self.client.get_rain_delay(),
                self.client.get_faults(),
                self.client.get_sequence(),
            ]
            if not s.ws_connected:
                calls += [self.client.get_outputs(), self.client.get_sensors()]
            results = await asyncio.gather(*calls)
        except AtomAuthError as err:
            raise self._translated(ConfigEntryAuthFailed, err) from err
        except AtomError as err:
            if self._installing:  # this poll was queued when the install began
                return s
            raise self._translated(UpdateFailed, err) from err

        s.system, rain, faults, seq = results[:4]
        s.rain_delay_remaining_sec = int(rain.get("remaining_sec") or 0)
        s.faults = faults
        s.sequence = seq
        if len(results) > 4:
            self._apply_outputs(results[4])
            for item in results[5].get("sensors", []):
                self._apply_sensor(item.get("channel"), item)
        elif self._snapshot_due():
            try:
                await self.client.request_snapshot()
            except AtomConnectionError as err:
                _LOGGER.debug("snapshot request failed: %s", err)
        # Pushed zone updates don't say which zone the program owns, so take it from here.
        owned = seq.get("current_zone") if seq.get("running") else None
        for zone in s.zones.values():
            zone.seq = zone.channel == owned
        return s

    def _snapshot_due(self) -> bool:
        """Whether to re-pull full_state over the socket.

        The firmware pushes nothing for remote-zone auto-stops (run time up,
        sensor guard, MQTT stops) or for schedule-group/label changes made by other
        clients, and no REST route reports either. Re-pull when a remote zone is
        past its deadline, and every SNAPSHOT_INTERVAL regardless.
        """
        if time.monotonic() - self._last_snapshot >= SNAPSHOT_INTERVAL.total_seconds():
            return True
        now = dt_util.utcnow()
        return any(
            rz.active and rz.ends_at is not None and now >= rz.ends_at
            for rz in self._state.remote_zones.values()
        )

    def start_websocket(self) -> None:
        self._ws = self.client.websocket(
            self._handle_ws_message, self._handle_ws_connection, self._handle_ws_auth_failed
        )
        self._ws_task = self.config_entry.async_create_background_task(
            self.hass, self._ws.run(), f"{DOMAIN}_ws_{self.client.host}"
        )

    async def _stop_websocket(self) -> None:
        if self._ws is not None:
            await self._ws.stop()
        if self._ws_task is not None:
            self._ws_task.cancel()

    async def async_shutdown(self) -> None:
        self._closed = True
        await self._stop_websocket()
        await super().async_shutdown()

    # ------------------------------------------------------------ commands

    def _translated[E: HomeAssistantError](self, kind: type[E], err: AtomError) -> E:
        """Build ``kind`` for a client error, with its message from strings.json."""
        placeholders = {"host": self.client.host}
        if isinstance(err, AtomAuthError):
            key = "invalid_auth"
        else:
            key = "cannot_connect" if isinstance(err, AtomConnectionError) else "request_failed"
            placeholders["error"] = str(err)
        return kind(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders=placeholders,
        )

    async def async_send(self, action: str, **fields: Any) -> None:
        """Send a WS command; surface a clear error if the socket is down."""
        try:
            await self.client.send_command(action, **fields)
        except AtomConnectionError as err:
            raise self._translated(HomeAssistantError, err) from err

    async def async_stop_all(self) -> None:
        """Stop the running program, then every output.

        The outputs are stopped even if the program can't be.
        """
        if self._state.sequence.get("running"):
            try:
                await self.client.stop_program()
            except AtomError as err:
                _LOGGER.warning("stop_program before stop-all failed: %s", err)
        await self.async_send(WS_EMERGENCY_STOP)
        await self.async_request_refresh()

    async def async_call(self, coro, *, refresh: bool = True) -> Any:
        """Run a REST action, translate errors, then refresh."""
        try:
            result = await coro
        except AtomAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise self._translated(HomeAssistantError, err) from err
        except AtomError as err:
            raise self._translated(HomeAssistantError, err) from err
        if refresh:
            await self.async_request_refresh()
        return result

    # ------------------------------------------------------------ firmware

    def raise_if_watering(self) -> None:
        """Refuse an install that would cut watering short.

        The device doesn't check this itself: it restarts as soon as the image is in.
        """
        s = self._state
        if (
            any(z.active or z.soaking for z in s.zones.values())
            or any(rz.active for rz in s.remote_zones.values())
            or s.sequence.get("running")
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="firmware_watering"
            )

    async def async_install_firmware(
        self, image: bytes, version: str, on_progress: Callable[[int], None]
    ) -> None:
        """Send an image to the device and see it through to running ``version``."""
        self.raise_if_watering()
        self._installing = True
        try:
            await self._stop_websocket()
            try:
                await self.client.install_firmware(image, on_progress)
            except AtomAuthError as err:
                self.config_entry.async_start_reauth(self.hass)
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="firmware_rejected",
                    translation_placeholders={"error": str(err)},
                ) from err
            except AtomConnectionError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="firmware_upload_failed"
                ) from err
            except AtomError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="firmware_rejected",
                    translation_placeholders={"error": str(err)},
                ) from err

            await asyncio.sleep(INSTALL_QUIET_SEC)
            self.client.paused = False
            self._state.system = await self._async_wait_for_device()
        finally:
            self.client.paused = False
            self._installing = False
            if not self._closed:
                self.start_websocket()
                self.async_update_listeners()

        if (running := self._state.system.get("firmware_version")) != version:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="firmware_not_applied",
                translation_placeholders={"version": str(running)},
            )

    async def _async_wait_for_device(self) -> dict[str, Any]:
        end = time.monotonic() + INSTALL_RETURN_SEC
        while True:
            try:
                return await self.client.get_system()
            except AtomError as err:
                if time.monotonic() >= end:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN, translation_key="firmware_no_reply"
                    ) from err
            await asyncio.sleep(INSTALL_POLL_SEC)

    async def async_set_rain_delay(self, hours: int) -> None:
        """Set the rain delay and show it straight away.

        The device has no push for rain delay and request_refresh is debounced
        (up to 10 s), so mirror the accepted value locally; the poll then confirms.
        """
        await self.async_call(self.client.set_rain_delay(hours), refresh=False)
        self._state.rain_delay_remaining_sec = max(0, min(168, int(hours))) * 3600
        self.async_update_listeners()
        await self.async_request_refresh()

    # ------------------------------------------------------- WS dispatch

    @callback
    def _handle_ws_connection(self, connected: bool) -> None:
        self._state.ws_connected = connected
        if self.data is not None:
            self.async_update_listeners()

    async def _handle_ws_auth_failed(self) -> None:
        self.config_entry.async_start_reauth(self.hass)

    @callback
    def _handle_ws_message(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        s = self._state
        if kind == "full_state":
            self._apply_full_state(msg)
            self._last_snapshot = time.monotonic()
        elif kind == "zone_state":
            self._apply_zone(msg)
        elif kind == "remote_zone_state":
            idx = msg.get("index")
            rz = s.remote_zones.get(idx) if isinstance(idx, int) else None
            if rz is not None:
                rz.active = bool(msg.get("active"))
                rz.remaining_sec = int(msg.get("remaining_sec") or 0)
                rz.ends_at = _ends_at(rz.remaining_sec) if rz.active else None
        elif kind == "accessory_state":
            ch, duty = msg.get("channel"), msg.get("duty")
            if isinstance(ch, int) and 0 <= ch < len(s.accessories):
                s.accessories[ch] = int(duty or 0)
        elif kind == "sensor_data":
            for item in msg.get("sensors", []):
                self._apply_sensor(item.get("ch"), item)
            self._apply_flags(msg)
        elif kind == "clock":
            s.clock_valid = bool(msg.get("clock_valid"))
        elif kind == "event":
            s.last_event = {
                "severity": msg.get("severity"),
                "message": msg.get("message"),
                "time": dt_util.utcnow().isoformat(),
            }
            self.hass.bus.async_fire(
                EVENT_DEVICE_EVENT,
                {
                    "device_id": self.config_entry.unique_id,
                    "severity": msg.get("severity"),
                    "message": msg.get("message"),
                },
            )
        elif kind == "config_update":
            names = msg.get("zone_names")
            if isinstance(names, list):
                for i, n in enumerate(names):
                    if i in s.zones and isinstance(n, str):
                        s.zones[i].name = n
            types = msg.get("sensor_types")
            if isinstance(types, list):
                for i, t in enumerate(types):
                    if i in s.sensors and isinstance(t, int):
                        s.sensors[i].type = t
            # accessory_mask / remote zones aren't in the push — re-read config.
            self.config_entry.async_create_background_task(
                self.hass, self._async_reload_config(), f"{DOMAIN}_config_reload"
            )
        else:
            return  # lora, schedules, auth_* … nothing to update

        self._check_shape()
        if self.data is not None:
            self.async_update_listeners()

    async def _async_reload_config(self) -> None:
        try:
            self._apply_config(await self.client.get_config())
        except AtomError as err:
            _LOGGER.debug("config re-read failed: %s", err)
            return
        self._check_shape()
        self.async_update_listeners()

    # ------------------------------------------------------- state apply

    def _apply_config(self, cfg: dict[str, Any]) -> None:
        s = self._state
        s.accessory_mask = int(cfg.get("accessory_mask") or 0)
        names = cfg.get("zone_names") or []
        for i, n in enumerate(names):
            if isinstance(n, str):
                s.zones.setdefault(i, ZoneState(channel=i)).name = n
        for rz in cfg.get("remote_zones") or []:
            idx = rz.get("index")
            if not isinstance(idx, int):
                continue
            # Same filter as the controller's full state: configured node and enabled bit 0 set.
            if rz.get("node_addr") and int(rz.get("enabled") or 0) & 0x01:
                r = s.remote_zones.setdefault(idx, RemoteZoneState(index=idx))
                r.name = rz.get("name") or r.name
                r.node_addr = int(rz.get("node_addr") or 0)
                r.node_channel = int(rz.get("node_channel") or 0)
            else:
                s.remote_zones.pop(idx, None)
        types = cfg.get("sensor_types")
        if isinstance(types, list):
            for i, t in enumerate(types):
                if i in s.sensors and isinstance(t, int):
                    s.sensors[i].type = t

    def _apply_outputs(self, out: dict[str, Any]) -> None:
        s = self._state
        for z in out.get("zones", []):
            self._apply_zone(z)
        duties = out.get("accessories") or []
        s.accessories = [int(d.get("duty", 0) if isinstance(d, dict) else d) for d in duties]
        s.accessories_available = bool(out.get("accessories_available"))
        s.master_active = bool(out.get("master_active"))
        self._apply_flags(out)

    def _apply_full_state(self, msg: dict[str, Any]) -> None:
        s = self._state
        self._apply_outputs(msg)
        s.safety_enabled = bool(msg.get("safety_enabled", True))
        seen: set[int] = set()
        for rz in msg.get("remote_zones", []):
            idx = rz.get("index")
            if not isinstance(idx, int):
                continue
            seen.add(idx)
            r = s.remote_zones.setdefault(idx, RemoteZoneState(index=idx))
            r.name = rz.get("name") or r.name
            r.active = bool(rz.get("active"))
            r.remaining_sec = int(rz.get("remaining_sec") or 0)
            r.ends_at = _ends_at(r.remaining_sec) if r.active else None
            r.node_addr = int(rz.get("node_addr") or 0)
            r.node_channel = int(rz.get("node_channel") or 0)
        for idx in list(s.remote_zones):
            if idx not in seen:
                del s.remote_zones[idx]
        ge, gl = msg.get("group_enabled"), msg.get("group_labels")
        if isinstance(ge, list):
            s.group_enabled = [bool(x) for x in ge[:NUM_GROUPS]]
        if isinstance(gl, list):
            s.group_labels = [str(x) for x in gl[:NUM_GROUPS]]
        s.clock_valid = bool(msg.get("clock_valid"))
        s.last_skip = msg.get("last_skip")

    def _apply_zone(self, z: dict[str, Any]) -> None:
        ch = z.get("channel")
        if not isinstance(ch, int):
            return
        zs = self._state.zones.setdefault(ch, ZoneState(channel=ch))
        zs.active = bool(z.get("active"))
        zs.run_time_sec = int(z.get("run_time_sec") or 0)
        # The polled list has no countdown: a zone still running keeps its last one.
        if "remaining_sec" in z or not zs.active:
            zs.remaining_sec = int(z.get("remaining_sec") or 0)
            zs.ends_at = _ends_at(zs.remaining_sec) if zs.active else None
        zs.soaking = bool(z.get("soaking"))
        # Only the full state says whether a program owns the zone (see also the poll).
        if "seq" in z:
            zs.seq = bool(z["seq"])
        elif not zs.active and not zs.soaking:
            zs.seq = False
        name = z.get("zone_name")
        if isinstance(name, str) and name:  # most transition broadcasts send ""
            zs.name = name

    def _apply_sensor(self, ch: Any, item: dict[str, Any]) -> None:
        if not isinstance(ch, int):
            return
        ss = self._state.sensors.get(ch)
        if ss is None:
            return
        ss.value = _num(item.get("value"))
        ss.units = item.get("units") or ss.units
        # Polled readings have no alarm flags; that doesn't mean the alarm is over.
        if "alarm_high" in item:
            ss.alarm_high = bool(item["alarm_high"])
        if "alarm_low" in item:
            ss.alarm_low = bool(item["alarm_low"])
        if "type" in item and isinstance(item["type"], int):
            ss.type = item["type"]

    def _apply_flags(self, msg: dict[str, Any]) -> None:
        s = self._state
        for key in ("hw_config_fault", "overcurrent_fault", "current_sense_ok"):
            if key in msg:
                setattr(s, key, bool(msg[key]))
        if "rail_current_ma" in msg:
            s.rail_current_ma = _num(msg["rail_current_ma"])
        if "rail_bus_mv" in msg:
            s.rail_bus_mv = _num(msg["rail_bus_mv"])
        if isinstance(msg.get("sensor_guard"), dict):
            s.guard = msg["sensor_guard"]

    # ---------------------------------------------------- structure change

    def _fingerprint(self) -> tuple:
        s = self._state
        return (
            tuple(sorted(s.zones)),
            s.accessory_mask,
            tuple(sorted((ch, ss.type) for ch, ss in s.sensors.items())),
            tuple(sorted(s.remote_zones)),
            s.accessories_available,
        )

    def _check_shape(self) -> None:
        if self._shape is None:
            return
        shape = self._fingerprint()
        if shape != self._shape:
            _LOGGER.info("ATOM %s hardware/config shape changed — reloading", self.client.host)
            self._shape = shape  # don't schedule twice
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
