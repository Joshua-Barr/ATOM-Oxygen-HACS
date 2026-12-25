"""Config flow: every way in, every error, and the way out of each error."""

from __future__ import annotations

import json
import pathlib
from collections.abc import Generator
from ipaddress import ip_address
from typing import Any
from unittest.mock import AsyncMock, patch

import fake_device
import pytest
from conftest import DEVICE_ID, HOST, TITLE, Device
from homeassistant.config_entries import SOURCE_USER, SOURCE_ZEROCONF, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.atom_irrigation.api import AtomClient
from custom_components.atom_irrigation.const import CONF_PIN, CONF_TOKEN, DOMAIN

try:
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
except ImportError:  # Home Assistant 2025.1
    from homeassistant.components.zeroconf import ZeroconfServiceInfo

STRINGS = json.loads(
    (
        pathlib.Path(__file__).resolve().parents[2]
        / "custom_components" / DOMAIN / "strings.json"
    ).read_text(encoding="utf-8")
)["config"]

GOOD_PASSWORD = {CONF_PASSWORD: fake_device.PASSWORD}
GOOD_PIN = {CONF_PIN: fake_device.PIN}
OTHER_CONTROLLER = {"device_id": "ffffff", "model": "Oxygen MK.1", "api_major": 1}


@pytest.fixture(autouse=True)
def setup_entry_mock() -> Generator[AsyncMock]:
    """Finishing a flow shouldn't set up the whole integration."""
    with patch(
        "custom_components.atom_irrigation.async_setup_entry", return_value=True
    ) as mock:
        yield mock


async def start(hass: HomeAssistant, source: str, data: Any = None) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": source}, data=data
    )


async def submit(
    hass: HomeAssistant, result: ConfigFlowResult, user_input: dict[str, Any]
) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


def assert_form(result: ConfigFlowResult, step: str, error: str | None = None) -> None:
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    assert result["errors"] == ({"base": error} if error else {})
    if error:
        assert error in STRINGS["error"]


def assert_aborted(result: ConfigFlowResult, reason: str) -> None:
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    assert reason in STRINGS["abort"]


def assert_created(result: ConfigFlowResult, device: Device) -> None:
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == TITLE
    assert result["data"] == {
        CONF_HOST: HOST, CONF_PORT: device.port, CONF_TOKEN: fake_device.TOKEN,
    }
    assert result["result"].unique_id == DEVICE_ID


def advert(device: Device) -> ZeroconfServiceInfo:
    return ZeroconfServiceInfo(
        ip_address=ip_address(HOST),
        ip_addresses=[ip_address(HOST)],
        hostname=f"atom-{DEVICE_ID}.local.",
        name="ATOM Front Garden._http._tcp.local.",
        port=device.port,
        type="_http._tcp.local.",
        properties={"id": f"atom-{DEVICE_ID}", "model": "ATOM Oxygen MK.1"},
    )


# ------------------------------------------------------------------- user


@pytest.mark.parametrize("credentials", [GOOD_PASSWORD, GOOD_PIN])
async def test_user_flow(
    hass: HomeAssistant, device: Device, setup_entry_mock: AsyncMock, credentials: dict
) -> None:
    """Address, then password or PIN. Only the token is stored."""
    result = await start(hass, SOURCE_USER)
    assert_form(result, "user")
    result = await submit(hass, result, {CONF_HOST: f" {HOST} ", CONF_PORT: device.port})
    assert_form(result, "auth")
    assert result["description_placeholders"]["name"] == TITLE
    result = await submit(hass, result, credentials)
    assert_created(result, device)
    assert len(setup_entry_mock.mock_calls) == 1


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (404, "Not found", "not_atom"),
        (401, "", "not_atom"),
        (429, "Slow down", "not_atom"),
        (200, "<html>A router</html>", "not_atom"),
        (200, {"model": "Something else"}, "not_atom"),
        (200, {"device_id": DEVICE_ID, "api_major": 2}, "unsupported_api"),
        (200, {"device_id": DEVICE_ID, "api_major": "new"}, "unsupported_api"),
        (200, b"\xff\xfe not UTF-8", "not_atom"),
    ],
)
async def test_user_step_errors(
    hass: HomeAssistant, device: Device, status: int, body: Any, error: str
) -> None:
    """Whatever answers at that address, the form comes back and still works."""
    address = {CONF_HOST: HOST, CONF_PORT: device.port}
    result = await start(hass, SOURCE_USER)
    device.answer("/api/version", status, body)
    result = await submit(hass, result, address)
    assert_form(result, "user", error)

    device.recover()
    result = await submit(hass, result, address)
    assert_form(result, "auth")
    assert_created(await submit(hass, result, GOOD_PASSWORD), device)


