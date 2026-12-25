# ATOM Irrigation for Home Assistant

A local-push Home Assistant integration for ATOM Oxygen irrigation controllers. It talks directly to the controller on your LAN over its REST API and an authenticated WebSocket. It doesn't use the cloud and doesn't need an MQTT broker.

<!-- ha-marketplace:exclude-start -->
## Install

[![Open your Home Assistant instance and add this repository.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Joshua-Barr&repository=ATOM-Oxygen-Home-Assistant&category=integration)

The button works with the Marketplace and with HACS. To add it by hand instead:

**Home Assistant 2026.11 or newer:** go to *Settings → Marketplace*, select **Add from link** in the upper-right corner, and enter `https://github.com/Joshua-Barr/ATOM-Oxygen-Home-Assistant`. Then open **ATOM Irrigation** in the list and install it. Home Assistant asks you to connect a GitHub account to add a repository this way.

**Home Assistant 2025.1 to 2026.10, with HACS:** HACS → ⋮ → *Custom repositories* → add `https://github.com/Joshua-Barr/ATOM-Oxygen-Home-Assistant` as an **Integration** → install **ATOM Irrigation** → restart Home Assistant.

**Manual:** copy `custom_components/atom_irrigation/` into your HA `config/custom_components/` and restart.

<!-- ha-marketplace:exclude-end -->

Requires Home Assistant **2025.1** or newer. Tested on 2025.1.0 and 2026.11.2.

## Set up

Controllers on the same network are discovered automatically over mDNS (`_http._tcp`, TXT `model=ATOM…`). You can also add one by hand under *Settings → Devices & services → Add integration → ATOM Irrigation* and enter its IP address or `atom-xxxxxx.local`.

To sign in, use either of these:

- **Device password**: the one you set in the setup wizard.
- **Pairing PIN**: the 6-digit PIN on the controller's screen. It only works while the setup window is open, so use *Reprovision* on the device to reopen it.

Home Assistant swaps either one for the controller's API token and stores only the token. If the token is later rejected (for example after a password or factory reset), HA asks you to sign in again.

## What you get

| Platform | Entities |
|---|---|
| **Valve** | One per irrigation zone (named from the device). Also one per remote LoRa zone that's configured. Opening a zone runs it for the *Manual run duration*. Attributes include `remaining_seconds`, `ends_at`, `soaking`, `program_controlled`, `fault` and `sensor_hold`. |
| **Switch** | *External control*: pauses the controller's own schedules so HA can run them. Manual commands and every on-device safety limit keep working. There is also one switch per schedule group, and one for each zone output set up as an accessory (pump relay, lights). |
| **Sensor** | One for each configured input (flow, soil moisture, rain, pressure, temperature, humidity, voltage, pulse). *Active zone*, *Program* (idle/running/soaking), *Rain delay until*, *Last skipped run*, *Sensor hold*. Diagnostics: valve rail current and voltage, last boot, last event, free memory. |
| **Binary sensor** | Master valve, rain delay, zone fault, latched sensor hold, overcurrent, valve wiring fault, clock not set, live connection. One alarm sensor per input. Dry-contact inputs (rain or float switch) appear as on/off contacts. |
| **Number** | *Manual run duration* is stored in HA, not on the device. *Rain delay* in hours (0 cancels, max 168). DC accessory duty % appears only on hardware that has DC accessories. |
| **Update** | *Firmware*: shows when a newer version is released for your controller, and installs it when you ask. See [Firmware updates](#firmware-updates). |
| **Button** | Stop all (stops the running program, then every output), clear faults, acknowledge alarms, refresh weather, reboot. |

### Services

- `atom_irrigation.run_zone`: target a zone valve, with `duration`, or with `volume_litres` (stops at that volume; needs a flow meter, and the zone's max-run limit still applies).
- `atom_irrigation.extend_zone`: add minutes to a manual run. Zones that a running program controls are refused.
- `atom_irrigation.run_program`: runs `steps: [{zone: 1, minutes: 10}, …]` on the controller. The controller handles the timing, so the program carries on if HA restarts.
- `atom_irrigation.stop_program`
- `atom_irrigation.set_rain_delay`: `hours` from 0 to 168.

Each controller `event` (skips, refused starts, warnings) is also fired on the HA event bus as `atom_irrigation_event` with `severity` and `message`.

```yaml
# Example: a skipped run sends a notification to your phone
trigger:
  - platform: event
    event_type: atom_irrigation_event
action:
  - service: notify.mobile_app_phone
    data:
      message: "{{ trigger.event.data.message }}"
```

## Firmware updates

Needs version 0.2.0 or later of this integration.

When newer firmware is released, the *Firmware* entity shows it in Home Assistant's update list with a link to the release notes. Select **Install** and Home Assistant downloads the file, checks it and sends it to the controller. The controller then checks ATOM's signature, installs it and restarts, which takes a minute or two. Zones, schedules and settings are kept. If the new version fails to start, the controller goes back to the old one.

- **Nothing installs by itself.** It only happens when you select Install, or when an automation of your own does it.
- **It won't interrupt watering.** The install is refused while a zone or program is running, because the controller has to restart.
- **Some versions may only be announced.** They have no Install button. Install those from the controller's own web page, which always works too.

Once a day, Home Assistant downloads [a small public file](firmware.json) from GitHub to see whether there is a newer version. It sends nothing about you or your controller. To stop it, disable the *Firmware* entity. Everything else works without internet access.

```yaml
# Example: install new firmware by itself at 2 pm
trigger:
  - platform: time
    at: "14:00:00"
condition:
  - condition: state
    entity_id: update.atom_firmware  # use your own entity
    state: "on"
action:
  - service: update.install
    target:
      entity_id: update.atom_firmware
```

If the controller is watering at that time, the install is refused and the automation tries again the next day.

## Notes

- **Don't also turn on the controller's MQTT Home Assistant discovery** for the same unit. You'd get two copies of every entity. Choose one.
- The controller has only **4 sockets per server**, and when a fifth connection arrives it closes the least-recently-used one. The integration keeps its share small: one WebSocket, one short-lived request at a time, and a small keepalive frame every 10 s so the controller doesn't close its WebSocket first.
- The integration uses plain HTTP on port 80 because the controller's HTTPS certificate is self-signed. Traffic stays on your LAN and is protected by the token.
- Changing sensor types, accessory outputs or remote zones on the device reloads the integration so the entity list stays correct.

## Development

The API client (`api.py`) has no HA imports and is tested against a fake controller that mimics the firmware's auth and WebSocket contract. Run these commands from the folder that contains `custom_components/`:

```sh
python -m unittest discover -s tests -v
```

The tests in `tests/ha` run every part of the integration in Home Assistant's own test harness, against the same fake controller. They need Linux, macOS, WSL or a container:

```bash
pip install -r tests/ha/requirements.txt
python -m pytest tests/ha -n auto
```

To check the whole integration inside a real Home Assistant, run the end-to-end smoke test (needs Docker). It starts the official HA image with the integration mounted and runs the fake controller in demo mode inside the same container. It then goes through onboarding and the config flow, drives entities and services through HA's own API, and scans the HA log for errors:

```sh
python tests/ha_smoke.py              # leaves HA running at http://localhost:8123
python tests/ha_smoke.py --teardown   # removes the container afterwards
```

`--image ghcr.io/home-assistant/home-assistant:2025.1.0` checks against the oldest supported release.

All field and action names used on the wire live in `const.py` and `api.py`.

## License

[MIT](LICENSE)
