"""Config flow: find the controller (manual or zeroconf), then sign in.

Sign-in exchanges either the device password (``POST /api/auth/login``) or the
6-digit pairing PIN shown on the controller's screen (``POST /api/pair``, only while
the setup window is open) for the device's 64-hex API token. Only the token is
stored — never the password.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

if TYPE_CHECKING:
    # Annotation only. The module moved between releases: 2025.1 has no
    # helpers.service_info.zeroconf, and 2026.x removed components.zeroconf's copy.
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .api import (
    AtomApiError,
    AtomAuthError,
    AtomClient,
    AtomConnectionError,
    AtomError,
    AtomRateLimitError,
)
from .const import CONF_PIN, CONF_TOKEN, DEFAULT_PORT, DOMAIN, SUPPORTED_API_MAJOR

_LOGGER = logging.getLogger(__name__)

AUTH_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(
                type=TextSelectorType.PASSWORD, autocomplete="current-password"
            )
        ),
        vol.Optional(CONF_PIN): str,
    }
)


class AtomConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._host: str | None = None
        self._port: int = DEFAULT_PORT
        self._version: dict[str, Any] = {}

    # ---------------------------------------------------------------- helpers

    def _client(self, token: str | None = None) -> AtomClient:
        assert self._host
        return AtomClient(async_get_clientsession(self.hass), self._host, self._port, token)

    async def _probe(self) -> str | None:
        """Identify the device via the public /api/version. Returns an error key."""
        if not self._host:
            return "cannot_connect"
        try:
            info = await self._client().get_version()
        except AtomConnectionError:
            return "cannot_connect"
        except AtomError:
            return "not_atom"
        except Exception:
            _LOGGER.exception("Unexpected error while identifying the controller")
            return "unknown"
        if not isinstance(info, dict) or not info.get("device_id"):
            return "not_atom"
        if info.get("api_major") != SUPPORTED_API_MAJOR:
            return "unsupported_api"
        self._version = info
        return None

    @property
    def _title(self) -> str:
        return f"{self._version.get('model', 'ATOM')} ({self._version.get('device_id')})"

    # ------------------------------------------------------------------ user

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._host = user_input[CONF_HOST].strip()
            self._port = user_input.get(CONF_PORT, DEFAULT_PORT)
            if err := await self._probe():
                errors["base"] = err
            else:
                # The same controller usually has a discovery card open as well.
                await self.async_set_unique_id(
                    self._version["device_id"], raise_on_progress=False
                )
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: self._host, CONF_PORT: self._port}
                )
                return await self.async_step_auth()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=self._host or ""): str,
                    vol.Optional(CONF_PORT, default=DEFAULT_PORT): int,
                }
            ),
            errors=errors,
        )

    # -------------------------------------------------------------- zeroconf

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        # The controller advertises _http._tcp :80 with TXT id/model/fw.
        self._host = discovery_info.host
        self._port = discovery_info.port or DEFAULT_PORT
        if await self._probe():
            return self.async_abort(reason="not_atom")
        await self.async_set_unique_id(self._version["device_id"])
        self._abort_if_unique_id_configured(updates={CONF_HOST: self._host})
        self.context["title_placeholders"] = {"name": self._title}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_auth()
        self._set_confirm_only()
        return self.async_show_form(
            step_id="zeroconf_confirm",
            description_placeholders={"name": self._title, "host": str(self._host)},
        )

    # ------------------------------------------------------------------ auth

    async def _authenticate(self, user_input: dict[str, Any]) -> tuple[str | None, str | None]:
        """Returns (token, error_key)."""
        # As typed: the controller accepts a password that starts or ends with a space.
        password = user_input.get(CONF_PASSWORD) or ""
        pin = (user_input.get(CONF_PIN) or "").strip()
        if not password and not pin:
            return None, "need_credentials"
        client = self._client()
        try:
            token = await (client.login(password) if password else client.pair(pin))
        except AtomRateLimitError:
            return None, "rate_limited"
        except AtomAuthError:
            return None, "invalid_auth" if password else "invalid_pin"
        except AtomConnectionError:
            return None, "cannot_connect"
        except AtomApiError as err:
            # 400 "No password set — sign in with the Device PIN instead"
            _LOGGER.debug("ATOM auth error: %s", err)
            return None, "no_password_set" if password else "unknown"
        except Exception:
            _LOGGER.exception("Unexpected error while signing in")
            return None, "unknown"
        return token, None

    async def async_step_auth(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            token, err = await self._authenticate(user_input)
            if err:
                errors["base"] = err
            else:
                return self.async_create_entry(
                    title=self._title,
                    data={CONF_HOST: self._host, CONF_PORT: self._port, CONF_TOKEN: token},
                )
        return self.async_show_form(
            step_id="auth",
            data_schema=AUTH_SCHEMA,
            errors=errors,
            description_placeholders={"name": self._title, "host": str(self._host)},
        )

    # ---------------------------------------------------------------- reauth

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        self._host = entry_data[CONF_HOST]
        self._port = entry_data.get(CONF_PORT, DEFAULT_PORT)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            token = None
            if not (err := await self._probe()):
                # Another controller may have this address now. Signing in there would
                # swap the device behind every entity.
                await self.async_set_unique_id(
                    self._version["device_id"], raise_on_progress=False
                )
                self._abort_if_unique_id_mismatch(reason="wrong_device")
                token, err = await self._authenticate(user_input)
            if err:
                errors["base"] = err
            else:
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(), data_updates={CONF_TOKEN: token}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=AUTH_SCHEMA,
            errors=errors,
            description_placeholders={"host": str(self._host)},
        )

    # ----------------------------------------------------------- reconfigure

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            self._host = user_input[CONF_HOST].strip()
            self._port = user_input.get(CONF_PORT, DEFAULT_PORT)
            if err := await self._probe():
                errors["base"] = err
            else:
                # A sign-in request for the old address may still be open.
                await self.async_set_unique_id(
                    self._version["device_id"], raise_on_progress=False
                )
                self._abort_if_unique_id_mismatch(reason="wrong_device")
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_HOST: self._host, CONF_PORT: self._port}
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=entry.data[CONF_HOST]): str,
                    vol.Optional(
                        CONF_PORT, default=entry.data.get(CONF_PORT, DEFAULT_PORT)
                    ): int,
                }
            ),
            errors=errors,
        )