async def test_user_step_unreachable(hass: HomeAssistant, device: Device) -> None:
    address = {CONF_HOST: HOST, CONF_PORT: device.port}
    result = await start(hass, SOURCE_USER)
    device.offline = True
    result = await submit(hass, result, address)
    assert_form(result, "user", "cannot_connect")

    device.recover()
    result = await submit(hass, result, address)
    assert_created(await submit(hass, result, GOOD_PASSWORD), device)


async def test_unexpected_errors(hass: HomeAssistant, device: Device) -> None:
    """A bug on our side shows a message on the form, not a failed flow."""
    address = {CONF_HOST: HOST, CONF_PORT: device.port}
    result = await start(hass, SOURCE_USER)
    with patch.object(AtomClient, "get_version", side_effect=RuntimeError):
        result = await submit(hass, result, address)
    assert_form(result, "user", "unknown")

    result = await submit(hass, result, address)
    with patch.object(AtomClient, "login", side_effect=RuntimeError):
        result = await submit(hass, result, GOOD_PASSWORD)
    assert_form(result, "auth", "unknown")

    assert_created(await submit(hass, result, GOOD_PASSWORD), device)


async def test_user_step_blank_host(hass: HomeAssistant, device: Device) -> None:
    result = await start(hass, SOURCE_USER)
    result = await submit(hass, result, {CONF_HOST: "  ", CONF_PORT: device.port})
    assert_form(result, "user", "cannot_connect")

    result = await submit(hass, result, {CONF_HOST: HOST, CONF_PORT: device.port})
    assert_created(await submit(hass, result, GOOD_PASSWORD), device)


AUTH_ERRORS = [
    ({}, None, "need_credentials"),
    ({CONF_PASSWORD: "wrong"}, None, "invalid_auth"),
    ({CONF_PIN: "000000"}, None, "invalid_pin"),
    (
        GOOD_PASSWORD,
        ("/api/auth/login", 400, {"error": "No password set"}),
        "no_password_set",
    ),
    (GOOD_PASSWORD, ("/api/auth/login", 429, {"error": "Too many attempts"}), "rate_limited"),
    (GOOD_PIN, ("/api/pair", 429, {"error": "Rate limited"}), "rate_limited"),
    (GOOD_PIN, ("/api/pair", 500, "Oops"), "unknown"),
    (GOOD_PIN, ("/api/pair", 200, {"status": "ok"}), "unknown"),  # no token in the reply
]


@pytest.mark.parametrize(("credentials", "answer", "error"), AUTH_ERRORS)
async def test_auth_step_errors(
    hass: HomeAssistant, device: Device, credentials: dict, answer: tuple | None, error: str
) -> None:
    result = await start(hass, SOURCE_USER)
    result = await submit(hass, result, {CONF_HOST: HOST, CONF_PORT: device.port})
    if answer:
        device.answer(*answer)
    result = await submit(hass, result, credentials)
    assert_form(result, "auth", error)

    device.recover()
    assert_created(await submit(hass, result, GOOD_PASSWORD), device)


