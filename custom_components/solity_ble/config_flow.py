"""Config flow for Solity BLE (direct).

Two ways to get the lock's app key:

* **account** — log in once with the lock owner's Smart Solity account; the
  flow reads the app key from the cloud and forgets the password.
* **manual** — paste the Bluetooth MAC and the base64 app key.

The Bluetooth MAC comes from HA's Bluetooth discovery (the lock advertises as
``SS_xxxxxx`` with service 48400001-…) or is typed in.
"""
from __future__ import annotations

import re
from typing import Any

import voluptuous as vol

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .ble import SolityBleError, parse_app_key
from .cloud import (
    CloudLock,
    SolityCloudAuthError,
    SolityCloudError,
    async_fetch_locks,
)
from .const import (
    CONF_APP_KEY,
    CONF_MAC,
    CONF_NAME,
    CONF_READ_LOG,
    CONF_SLOT_NAMES,
    CONF_STATUS_MINUTES,
    DEFAULT_READ_LOG,
    DEFAULT_STATUS_MINUTES,
    DOMAIN,
    MAX_STATUS_MINUTES,
    MIN_STATUS_MINUTES,
)

_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
SOLITY_SERVICE_UUID = "48400001-b5a3-f393-e0a9-e50e24dcca9e"
DEFAULT_NAME = "현관 도어락 (BLE)"
# New entries start with access-log reading off: reading empties the lock's
# log, so it disappears from the Smart Solity app.
NEW_ENTRY_READ_LOG = False

CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_LOCK = "lock"

MANUAL_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_NAME, default=DEFAULT_NAME): str,
        vol.Required(CONF_MAC): str,
        vol.Required(CONF_APP_KEY): str,
        vol.Required(CONF_READ_LOG, default=NEW_ENTRY_READ_LOG): bool,
    }
)


def _is_solity(info: BluetoothServiceInfoBleak) -> bool:
    return SOLITY_SERVICE_UUID in [u.lower() for u in info.service_uuids] or (
        (info.name or "").startswith("SS_")
    )


class SolityBleConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the Solity BLE config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._mac: str | None = None  # from discovery or the user's pick
        self._locks: list[CloudLock] = []
        self._lock: CloudLock | None = None

    # ---- entry points -----------------------------------------------------

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """A Solity lock seen by HA's Bluetooth (adapter or proxy)."""
        await self.async_set_unique_id(discovery_info.address.upper())
        self._abort_if_unique_id_configured()
        self._mac = discovery_info.address.upper()
        self.context["title_placeholders"] = {
            "name": discovery_info.name or self._mac
        }
        return await self.async_step_user()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["account", "manual"])

    # ---- account: app key from the Smart Solity cloud ------------------------

    async def async_step_account(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                locks = await async_fetch_locks(
                    async_get_clientsession(self.hass),
                    user_input[CONF_EMAIL],
                    user_input[CONF_PASSWORD],
                )
            except SolityCloudAuthError:
                errors["base"] = "invalid_auth"
            except SolityCloudError:
                errors["base"] = "cannot_connect"
            else:
                owned = [lock for lock in locks if lock.app_key]
                if not locks:
                    errors["base"] = "no_locks"
                elif not owned:
                    errors["base"] = "no_app_key"
                else:
                    self._locks = owned
                    return await self.async_step_pick_lock()

        return self.async_show_form(
            step_id="account",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.EMAIL)
                    ),
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_pick_lock(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Which of the account's locks (skipped when there is only one)."""
        locks = self._locks
        if self._mac:  # discovered: prefer the lock whose record names this MAC
            match = [lock for lock in locks if lock.mentions_mac(self._mac)]
            if len(match) == 1:
                locks = match
        if user_input is None and len(locks) == 1:
            user_input = {CONF_LOCK: locks[0].device_id}
        if user_input is not None:
            self._lock = next(
                lock for lock in self._locks if lock.device_id == user_input[CONF_LOCK]
            )
            return await self.async_step_finish()

        return self.async_show_form(
            step_id="pick_lock",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LOCK): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=lock.device_id, label=lock.name)
                                for lock in locks
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    def _discovered_macs(self) -> list[tuple[str, str]]:
        """Solity locks HA's Bluetooth sees now and not yet configured."""
        configured = self._async_current_ids(include_ignore=False)
        found: dict[str, str] = {}
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
            mac = info.address.upper()
            if _is_solity(info) and mac not in configured:
                found[mac] = info.name or mac
        return sorted(found.items())

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Bluetooth MAC (pre-filled when known), name and access-log choice."""
        assert self._lock is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            mac = user_input[CONF_MAC].strip().upper()
            if not _MAC_RE.match(mac):
                errors[CONF_MAC] = "invalid_mac"
            else:
                return await self._create(
                    user_input[CONF_NAME],
                    mac,
                    self._lock.app_key or "",
                    user_input[CONF_READ_LOG],
                )

        mac = self._mac
        if mac is None:
            seen = self._discovered_macs()
            match = [m for m, _ in seen if self._lock.mentions_mac(m)]
            if len(match) == 1:
                mac = match[0]
            elif len(seen) == 1:
                mac = seen[0][0]
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=self._lock.name or DEFAULT_NAME): str,
                vol.Required(CONF_MAC, default=mac or vol.UNDEFINED): str,
                vol.Required(CONF_READ_LOG, default=NEW_ENTRY_READ_LOG): bool,
            }
        )
        return self.async_show_form(
            step_id="finish",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            description_placeholders={
                "found": ", ".join(f"{name} ({m})" for m, name in self._discovered_macs())
                or "-"
            },
            errors=errors,
        )

    # ---- manual -----------------------------------------------------------

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            mac = user_input[CONF_MAC].strip().upper()
            app_key = user_input[CONF_APP_KEY].strip()
            if not _MAC_RE.match(mac):
                errors[CONF_MAC] = "invalid_mac"
            else:
                try:
                    parse_app_key(app_key)
                except SolityBleError:
                    errors[CONF_APP_KEY] = "invalid_app_key"
            if not errors:
                return await self._create(
                    user_input[CONF_NAME], mac, app_key, user_input[CONF_READ_LOG]
                )

        suggested = user_input or ({CONF_MAC: self._mac} if self._mac else None)
        return self.async_show_form(
            step_id="manual",
            data_schema=self.add_suggested_values_to_schema(MANUAL_SCHEMA, suggested),
            errors=errors,
        )

    async def _create(
        self, name: str, mac: str, app_key: str, read_log: bool
    ) -> ConfigFlowResult:
        await self.async_set_unique_id(mac, raise_on_progress=False)
        self._abort_if_unique_id_configured()
        name = name.strip()
        return self.async_create_entry(
            title=name or "Solity Doorlock (BLE)",
            data={CONF_NAME: name, CONF_MAC: mac, CONF_APP_KEY: app_key},
            options={CONF_READ_LOG: read_log},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return SolityBleOptionsFlow()


class SolityBleOptionsFlow(OptionsFlow):
    """Options: status poll interval, access-log reading, slot names."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        opts = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_STATUS_MINUTES,
                        default=opts.get(CONF_STATUS_MINUTES, DEFAULT_STATUS_MINUTES),
                    ): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_STATUS_MINUTES, max=MAX_STATUS_MINUTES),
                    ),
                    vol.Required(
                        CONF_READ_LOG,
                        default=opts.get(CONF_READ_LOG, DEFAULT_READ_LOG),
                    ): bool,
                    vol.Optional(
                        CONF_SLOT_NAMES,
                        description={"suggested_value": opts.get(CONF_SLOT_NAMES, "")},
                    ): TextSelector(TextSelectorConfig(multiline=True)),
                }
            ),
        )
