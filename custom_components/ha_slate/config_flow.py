"""Config flow: discover (zeroconf) or enter a host, then pair.

Pairing captures the panel's TLS fingerprint (trust on first use) and a
long-term token. A factory pairing code (label on the device) is required if
the panel has one provisioned; otherwise the panel accepts pairing during the
first 15 minutes after power-on while it is unpaired.
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
import probatio

from .client import SlateAuthError, SlateClient, SlateConnectionError, async_fetch_fingerprint
from .const import (
    CONF_DEVICE_ID,
    CONF_FINGERPRINT,
    CONF_PAIRING_CODE,
    CONF_TOKEN,
    DEFAULT_PORT,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

PAIR_ERRORS = {
    "invalid_code": "invalid_code",
    "locked": "locked",
    "pairing_window_closed": "pairing_window_closed",
    "already_paired": "already_paired",
}


class SlateConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add an HA Slate panel to Home Assistant, or pair it again.

    The panel is found by zeroconf discovery (then confirmed by the user) or by a host
    and port entered by hand. Either way the flow fetches the panel's TLS certificate
    fingerprint (trust on first use) and its hello, keyed on its device id so a panel is
    added once, then pairs with the optional factory pairing code. It creates a config
    entry holding the host, port, fingerprint, long-term token and device id. Reauth
    repeats the probe and pairing, aborting if a different panel answers, and updates
    the existing entry instead.
    """

    VERSION = 1

    def __init__(self) -> None:
        self._host: str | None = None
        self._port: int = DEFAULT_PORT
        self._fingerprint: str | None = None
        self._hello: dict[str, Any] = {}

    async def _probe(self) -> None:
        """Fetch the certificate fingerprint and the device's hello."""
        assert self._host
        self._fingerprint = await async_fetch_fingerprint(self._host, self._port)
        client = SlateClient(async_get_clientsession(self.hass), self._host, self._port, self._fingerprint)
        try:
            await client.connect(token=None)
        except SlateAuthError:
            pass  # expected: we only wanted the hello
        finally:
            self._hello = client.hello
            await client.close()
        if not self._hello.get("device_id"):
            raise SlateConnectionError("no hello from device")

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Add a panel by a host and port entered by hand.

        Args:
            user_input: The submitted form (``host`` and ``port``), or None to show it.

        Returns:
            The form (again, with a ``cannot_connect`` error if the panel couldn't be
            reached or sent no hello), the pair step once the panel answered, or an
            ``already_configured`` abort if that panel is already added (its entry's host
            and port are updated to the ones entered).
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            self._host, self._port = user_input[CONF_HOST], user_input[CONF_PORT]
            try:
                await self._probe()
            except SlateConnectionError:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(self._hello["device_id"])
                self._abort_if_unique_id_configured(updates={CONF_HOST: self._host, CONF_PORT: self._port})
                return await self.async_step_pair()
        schema = probatio.Schema(
            {
                probatio.Required(CONF_HOST, default=self._host or ""): str,
                probatio.Required(CONF_PORT, default=self._port): int,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """Handle a panel found by zeroconf discovery.

        Args:
            discovery_info: The mDNS service; its TXT ``id`` is the device id, and its
                optional ``name`` titles the discovery.

        Returns:
            The confirm step, an ``invalid_discovery`` abort if the service has no device
            id, or an ``already_configured`` abort if that panel is already added (its
            entry's host and port are updated to the discovered ones).
        """
        device_id = discovery_info.properties.get("id")
        if not device_id:
            return self.async_abort(reason="invalid_discovery")
        await self.async_set_unique_id(device_id)
        self._abort_if_unique_id_configured(
            updates={CONF_HOST: discovery_info.host, CONF_PORT: discovery_info.port or DEFAULT_PORT}
        )
        self._host, self._port = discovery_info.host, discovery_info.port or DEFAULT_PORT
        name = discovery_info.properties.get("name") or f"HA Slate {device_id[-6:]}"
        self.context["title_placeholders"] = {"name": name}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask the user to confirm adding a discovered panel, then probe it.

        Args:
            user_input: The submitted (empty) confirmation form, or None to show it.

        Returns:
            The confirmation form, the pair step once the panel answered, or a
            ``cannot_connect`` abort if it couldn't be reached or sent no hello.
        """
        if user_input is None:
            return self.async_show_form(
                step_id="zeroconf_confirm", description_placeholders=self.context["title_placeholders"]
            )
        try:
            await self._probe()
        except SlateConnectionError:
            return self.async_abort(reason="cannot_connect")
        return await self.async_step_pair()

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start pairing an already added panel again.

        Reauth starts when the panel refuses the token, or when its certificate no
        longer matches the pinned fingerprint. Either way, the confirm step probes the
        panel and pins the fingerprint it presents now (trust on first use again), so
        reauth can accept a changed certificate.

        Args:
            entry_data: The existing config entry's data; its host and port are reused.

        Returns:
            The reauth confirm step.
        """
        self._host, self._port = entry_data[CONF_HOST], entry_data[CONF_PORT]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask the user to confirm pairing again, then probe the panel.

        Args:
            user_input: The submitted (empty) confirmation form, or None to show it.

        Returns:
            The confirmation form, the pair step once the same panel answered, a
            ``cannot_connect`` abort if it couldn't be reached or sent no hello, or a
            ``wrong_device`` abort if a panel with a different device id answered.
        """
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        try:
            await self._probe()
        except SlateConnectionError:
            return self.async_abort(reason="cannot_connect")
        if self._hello["device_id"] != self._get_reauth_entry().data[CONF_DEVICE_ID]:
            return self.async_abort(reason="wrong_device")
        return await self.async_step_pair()

    async def async_step_pair(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pair with the probed panel, pinned to its fingerprint, for a long-term token.

        Args:
            user_input: The submitted form (an optional factory ``pairing_code``), or
                None to show it.

        Returns:
            The form (again, with an error if pairing failed: ``invalid_code``,
            ``locked``, ``pairing_window_closed``, ``already_paired``, ``pairing_failed``
            for any other refusal, or ``cannot_connect``); otherwise a new config entry,
            or, on reauth, the existing entry updated and reloaded and a
            ``reauth_successful`` abort.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            assert self._host and self._fingerprint
            client = SlateClient(async_get_clientsession(self.hass), self._host, self._port, self._fingerprint)
            try:
                result = await client.connect(pair=True, pairing_code=user_input.get(CONF_PAIRING_CODE) or None)
            except SlateAuthError as err:
                errors["base"] = PAIR_ERRORS.get(err.reason, "pairing_failed")
            except SlateConnectionError:
                errors["base"] = "cannot_connect"
            else:
                data = {
                    CONF_HOST: self._host,
                    CONF_PORT: self._port,
                    CONF_FINGERPRINT: self._fingerprint,
                    CONF_TOKEN: result["token"],
                    CONF_DEVICE_ID: self._hello["device_id"],
                }
                if self.source == SOURCE_REAUTH:
                    return self.async_update_reload_and_abort(self._get_reauth_entry(), data=data)
                return self.async_create_entry(title=self._hello.get("name") or "HA Slate", data=data)
            finally:
                await client.close()
        schema = probatio.Schema({probatio.Optional(CONF_PAIRING_CODE): str})
        return self.async_show_form(
            step_id="pair",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "name": self._hello.get("name", "HA Slate"),
                "fingerprint": (self._fingerprint or "")[:16],
            },
        )