async def test_auth_step_unreachable(hass: HomeAssistant, device: Device) -> None:
    result = await start(hass, SOURCE_USER)
    result = await submit(hass, result, {CONF_HOST: HOST, CONF_PORT: device.port})
    device.offline = True
    result = await submit(hass, result, GOOD_PASSWORD)
    assert_form(result, "auth", "cannot_connect")

    device.recover()
    assert_created(await submit(hass, result, GOOD_PASSWORD), device)


async def test_password_is_sent_as_typed(
    hass: HomeAssistant, device: Device, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The controller accepts a password that starts or ends with a space."""
    monkeypatch.setattr(fake_device, "PASSWORD", " my garden ")
    result = await start(hass, SOURCE_USER)
    result = await submit(hass, result, {CONF_HOST: HOST, CONF_PORT: device.port})
    assert_created(await submit(hass, result, {CONF_PASSWORD: " my garden "}), device)


async def test_user_already_configured(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    """Adding a known controller again only updates its address."""
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOST: "192.0.2.1"})
    result = await start(hass, SOURCE_USER)
    result = await submit(hass, result, {CONF_HOST: HOST, CONF_PORT: device.port})
    assert_aborted(result, "already_configured")
    assert entry.data[CONF_HOST] == HOST
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_user_flow_while_discovered(hass: HomeAssistant, device: Device) -> None:
    """The controller is on the network, so its discovery card is usually open too."""
    discovered = await start(hass, SOURCE_ZEROCONF, advert(device))
    assert_form_confirm(discovered)
    result = await start(hass, SOURCE_USER)
    result = await submit(hass, result, {CONF_HOST: HOST, CONF_PORT: device.port})
    assert_form(result, "auth")
    assert_created(await submit(hass, result, GOOD_PASSWORD), device)
    assert not hass.config_entries.flow.async_progress()  # the card is gone


# --------------------------------------------------------------- zeroconf


def assert_form_confirm(result: ConfigFlowResult) -> None:
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "zeroconf_confirm"
    assert result["description_placeholders"] == {"name": TITLE, "host": HOST}


async def test_zeroconf_flow(hass: HomeAssistant, device: Device) -> None:
    result = await start(hass, SOURCE_ZEROCONF, advert(device))
    assert_form_confirm(result)
    progress = hass.config_entries.flow.async_progress()
    assert progress[0]["context"]["title_placeholders"] == {"name": TITLE}
    result = await submit(hass, result, {})
    assert_form(result, "auth")
    assert_created(await submit(hass, result, GOOD_PASSWORD), device)


async def test_zeroconf_not_a_controller(hass: HomeAssistant, device: Device) -> None:
    device.answer("/api/version", 404, "")
    assert_aborted(await start(hass, SOURCE_ZEROCONF, advert(device)), "not_atom")


async def test_zeroconf_updates_a_known_controller(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOST: "192.0.2.1"})
    assert_aborted(await start(hass, SOURCE_ZEROCONF, advert(device)), "already_configured")
    assert entry.data[CONF_HOST] == HOST
    assert entry.data[CONF_TOKEN] == fake_device.TOKEN


# ----------------------------------------------------------------- reauth


@pytest.fixture
def old_token(hass: HomeAssistant, entry: MockConfigEntry) -> MockConfigEntry:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_TOKEN: "b" * 64})
    return entry


@pytest.mark.parametrize("credentials", [GOOD_PASSWORD, GOOD_PIN])
async def test_reauth(
    hass: HomeAssistant, device: Device, old_token: MockConfigEntry, credentials: dict
) -> None:
    result = await old_token.start_reauth_flow(hass)
    assert_form(result, "reauth_confirm")
    assert result["description_placeholders"]["host"] == HOST
    assert_aborted(await submit(hass, result, credentials), "reauth_successful")
    assert old_token.data == {
        CONF_HOST: HOST, CONF_PORT: device.port, CONF_TOKEN: fake_device.TOKEN,
    }


@pytest.mark.parametrize(("credentials", "answer", "error"), AUTH_ERRORS)
async def test_reauth_errors(
    hass: HomeAssistant,
    device: Device,
    old_token: MockConfigEntry,
    credentials: dict,
    answer: tuple | None,
    error: str,
) -> None:
    result = await old_token.start_reauth_flow(hass)
    if answer:
        device.answer(*answer)
    result = await submit(hass, result, credentials)
    assert_form(result, "reauth_confirm", error)
    assert old_token.data[CONF_TOKEN] == "b" * 64

    device.recover()
    assert_aborted(await submit(hass, result, GOOD_PASSWORD), "reauth_successful")
    assert old_token.data[CONF_TOKEN] == fake_device.TOKEN


async def test_reauth_unreachable(
    hass: HomeAssistant, device: Device, old_token: MockConfigEntry
) -> None:
    result = await old_token.start_reauth_flow(hass)
    device.offline = True
    result = await submit(hass, result, GOOD_PASSWORD)
    assert_form(result, "reauth_confirm", "cannot_connect")

    device.recover()
    assert_aborted(await submit(hass, result, GOOD_PASSWORD), "reauth_successful")


async def test_reauth_other_controller(
    hass: HomeAssistant, device: Device, old_token: MockConfigEntry
) -> None:
    """Another controller took over the address: don't attach its token to this entry."""
    result = await old_token.start_reauth_flow(hass)
    device.answer("/api/version", 200, OTHER_CONTROLLER)
    assert_aborted(await submit(hass, result, GOOD_PASSWORD), "wrong_device")
    assert old_token.data[CONF_TOKEN] == "b" * 64


# ------------------------------------------------------------ reconfigure


async def test_reconfigure(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_HOST: "192.0.2.1", CONF_PORT: 80}
    )
    result = await entry.start_reconfigure_flow(hass)
    assert_form(result, "reconfigure")
    result = await submit(hass, result, {CONF_HOST: HOST, CONF_PORT: device.port})
    assert_aborted(result, "reconfigure_successful")
    assert entry.data == {
        CONF_HOST: HOST, CONF_PORT: device.port, CONF_TOKEN: fake_device.TOKEN,
    }


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (404, "Not found", "not_atom"),
        (200, {"device_id": DEVICE_ID, "api_major": 2}, "unsupported_api"),
    ],
)
async def test_reconfigure_errors(
    hass: HomeAssistant,
    device: Device,
    entry: MockConfigEntry,
    status: int,
    body: Any,
    error: str,
) -> None:
    entry.add_to_hass(hass)
    address = {CONF_HOST: HOST, CONF_PORT: device.port}
    result = await entry.start_reconfigure_flow(hass)
    device.answer("/api/version", status, body)
    result = await submit(hass, result, address)
    assert_form(result, "reconfigure", error)

    device.recover()
    assert_aborted(await submit(hass, result, address), "reconfigure_successful")


async def test_reconfigure_unreachable(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    address = {CONF_HOST: HOST, CONF_PORT: device.port}
    result = await entry.start_reconfigure_flow(hass)
    device.offline = True
    result = await submit(hass, result, address)
    assert_form(result, "reconfigure", "cannot_connect")

    device.recover()
    assert_aborted(await submit(hass, result, address), "reconfigure_successful")


async def test_reconfigure_while_sign_in_is_pending(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    """A moved controller often ends up here: something else rejected the token."""
    entry.add_to_hass(hass)
    await entry.start_reauth_flow(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await submit(hass, result, {CONF_HOST: HOST, CONF_PORT: device.port})
    assert_aborted(result, "reconfigure_successful")


async def test_reconfigure_other_controller(
    hass: HomeAssistant, device: Device, entry: MockConfigEntry
) -> None:
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    device.answer("/api/version", 200, OTHER_CONTROLLER)
    result = await submit(hass, result, {CONF_HOST: HOST, CONF_PORT: device.port})
    assert_aborted(result, "wrong_device")
    assert entry.data[CONF_TOKEN] == fake_device.TOKEN
