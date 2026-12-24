"""Constants for the ATOM Irrigation integration.

Every wire-level name in here mirrors production_firmware/main/connectivity/web_server.c.
If the firmware renames a field or action, this file is the one place to follow it.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "atom_irrigation"
MANUFACTURER: Final = "ATOM Systems"

# Config entry keys
CONF_TOKEN: Final = "token"
CONF_DEVICE_ID: Final = "device_id"
CONF_AUTH_METHOD: Final = "auth_method"
CONF_PIN: Final = "pin"

# Options
OPT_DEFAULT_RUN_MIN: Final = "default_run_minutes"
DEFAULT_RUN_MIN: Final = 10

# The device serves the full API on plain HTTP :80 (the :443 cert is self-signed),
# so the integration talks HTTP + ws:// on the LAN.
DEFAULT_PORT: Final = 80

# Firmware API contract this integration understands (GET /api/version → api_major).
SUPPORTED_API_MAJOR: Final = 1

# REST poll for the slow-moving state (rain delay, faults, sequencer, system).
# Live zone/sensor state arrives over the WebSocket; this is the backstop.
SCAN_INTERVAL: Final = timedelta(seconds=30)
# Full re-pull of full_state over the socket, for state the device never pushes.
SNAPSHOT_INTERVAL: Final = timedelta(minutes=5)

# Hardware shape (config.h). The device reports what it has; these are upper bounds.
NUM_ZONES: Final = 12
NUM_SENSORS: Final = 4
NUM_GROUPS: Final = 4

# Firmware caps a single manual/program step at 6 h (api_sequence_run_handler).
MAX_RUN_SEC: Final = 6 * 3600

# sensor_types[] values (config.h sensor_type_t)
SENSOR_TYPE_FLOW: Final = 0
SENSOR_TYPE_SOIL: Final = 1
SENSOR_TYPE_RAIN: Final = 2
SENSOR_TYPE_PRESSURE: Final = 3
SENSOR_TYPE_VOLTAGE: Final = 4
SENSOR_TYPE_TEMPERATURE: Final = 5
SENSOR_TYPE_HUMIDITY: Final = 6
SENSOR_TYPE_PULSE: Final = 7
SENSOR_TYPE_DRY_CONTACT: Final = 8
SENSOR_TYPE_NONE: Final = 0xFF

# WebSocket actions (handle_ws_command)
WS_AUTH: Final = "auth"
WS_RUN_ZONE: Final = "run_zone"
WS_EXTEND_ZONE: Final = "extend_zone"
WS_STOP_ZONE: Final = "stop_zone"
WS_STOP_ALL_ZONES: Final = "stop_all_zones"
WS_RUN_REMOTE_ZONE: Final = "run_remote_zone"
WS_STOP_REMOTE_ZONE: Final = "stop_remote_zone"
WS_SET_ACCESSORY_CHANNEL: Final = "set_accessory_channel"
WS_SET_DC_PWM: Final = "set_dc_pwm"
WS_SET_IO_MODE: Final = "set_io_mode"
WS_SET_GROUP_ENABLED: Final = "set_group_enabled"
WS_EMERGENCY_STOP: Final = "emergency_stop"

# Services
SERVICE_RUN_ZONE: Final = "run_zone"
SERVICE_EXTEND_ZONE: Final = "extend_zone"
SERVICE_RUN_PROGRAM: Final = "run_program"
SERVICE_STOP_PROGRAM: Final = "stop_program"
SERVICE_SET_RAIN_DELAY: Final = "set_rain_delay"

# Event fired on the HA bus for every device "event" frame (warnings, skips, refusals).
EVENT_DEVICE_EVENT: Final = f"{DOMAIN}_event"
