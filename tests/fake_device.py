"""Fake ATOM controller: a small simulator of the firmware's local API.

Payload shapes follow the controller firmware. It covers what the integration uses, not
the whole API.
Deliberately faithful quirks:
  * /ws sends auth_required on connect, rejects commands until authed, and answers
    every valid auth frame with auth_ok + full_state (even when already authed).
  * Remote-zone auto-stops are NOT broadcast, and
    set_group_enabled is not broadcast either.
  * Unknown WS actions (e.g. "ping") are silently ignored.
  * Login is rate-limited to one attempt per 2 s.
  * POST /ota needs a Content-Length, refuses bad images with plain-text errors, and
    restarts the device. While the new firmware is on trial after the restart, any request
    makes the device fall back to the old version (the worst case seen on real hardware).

Unit tests use the default (minimal) device. For a hands-on run with Home Assistant:

    python3 fake_device.py --demo --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import random
import time
from typing import Any

from aiohttp import WSMsgType, web

TOKEN = "a" * 64
PASSWORD = "correct-horse"
PIN = "123456"
DEVICE_ID = "1a2b3c"

NUM_ZONES = 12
NUM_SENSORS = 4
REMOTE_ZONES = 36

NEW_FIRMWARE = "1.1.0"

DEMO_ZONE_NAMES = [
    "Front lawn", "Back lawn", "Veggie beds", "Drip line", "Side path", "Orchard",
    "Pots", "Native strip", "Verge", "Courtyard", "Greenhouse", "Pump relay",
]


def firmware_image(version: str = NEW_FIRMWARE, *, signed: bool = True, size: int = 200_000) -> bytes:
    """A stand-in for a signed image: right first byte, then what the fake device reads."""
    head = json.dumps({"version": version, "signed": signed}).encode()
    return (b"\xe9" + head + b"\n").ljust(size, b"\0")


class FakeDevice:
    def __init__(self, demo: bool = False) -> None:
        self.demo = demo
        self.commands: list[dict] = []
        self.zones = [
            {"channel": i, "active": False, "run_time_sec": 0} for i in range(NUM_ZONES)
        ]
        self.zone_names = list(DEMO_ZONE_NAMES) if demo else [""] * NUM_ZONES
        self._deadline: dict[int, float] = {}  # channel -> monotonic stop time (0 = none)
        self._started: dict[int, float] = {}
        # Zone 12 is an accessory-role output (pump relay) in the demo.
        self.accessory_mask = (1 << 11) if demo else 0
        self.accessories_available = demo
        self.duty = [0] * 6
        # sensor_types: flow, soil, pressure, voltage (ch4 = supply sense on rev8)
        self.sensor_types = [0, 1, 3, 4] if demo else [0, 1, 2, 0xFF]
        self.remote_cfg = [
            {"index": i, "node_addr": 0, "node_channel": 0, "enabled": False,
             "max_run_sec": 3600, "name": ""}
            for i in range(REMOTE_ZONES)
        ]
        if demo:
            self.remote_cfg[0].update(node_addr=0x4944, node_channel=1, enabled=True,
                                      name="Back paddock")
        self.remote_active: dict[int, float] = {}  # index -> monotonic stop (0 = none)
        self.group_enabled = [True, True, False, True]
        self.group_labels = ["Lawns", "Gardens", "", "Drip"]
        self.io_mode = False
        self.rain_until = 0.0  # monotonic
        self.seq: dict[str, Any] = {"running": False}
        self._seq_task: asyncio.Task | None = None
        self._last_login = 0.0
        self._boot = time.monotonic()
        self.ws_clients: list[web.WebSocketResponse] = []
        self._authed: set[int] = set()
        self.inflight = 0
        self.max_inflight = 0
        self.connection_headers: list[str | None] = []
        self._ticker: asyncio.Task | None = None
        # Firmware install (see the module docstring)
        self.firmware = "1.0.0"
        self.rolled_back = False
        self.offline_sec, self.trial_sec = 4.0, 12.0
        self.drop_ota_answer = False
        self._previous: str | None = None
        self._online_at = self._trial_until = 0.0

        self.app = web.Application(middlewares=[self._boot_gate], client_max_size=4 * 1024**2)
        r = self.app.router
        r.add_post("/ota", self.ota)
        # Stand-ins for the files ATOM publishes, for the smoke test.
        r.add_get("/firmware.json", self.published_feed)
        r.add_get("/firmware.bin", self.published_image)
        r.add_get("/api/version", self.version)
        r.add_post("/api/auth/login", self.login)
        r.add_post("/api/pair", self.pair)
        for path, fn in (
            ("/api/system", self.system),
            ("/api/outputs", self.outputs),
            ("/api/sensors", self.sensors),
            ("/api/config", self.config),
            ("/api/rain-delay", self.rain_delay),
            ("/api/faults", self.faults),
            ("/api/sequence", self.sequence),
        ):
            r.add_get(path, self.authed(fn))
        for path, fn in (
            ("/api/rain-delay", self.set_rain_delay),
            ("/api/faults/clear", self.ok),
            ("/api/alarms/ack", self.ok),
            ("/api/weather/refresh", self.ok),
            ("/api/system/reboot", self.reboot),
            ("/api/sequence/run", self.sequence_run),
            ("/api/sequence/stop", self.sequence_stop),
        ):
            r.add_post(path, self.authed(fn))
        r.add_get("/ws", self.ws)
        self.app.on_startup.append(self._on_startup)
        self.app.on_cleanup.append(self._on_cleanup)

    # ------------------------------------------------------------- firmware

    @web.middleware
    async def _boot_gate(self, req: web.Request, handler):
        now = time.monotonic()
        if req.path.startswith("/firmware."):
            return await handler(req)  # not served by the device
        if now < self._online_at:
            req.transport.close()
            raise ConnectionResetError
        if now < self._trial_until and self._previous:
            self.firmware, self._previous, self.rolled_back = self._previous, None, True
        return await handler(req)

    async def ota(self, req: web.Request):
        def refuse(text: str):
            return web.Response(status=400, text=text)

        if req.headers.get("X-API-Token") != TOKEN:
            return web.json_response({"error": "Unauthorized"}, status=401)
        if req.content_length is None:
            return refuse("Invalid firmware size")
        image = await req.read()
        if image[0] != 0xE9:
            return refuse("Not a firmware image (bad header).")
        info = json.loads(image[1 : image.index(b"\n")])
        if not info["signed"]:
            return refuse("Firmware signature invalid")
        self._previous, self.firmware = self.firmware, info["version"]
        now = self._boot = time.monotonic()
        self._online_at = now + self.offline_sec
        self._trial_until = self._online_at + self.trial_sec
        for i in range(NUM_ZONES):  # a restart drops every output
            self.zones[i]["active"] = False
        asyncio.ensure_future(self.drop_ws())
        if self.drop_ota_answer:
            req.transport.close()
        return web.json_response({"status": "ok", "message": "Update complete. Rebooting..."})

    async def published_feed(self, req: web.Request):
        image = firmware_image(size=1_900_000)
        base = f"http://{req.host}"
        return web.Response(text=json.dumps({"schema": 1, "boards": {"oxygen": {
            "version": NEW_FIRMWARE, "url": f"{base}/notes", "summary": "Test release",
            "image": {"url": f"{base}/firmware.bin", "sha256": hashlib.sha256(image).hexdigest()},
        }}}))

    async def published_image(self, _req):
        return web.Response(body=firmware_image(size=1_900_000))

    # ------------------------------------------------------------- plumbing

    def authed(self, fn):
        async def handler(req: web.Request):
            # Socket-budget instrumentation: the real device has 4 sockets per server.
            self.connection_headers.append(req.headers.get("Connection"))
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
            try:
                await asyncio.sleep(0.02)  # make overlapping requests observable
                if req.headers.get("X-API-Token") != TOKEN:
                    return web.json_response({"error": "Unauthorized"}, status=401)
                body = await req.json() if req.can_read_body else {}
                result = fn(body) if not asyncio.iscoroutinefunction(fn) else await fn(body)
                return web.json_response(result)
            finally:
                self.inflight -= 1
        return handler

    async def _on_startup(self, _app) -> None:
        self._ticker = asyncio.get_running_loop().create_task(self._tick())

    async def _on_cleanup(self, _app) -> None:
        if self._ticker:
            self._ticker.cancel()
        if self._seq_task:
            self._seq_task.cancel()

    async def broadcast(self, msg: dict) -> None:
        for ws in list(self.ws_clients):
            if id(ws) in self._authed and not ws.closed:
                try:
                    await ws.send_json(msg)
                except ConnectionResetError:
                    pass

    def ok(self, _body) -> dict:
        return {"status": "ok"}

    # ------------------------------------------------------------- state

    def _remaining(self, ch: int) -> int:
        dl = self._deadline.get(ch, 0)
        return max(0, math.ceil(dl - time.monotonic())) if dl else 0

    def _run_time(self, ch: int) -> int:
        st = self._started.get(ch)
        return int(time.monotonic() - st) if st and self.zones[ch]["active"] else 0

    def _zone_obj(self, ch: int) -> dict:
        seq_owned = self.seq.get("running") and self.seq.get("current_zone") == ch
        return {
            "channel": ch,
            "active": self.zones[ch]["active"],
            "run_time_sec": self._run_time(ch),
            "remaining_sec": self._remaining(ch),
            "soaking": False,
            "seq": bool(seq_owned),
            "zone_name": self.zone_names[ch],
        }

    async def _set_zone(self, ch: int, on: bool, dur: int = 0) -> None:
        z = self.zones[ch]
        z["active"] = on
        now = time.monotonic()
        if on:
            self._started[ch] = now
            self._deadline[ch] = now + dur if dur > 0 else 0
        else:
            self._deadline.pop(ch, None)
            self._started.pop(ch, None)
        # transition broadcasts send zone_name ""
        await self.broadcast(
            {"type": "zone_state", "channel": ch, "active": on,
             "run_time_sec": 0, "remaining_sec": self._remaining(ch),
             "soaking": False, "zone_name": ""}
        )

    def _sensor_values(self) -> list[float]:
        t = time.monotonic()
        flowing = any(z["active"] for z in self.zones[:11])
        return [
            round(random.uniform(11.5, 12.5), 3) if flowing else 0.0,  # L/min
            round(38 + 4 * math.sin(t / 600) + random.uniform(-0.4, 0.4), 2),  # %
            round(310 + random.uniform(-3, 3), 1) if flowing else round(random.uniform(0, 2), 1),
            round(23.8 + random.uniform(-0.05, 0.05), 3),  # V supply sense
        ]

    _UNITS = {0: "L/min", 1: "%", 2: "mm", 3: "kPa", 4: "V", 5: "C", 6: "%RH", 7: "pulses", 8: "", 0xFF: ""}

    def _guard(self) -> dict:
        return {"warning": "", "zones": [], "latched": False, "last_stop": None}

    def _flags(self) -> dict:
        on = any(z["active"] for z in self.zones)
        return {
            "hw_config_fault": False,
            "current_sense_ok": True,
            "overcurrent_fault": False,
            "rail_current_ma": round(random.uniform(240, 260), 1) if on else round(random.uniform(18, 22), 1),
            "rail_bus_mv": round(random.uniform(23900, 24100)),
            "sensor_guard": self._guard(),
        }

    def full_state(self) -> dict:
        rz = []
        for c in self.remote_cfg:
            if c["node_addr"] and c["enabled"]:
                i = c["index"]
                stop = self.remote_active.get(i)
                rz.append({
                    "index": i, "name": c["name"], "active": stop is not None,
                    "run_time_sec": 0,
                    "remaining_sec": max(0, math.ceil(stop - time.monotonic())) if stop else 0,
                    "node_addr": c["node_addr"], "node_channel": c["node_channel"],
                })
        return {
            "type": "full_state",
            "zones": [self._zone_obj(i) for i in range(NUM_ZONES)],
            "remote_zones": rz,
            "master_active": any(z["active"] for z in self.zones),
            "safety_enabled": True,
            **self._flags(),
            "accessories": [{"channel": i, "duty": d} for i, d in enumerate(self.duty)],
            "accessories_available": self.accessories_available,
            "schedules": [],
            "group_enabled": list(self.group_enabled),
            "group_labels": list(self.group_labels),
            "clock_valid": True,
            "clock_hour": 6, "clock_minute": 30, "clock_dow": 5,
        }

    async def _tick(self) -> None:
        """2 s heartbeat (sensor_data) + run-deadline expiry, like the sensor task."""
        while True:
            await asyncio.sleep(2)
            now = time.monotonic()
            for ch, dl in list(self._deadline.items()):
                if dl and now >= dl and self.zones[ch]["active"]:
                    await self._set_zone(ch, False)
            for i, stop in list(self.remote_active.items()):
                if stop and now >= stop:
                    del self.remote_active[i]  # NO broadcast (firmware gap)
            vals = self._sensor_values()
            await self.broadcast({
                "type": "sensor_data",
                "timestamp": int((now - self._boot) * 1000),
                "sensors": [
                    {"ch": i, "raw": 0, "voltage": 0.0, "value": vals[i],
                     "units": self._UNITS.get(self.sensor_types[i], ""),
                     "alarm_high": False, "alarm_low": False}
                    for i in range(NUM_SENSORS)
                ],
                **self._flags(),
            })

    # -------------------------------------------------------------- REST

    async def version(self, _req):
        return web.json_response({
            "api_version": "1.0.0", "api_major": 1, "firmware_version": self.firmware,
            "product_name": "ATOM Oxygen MK.1", "model": "Oxygen MK.1",
            "device_id": DEVICE_ID, "base_path": "/api",
        })

    async def login(self, req: web.Request):
        now = time.monotonic()
        if now - self._last_login < 2.0:
            return web.json_response({"error": "Too many requests"}, status=429)
        self._last_login = now
        body = await req.json()
        if body.get("password") != PASSWORD:
            return web.json_response({"error": "Invalid password"}, status=401)
        return web.json_response({"token": TOKEN})

    async def pair(self, req: web.Request):
        body = await req.json()
        if body.get("pin") != PIN:
            return web.json_response({"error": "Invalid or expired PIN"}, status=403)
        return web.json_response({"token": TOKEN})

    def system(self, _b) -> dict:
        return {
            "api_version": "1.0.0", "firmware_version": self.firmware,
            "product_name": "ATOM Oxygen MK.1", "board": "oxygen", "device_id": DEVICE_ID,
            "device_name": "ATOM Front Garden" if self.demo else "ATOM",
            "mdns_host": f"atom-{DEVICE_ID}.local", "idf_version": "v5.3",
            "free_heap": random.randint(7_800_000, 7_900_000),
            "uptime_ms": int((time.monotonic() - self._boot) * 1000),
            "ota_partition": "ota_0", "ota_pending_verify": False,
            "ota_last_boot_rollback": self.rolled_back, "io_mode": self.io_mode,
        }

    def outputs(self, _b) -> dict:
        return {
            "zones": [
                {"channel": i, "active": z["active"], "run_time_sec": self._run_time(i)}
                for i, z in enumerate(self.zones)
            ],
            "master_active": any(z["active"] for z in self.zones),
            "accessories": list(self.duty),
            "accessories_available": self.accessories_available,
            **{k: v for k, v in self._flags().items() if k != "sensor_guard"},
        }

    def sensors(self, _b) -> dict:
        vals = self._sensor_values()
        return {"sensors": [
            {"channel": i, "type": self.sensor_types[i], "raw": 0, "voltage": 0.0,
             "value": vals[i], "units": self._UNITS.get(self.sensor_types[i], ""),
             "v_mean": 0.0, "v_std": 0.0, "stable": True, "pulse_mode": False,
             "pulses": 0, "calibrated": i == 0}
            for i in range(NUM_SENSORS)
        ]}

    def config(self, _b) -> dict:  # subset
        return {
            "device_name": "ATOM Front Garden" if self.demo else "ATOM",
            "wifi_password": "", "timezone_offset_min": 480,
            "accessory_mask": self.accessory_mask,
            "remote_zones": [dict(c) for c in self.remote_cfg],
            "zone_names": list(self.zone_names),
            "sensor_types": list(self.sensor_types),
        }

    def rain_delay(self, _b) -> dict:
        rem = max(0, math.ceil(self.rain_until - time.monotonic()))
        return {"active": rem > 0, "remaining_sec": rem}

    def set_rain_delay(self, body) -> dict:
        hours = max(0, min(168, int(body.get("hours", 0))))
        self.rain_until = time.monotonic() + hours * 3600
        return {"status": "ok"}

    def faults(self, _b) -> dict:
        return {"any_active": False, "zones": [
            {"zone": i + 1, "fault_mask": 0, "fault": "", "run_sec": 0, "detected_ms": 0}
            for i in range(NUM_ZONES)
        ]}

    def sequence(self, _b) -> dict:
        s = self.seq
        if not s.get("running"):
            return {"running": False, "step": 0, "total": 0, "current_zone": 0,
                    "elapsed_sec": 0, "remaining_sec": 0, "phase_remaining_sec": 0,
                    "soaking": False, "last_program": []}
        return {**s, "soaking": False, "last_program": []}

    async def sequence_run(self, body) -> dict:
        steps = [(int(s["zone"]), int(s["duration_sec"])) for s in body.get("steps", [])]
        if self._seq_task:
            self._seq_task.cancel()
        self._seq_task = asyncio.get_running_loop().create_task(self._run_steps(steps))
        return {"status": "ok", "steps": len(steps)}

    async def _run_steps(self, steps: list[tuple[int, int]]) -> None:
        try:
            for n, (zone, dur) in enumerate(steps, 1):
                self.seq = {"running": True, "step": n, "total": len(steps),
                            "current_zone": zone, "elapsed_sec": 0,
                            "remaining_sec": dur, "phase_remaining_sec": dur}
                await self._set_zone(zone, True, dur)
                await asyncio.sleep(dur)
                await self._set_zone(zone, False)
        finally:
            self.seq = {"running": False}

    def sequence_stop(self, _b) -> dict:
        if self._seq_task:
            self._seq_task.cancel()
            self._seq_task = None
        return {"status": "ok"}

    async def reboot(self, _b) -> dict:
        asyncio.get_running_loop().call_later(0.2, lambda: asyncio.ensure_future(self.drop_ws()))
        return {"status": "rebooting"}

    # ---------------------------------------------------------------- WS

    async def ws(self, req: web.Request):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        self.ws_clients.append(ws)
        await ws.send_json({"type": "auth_required"})
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await self._ws_command(ws, json.loads(msg.data))
        finally:
            self.ws_clients.remove(ws)
            self._authed.discard(id(ws))
        return ws

    async def _ws_command(self, ws: web.WebSocketResponse, data: dict) -> None:
        action = data.get("action")
        if action == "auth":
            if data.get("token") == TOKEN:
                self._authed.add(id(ws))
                await ws.send_json({"type": "auth_ok"})
                await ws.send_json(self.full_state())
            else:
                await ws.send_json({"type": "auth_error"})
            return
        if id(ws) not in self._authed:
            await ws.send_json({"type": "auth_required"})
            return
        self.commands.append(data)
        ch = data.get("channel")
        if action == "run_zone" and isinstance(ch, int) and 0 <= ch < NUM_ZONES:
            if self.accessory_mask >> ch & 1:
                return  # firmware refuses zone commands on accessory channels
            dur = int(data.get("duration_sec") or 0)
            if data.get("volume_l"):
                dur = 600  # stand-in for a closed-loop volume run
            await self._set_zone(ch, True, dur)
        elif action == "extend_zone" and isinstance(ch, int) and self.zones[ch]["active"]:
            dl = self._deadline.get(ch) or time.monotonic()
            self._deadline[ch] = dl + int(data.get("add_sec") or 0)
            await self.broadcast({**self._zone_obj(ch), "type": "zone_state", "zone_name": ""})
        elif action == "stop_zone" and isinstance(ch, int):
            await self._set_zone(ch, False)
        elif action in ("stop_all_zones", "emergency_stop", "stop_all"):
            for i, z in enumerate(self.zones):
                if z["active"]:
                    await self._set_zone(i, False)
            for i in list(self.remote_active):
                del self.remote_active[i]
            if action != "stop_all_zones":
                await self.broadcast({"type": "event", "severity": "warning",
                                      "message": "All outputs stopped"})
        elif action == "set_io_mode":
            self.io_mode = bool(data.get("enabled"))
        elif action == "set_accessory_channel" and isinstance(ch, int):
            if self.accessory_mask >> ch & 1:
                await self._set_zone(ch, bool(data.get("state")))
        elif action == "set_dc_pwm" and isinstance(ch, int) and 0 <= ch < 6:
            self.duty[ch] = max(0, min(100, int(data.get("duty") or 0)))
            await self.broadcast({"type": "accessory_state", "channel": ch, "duty": self.duty[ch]})
        elif action == "set_group_enabled":
            g = data.get("group")
            if isinstance(g, int) and 0 <= g < 4:
                self.group_enabled[g] = bool(data.get("enabled"))  # no broadcast (firmware)
        elif action == "run_remote_zone":
            i, dur = data.get("index"), int(data.get("duration_sec") or 0)
            if isinstance(i, int) and self.remote_cfg[i]["node_addr"]:
                self.remote_active[i] = time.monotonic() + dur if dur else 0
                await self.broadcast({"type": "remote_zone_state", "index": i,
                                      "active": True, "remaining_sec": dur})
        elif action == "stop_remote_zone":
            i = data.get("index")
            if isinstance(i, int):
                self.remote_active.pop(i, None)
                await self.broadcast({"type": "remote_zone_state", "index": i,
                                      "active": False, "remaining_sec": 0})
        # anything else ("ping", …) is ignored, as on the device

    async def drop_ws(self) -> None:
        for ws in list(self.ws_clients):
            await ws.close()


async def start(device: FakeDevice, host: str = "127.0.0.1", port: int = 0) -> tuple[web.AppRunner, int]:
    runner = web.AppRunner(device.app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
    return runner, port


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--demo", action="store_true", help="named zones, remote zone, accessories")
    args = ap.parse_args()

    async def _main():
        dev = FakeDevice(demo=args.demo)
        _, port = await start(dev, args.host, args.port)
        print(f"fake ATOM {DEVICE_ID} on http://{args.host}:{port} "
              f"(password {PASSWORD!r}, PIN {PIN})", flush=True)
        while True:
            await asyncio.sleep(30)
            if dev.commands:
                print("commands so far:", json.dumps(dev.commands[-5:]), flush=True)

    asyncio.run(_main())
