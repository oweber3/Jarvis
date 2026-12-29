"""Pairing with Jarvis from Home Assistant's own pages."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import JarvisBadCode, JarvisClient, JarvisError, JarvisUnreachable, clean_host
from .const import DEFAULT_PORT, DOMAIN

CONF_CODE = "code"


def _schema(host: str = "", port: int = DEFAULT_PORT) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_HOST, default=host): str,
        vol.Required(CONF_PORT, default=port): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
        vol.Required(CONF_CODE): str,
    })


class JarvisConfigFlow(ConfigFlow, domain=DOMAIN):
    """Address and pairing code in, token kept."""

    VERSION = 1

    async def _pair(self, user_input: dict[str, Any], errors: dict[str, str]) -> dict[str, Any] | None:
        """The data to keep, or ``None`` with ``errors`` filled in."""
        host, port = clean_host(user_input[CONF_HOST]), user_input[CONF_PORT]
        client = JarvisClient(async_get_clientsession(self.hass), host, port)
        try:
            paired = await client.pair(user_input[CONF_CODE], self.hass.config.location_name or "Home Assistant")
        except JarvisBadCode:
            errors[CONF_CODE] = "bad_code"
        except JarvisUnreachable:
            errors["base"] = "cannot_connect"
        except JarvisError as err:
            errors["base"] = "forbidden" if err.reason == "forbidden" else "unknown"
        else:
            return {CONF_HOST: host, CONF_PORT: port, CONF_TOKEN: paired["token"]}
        return None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The first pairing."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._async_abort_entries_match({CONF_HOST: clean_host(user_input[CONF_HOST]),
                                             CONF_PORT: user_input[CONF_PORT]})
            if (data := await self._pair(user_input, errors)) is not None:
                return self.async_create_entry(title="Jarvis", data=data)
        given = user_input or {}
        return self.async_show_form(step_id="user", errors=errors,
                                    data_schema=_schema(given.get(CONF_HOST, ""), given.get(CONF_PORT, DEFAULT_PORT)))

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Jarvis removed this pairing."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pair the same entry again, with a new address if the computer has one."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None and (data := await self._pair(user_input, errors)) is not None:
            return self.async_update_reload_and_abort(entry, data_updates=data)
        given = user_input or entry.data
        return self.async_show_form(step_id="reauth_confirm", errors=errors,
                                    data_schema=_schema(given[CONF_HOST], given[CONF_PORT]))
