"""End-to-end smoke test: the integration inside a real Home Assistant (Docker).

Starts ghcr.io/home-assistant/home-assistant with custom_components/atom_irrigation
mounted, runs the fake controller (fake_device.py --demo) inside the same container,
then drives HA purely through its public REST + WebSocket APIs: onboarding, the
config flow, entity checks, service calls, diagnostics, reload — and scans the HA
log for errors from the integration.

    python tests/ha_smoke.py            # start, test, leave running
    python tests/ha_smoke.py --teardown # remove the container after

Needs Docker and aiohttp (host side). HA UI afterwards: http://localhost:8123
(user/password printed at the end).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

import aiohttp

HERE = pathlib.Path(__file__).resolve().parent
COMPONENT = HERE.parent / "custom_components" / "atom_irrigation"
CONTAINER = "atom-ha-smoke"
HA = "http://localhost:8123"
CLIENT_ID = f"{HA}/"
USER, PASSWORD = "atom", "atom-smoke-test"
DOMAIN = "atom_irrigation"

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}", flush=True)
    return ok


def docker(*args: str, check_rc: bool = True) -> str:
    res = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check_rc and res.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)}: {res.stderr.strip()}")
    return res.stdout + res.stderr


MARKER = ".atom-ha-smoke"  # only directories carrying this are ever wiped


def start_container(image: str, config_dir: pathlib.Path, reuse_config: bool) -> None:
    docker("rm", "-f", CONTAINER, check_rc=False)
    if config_dir.exists() and not reuse_config:
        if not (config_dir / MARKER).exists():
            raise SystemExit(f"{config_dir} wasn't created by this script — refusing to wipe it")
        shutil.rmtree(config_dir)
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / MARKER).write_text("created by tests/ha_smoke.py\n", encoding="utf-8")
    (config_dir / "configuration.yaml").write_text(
        "default_config:\n\n"
        "logger:\n  default: warning\n  logs:\n"
        "    custom_components.atom_irrigation: debug\n",
        encoding="utf-8",
    )
    # Look for firmware on the simulator instead of on GitHub. Only the address changes,
    # and that plain http is accepted.
    source = (COMPONENT / "firmware.py").read_text(encoding="utf-8")
    feed_url = next(ln.strip() for ln in source.splitlines() if "/firmware.json" in ln and "https://" in ln)
    patched = config_dir / "firmware_local.py"
    patched.write_text(
        source.replace(feed_url, '"http://127.0.0.1:8080/firmware.json"')
        .replace('startswith("https://")', 'startswith("http")'),
        encoding="utf-8",
    )
    docker(
        "run", "-d", "--name", CONTAINER, "-p", "8123:8123",
        "-e", "TZ=Australia/Perth",
        "-v", f"{config_dir}:/config",
        "-v", f"{COMPONENT}:/config/custom_components/{DOMAIN}:ro",
        "-v", f"{patched}:/config/custom_components/{DOMAIN}/firmware.py:ro",
        "-v", f"{HERE}:/fake:ro",
        image,
    )
    # Simulator inside the container, so HA reaches it at 127.0.0.1:8080.
    docker("exec", "-d", CONTAINER, "python3", "/fake/fake_device.py",
           "--demo", "--host", "127.0.0.1", "--port", "8080")


async def wait_http(session: aiohttp.ClientSession, url: str, timeout: float) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=3)) as r:
                if r.status < 500:
                    return
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass
        await asyncio.sleep(2)
    raise TimeoutError(f"{url} not up after {timeout}s")


class HAWs:
    """Tiny HA WebSocket API client."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self._id = 0
        self.events: list[dict] = []

    async def call(self, msg: dict) -> Any:
        self._id += 1
        mid = self._id
        await self.ws.send_json({"id": mid, **msg})
        while True:
            data = await self.ws.receive_json(timeout=30)
            if data.get("type") == "event":
                self.events.append(data["event"])
                continue
            if data.get("id") == mid:
                if not data.get("success", True):
                    raise RuntimeError(f"{msg['type']}: {data.get('error')}")
                return data.get("result")

    async def drain(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            try:
                data = await self.ws.receive_json(timeout=left)
            except asyncio.TimeoutError:
                return
            if data.get("type") == "event":
                self.events.append(data["event"])


async def onboard(session: aiohttp.ClientSession) -> str:
    async with session.get(f"{HA}/api/onboarding") as r:
        # 404 once onboarding is finished (re-run against an existing config dir)
        steps = {s["step"]: s["done"] for s in await r.json()} if r.status == 200 else {"user": True}
    if not steps.get("user"):
        async with session.post(f"{HA}/api/onboarding/users", json={
            "client_id": CLIENT_ID, "name": "ATOM Smoke", "username": USER,
            "password": PASSWORD, "language": "en",
        }) as r:
            code = (await r.json())["auth_code"]
        async with session.post(f"{HA}/auth/token", data={
            "grant_type": "authorization_code", "code": code, "client_id": CLIENT_ID,
        }) as r:
            token = (await r.json())["access_token"]
        hdr = {"Authorization": f"Bearer {token}"}
        for path, body in (
            ("core_config", {}),
            ("analytics", {}),
            ("integration", {"client_id": CLIENT_ID, "redirect_uri": f"{HA}/?auth_callback=1"}),
        ):
            async with session.post(f"{HA}/api/onboarding/{path}", json=body, headers=hdr):
                pass
        return token
    # Already onboarded (re-run against a kept container): log in via the login flow.
    async with session.post(f"{HA}/auth/login_flow", json={
        "client_id": CLIENT_ID, "handler": ["homeassistant", None], "redirect_uri": f"{HA}/",
    }) as r:
        flow = await r.json()
    async with session.post(f"{HA}/auth/login_flow/{flow['flow_id']}", json={
        "client_id": CLIENT_ID, "username": USER, "password": PASSWORD,
    }) as r:
        code = (await r.json())["result"]
    async with session.post(f"{HA}/auth/token", data={
        "grant_type": "authorization_code", "code": code, "client_id": CLIENT_ID,
    }) as r:
        return (await r.json())["access_token"]


async def run(args: argparse.Namespace) -> int:
    if not args.no_start:
        print(f"Starting {args.image} …", flush=True)
        start_container(args.image, pathlib.Path(args.config_dir), args.reuse_config)

    async with aiohttp.ClientSession() as session:
        await wait_http(session, f"{HA}/api/onboarding", 240)
        token = await onboard(session)
        H = {"Authorization": f"Bearer {token}"}

        async def rest(method: str, path: str, body: Any = None) -> tuple[int, Any]:
            async with session.request(method, f"{HA}{path}", json=body, headers=H) as r:
                text = await r.text()
                try:
                    return r.status, json.loads(text)
                except ValueError:
                    return r.status, text

        async def state(eid: str) -> dict:
            return (await rest("GET", f"/api/states/{eid}"))[1]

        async def wait_state(eid: str, want: str, timeout: float = 8) -> bool:
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if (await state(eid)).get("state") == want:
                    return True
                await asyncio.sleep(0.5)
            return False

        async def svc(domain: str, service: str, data: dict) -> tuple[int, Any]:
            return await rest("POST", f"/api/services/{domain}/{service}", data)

        # HTTP answers before startup finishes; wait until HA reports RUNNING.
        end = time.monotonic() + 180
        while time.monotonic() < end and (await rest("GET", "/api/config"))[1].get("state") != "RUNNING":
            await asyncio.sleep(2)

        # ---------------------------------------------------------------- config flow
        print("Config flow", flush=True)
        _, entries = await rest("GET", "/api/config/config_entries/entry")
        mine = [e for e in entries if e["domain"] == DOMAIN]
        if not mine:
            code, f = await rest("POST", "/api/config/config_entries/flow", {"handler": DOMAIN})
            if not check("flow starts at user step", isinstance(f, dict) and f.get("step_id") == "user",
                         f"HTTP {code} {str(f)[:160]}"):
                return finish(args)
            _, f = await rest("POST", f"/api/config/config_entries/flow/{f['flow_id']}",
                              {"host": "127.0.0.1", "port": 8080})
            check("host accepted → auth step", f.get("step_id") == "auth", json.dumps(f)[:200])
            _, f2 = await rest("POST", f"/api/config/config_entries/flow/{f['flow_id']}",
                               {"password": "wrong-password"})
            check("wrong password → invalid_auth", (f2.get("errors") or {}).get("base") == "invalid_auth",
                  str(f2.get("errors")))
            await asyncio.sleep(2.2)  # device login rate limit
            _, f3 = await rest("POST", f"/api/config/config_entries/flow/{f['flow_id']}",
                               {"password": "correct-horse"})
            check("right password → entry created", f3.get("type") == "create_entry", f3.get("title", ""))
            await asyncio.sleep(3)
            _, entries = await rest("GET", "/api/config/config_entries/entry")
            mine = [e for e in entries if e["domain"] == DOMAIN]
        end = time.monotonic() + 60
        while (entry := mine[0])["state"] != "loaded" and time.monotonic() < end:
            await asyncio.sleep(2)
            _, entries = await rest("GET", "/api/config/config_entries/entry")
            mine = [e for e in entries if e["domain"] == DOMAIN]
        if not check("config entry loaded", entry["state"] == "loaded",
                     f"{entry['state']} {entry.get('reason') or ''}"):
            return finish(args)

        # ------------------------------------------------------------- registry
        async with session.ws_connect(f"{HA.replace('http', 'ws')}/api/websocket") as raw:
            await raw.receive_json()
            await raw.send_json({"type": "auth", "access_token": token})
            await raw.receive_json()
            ws = HAWs(raw)
            ents = [e for e in await ws.call({"type": "config/entity_registry/list"})
                    if e["platform"] == DOMAIN]
            devices = [d for d in await ws.call({"type": "config/device_registry/list"})
                       if [DOMAIN, "1a2b3c"] in d["identifiers"]]
            check("device registered", len(devices) == 1,
                  f"{devices[0]['name']} / {devices[0]['model']} / fw {devices[0]['sw_version']}" if devices else "")
            device_id = devices[0]["id"] if devices else ""
            by_uid = {e["unique_id"].split("_", 1)[1]: e["entity_id"] for e in ents}
            per_domain: dict[str, int] = {}
            for e in ents:
                per_domain[e["entity_id"].split(".")[0]] = per_domain.get(e["entity_id"].split(".")[0], 0) + 1
            check("entity counts", per_domain == {
                "valve": 12, "switch": 6, "number": 8, "button": 5, "sensor": 14, "binary_sensor": 13, "update": 1,
            }, json.dumps(per_domain, sort_keys=True))
            disabled = sorted(e["entity_id"] for e in ents if e.get("disabled_by"))
            check("disabled-by-default entities", len(disabled) == 2, ", ".join(disabled))
            await ws.call({"type": "subscribe_events", "event_type": f"{DOMAIN}_event"})

            def eid(key: str) -> str:
                return by_uid[key]

            # --------------------------------------------------------- live state
            print("Entities and live state", flush=True)
            z1, z2, rz = eid("zone_1"), eid("zone_2"), eid("remote_zone_0")
            st = await state(z1)
            check("zone valve named from device", st["attributes"].get("friendly_name", "").endswith("Front lawn"),
                  st["attributes"].get("friendly_name", ""))
            check("live connection", (await state(eid("connected")))["state"] == "on")
            flow = await state(eid("input_1"))
            check("flow sensor has unit", flow["attributes"].get("unit_of_measurement") == "L/min",
                  f"{flow['state']} {flow['attributes'].get('unit_of_measurement')}")
            soil = await state(eid("input_2"))
            check("soil sensor reading", soil["state"] not in ("unknown", "unavailable"),
                  f"{soil['state']} {soil['attributes'].get('unit_of_measurement')}")
            check("accessory zone is a switch, not a valve",
                  "zone_12" not in by_uid and "accessory_ch_12" in by_uid)

            # ------------------------------------------------------------ control
            print("Zone control", flush=True)
            await svc("valve", "open_valve", {"entity_id": z1})
            check("valve.open_valve → open", await wait_state(z1, "open"))
            rem = (await state(z1))["attributes"].get("remaining_seconds")
            check("default run = manual run duration (10 min)", rem is not None and 590 <= rem <= 600, f"remaining={rem}")
            code, body = await svc(DOMAIN, "extend_zone", {"entity_id": z1, "minutes": 5})
            check("extend_zone accepted", code == 200, str(code))
            await svc("valve", "close_valve", {"entity_id": z1})
            check("valve.close_valve → closed", await wait_state(z1, "closed"))
            code, body = await svc(DOMAIN, "extend_zone", {"entity_id": z1, "minutes": 5})
            check("extend on idle zone → refused with an error", code >= 400, f"{code} {str(body)[:120]}")

            await svc(DOMAIN, "run_zone", {"entity_id": z2, "duration": {"seconds": 3}})
            check("run_zone 3 s → open", await wait_state(z2, "open"))
            check("…then auto-closes (pushed stop)", await wait_state(z2, "closed", timeout=10))

            print("Remote zone (firmware never pushes its auto-stop)", flush=True)
            await svc(DOMAIN, "run_zone", {"entity_id": rz, "duration": {"seconds": 3}})
            check("remote zone → open", await wait_state(rz, "open"))
            t0 = time.monotonic()
            closed = await wait_state(rz, "closed", timeout=50)
            check("…closed by the snapshot re-pull", closed, f"after {time.monotonic() - t0:.0f}s")

            print("Switches, numbers, buttons, services", flush=True)
            ext = eid("external_control")
            await svc("switch", "turn_on", {"entity_id": ext})
            check("external control on", await wait_state(ext, "on"))
            await svc("switch", "turn_off", {"entity_id": ext})
            check("external control off", await wait_state(ext, "off", timeout=40))

            acc = eid("accessory_ch_12")
            await svc("switch", "turn_on", {"entity_id": acc})
            check("accessory output on", await wait_state(acc, "on"))
            await svc("switch", "turn_off", {"entity_id": acc})

            duty = eid("accessory_1_duty")
            await svc("number", "set_value", {"entity_id": duty, "value": 40})
            check("DC accessory duty 40 %", await wait_state(duty, "40"))

            rd = eid("rain_delay_hours")
            await svc("number", "set_value", {"entity_id": rd, "value": 24})
            check("rain delay 24 h", await wait_state(rd, "24"))
            check("rain delay binary sensor on", await wait_state(eid("rain_delay"), "on"))
            until = (await state(eid("rain_delay_until")))["state"]
            check("rain delay until is a timestamp", "T" in until, until)
            await svc(DOMAIN, "set_rain_delay", {"device_id": device_id, "hours": 0})
            check("set_rain_delay 0 cancels", await wait_state(rd, "0"))

            grp = eid("group_3")
            await svc("switch", "turn_on", {"entity_id": grp})
            check("schedule group 3 on", await wait_state(grp, "on"))

            code, _ = await svc(DOMAIN, "run_program", {
                "device_id": device_id, "steps": [{"zone": 3, "minutes": 1}, {"zone": 4, "minutes": 1}],
            })
            check("run_program accepted", code == 200, str(code))
            check("program sensor → running", await wait_state(eid("program"), "running", timeout=40))
            z3 = eid("zone_3")
            check("program zone 3 open", await wait_state(z3, "open"))
            check("program-controlled attribute", (await state(z3))["attributes"].get("program_controlled") in (True, False))

            await svc("button", "press", {"entity_id": eid("stop_all")})
            check("stop all → zone 3 closed", await wait_state(z3, "closed"))
            await ws.drain(2)
            check("controller event on HA bus", any(
                e.get("data", {}).get("message") == "All outputs stopped" for e in ws.events),
                f"{len(ws.events)} event(s)")
            check("program sensor back to idle", await wait_state(eid("program"), "idle", timeout=40))

            # ------------------------------------------------------------ firmware
            print("Firmware update (about 45 s)", flush=True)
            fw = eid("firmware")
            check("newer firmware announced", await wait_state(fw, "on"))
            attrs = (await state(fw))["attributes"]
            check("versions and release notes shown",
                  (attrs.get("installed_version"), attrs.get("latest_version"), attrs.get("release_summary"))
                  == ("1.0.0", "1.1.0", "Test release"), str(attrs.get("release_url")))
            await svc("valve", "open_valve", {"entity_id": z1})
            await wait_state(z1, "open")
            code, _ = await svc("update", "install", {"entity_id": fw})
            check("install refused while watering", code >= 400 and (await state(z1))["state"] == "open", str(code))
            await svc("valve", "close_valve", {"entity_id": z1})
            await wait_state(z1, "closed")
            install = asyncio.create_task(svc("update", "install", {"entity_id": fw}))
            await asyncio.sleep(10)
            mid = await state(fw)
            check("progress shown, entity stays available",
                  mid["state"] == "on" and mid["attributes"].get("in_progress") is True, mid["state"])
            code, body = await install
            # The simulator rolls back if anything contacts it too soon after the restart.
            check("install completes on the new version", code == 200, f"{code} {str(body)[:160]}")
            check("up to date afterwards", await wait_state(fw, "off"))
            sw = [d["sw_version"] for d in await ws.call({"type": "config/device_registry/list"})
                  if d["id"] == device_id]
            check("device page shows the new version", sw == ["1.1.0"], str(sw))
            check("live connection back after the restart", await wait_state(eid("connected"), "on", timeout=15))

            # ---------------------------------------------------- diagnostics/reload
            print("Diagnostics and reload", flush=True)
            code, diag = await rest("GET", f"/api/diagnostics/config_entry/{entry['entry_id']}")
            text = json.dumps(diag)
            check("diagnostics download", code == 200, f"{len(text)} bytes")
            check("token redacted in diagnostics", "a" * 64 not in text)
            code, _ = await rest("POST", f"/api/config/config_entries/entry/{entry['entry_id']}/reload")
            await asyncio.sleep(4)
            _, entries = await rest("GET", "/api/config/config_entries/entry")
            st = next(e for e in entries if e["entry_id"] == entry["entry_id"])["state"]
            check("reload → loaded again", code == 200 and st == "loaded", st)
            check("live connection after reload", await wait_state(eid("connected"), "on", timeout=15))

    return finish(args)


def finish(args: argparse.Namespace) -> int:
    """Scan the HA log, print the summary, optionally tear down."""
    log = docker("logs", CONTAINER, check_rc=False)
    expected = ("has not been tested by Home Assistant",)  # HA says this for every custom integration
    lines = log.splitlines()
    bad = []
    for i, ln in enumerate(lines):
        if 'File "/config/custom_components/atom_irrigation/' in ln:
            # A traceback frame inside our code, whatever logger reported it — unless
            # it's one of our deliberate ServiceValidationErrors (the smoke test
            # provokes one; HA 2025.x's REST API logs those with a traceback).
            if not any("ServiceValidationError" in nxt for nxt in lines[i + 1:i + 8]):
                bad.append(ln)
        elif ("atom_irrigation" in ln
              and any(k in ln for k in ("ERROR", "Traceback", "Exception", "WARNING"))
              and not any(x in ln for x in expected)):
            bad.append(ln)
    check("no errors/warnings from the integration in the HA log", not bad,
          f"{len(bad)} line(s)" if bad else "")
    for ln in bad[:40]:
        print("    " + ln[:300])

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed.")
    if args.teardown:
        docker("rm", "-f", CONTAINER, check_rc=False)
    else:
        print(f"HA is still running: {HA}  (user {USER!r}, password {PASSWORD!r}); "
              f"remove with: docker rm -f {CONTAINER}")
    return 1 if failed else 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):  # Windows consoles default to cp1252
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default="ghcr.io/home-assistant/home-assistant:stable")
    ap.add_argument("--config-dir", default=str(pathlib.Path(tempfile.gettempdir()) / "atom-ha-smoke"))
    ap.add_argument("--no-start", action="store_true", help="reuse a running container")
    ap.add_argument("--reuse-config", action="store_true",
                    help="keep the previous run's HA config dir instead of starting fresh")
    ap.add_argument("--teardown", action="store_true", help="remove the container afterwards")
    args = ap.parse_args()
    try:
        return asyncio.run(run(args))
    except Exception as err:  # noqa: BLE001 — still scan the log and tear down
        check("smoke test ran to completion", False, repr(err))
        return finish(args)


if __name__ == "__main__":
    sys.exit(main())
