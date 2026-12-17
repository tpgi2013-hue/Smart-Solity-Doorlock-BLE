"""Switch platform for Solity BLE: connection standby + mute (etiquette mode).

Holds a connected + authenticated BLE session ("standby") so the next command
skips connection setup.

On: connect + authenticate to the lock now and keep the session, so an open
that follows (face recognition a few seconds after presence) skips the BLE
connection setup. Off: drop the session at once. The session also ends after
an open/close, or after PREWARM_MAX_SECONDS as a safety cap; the switch then
turns itself off.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from homeassistant.const import EntityCategory

from . import SolityBleConfigEntry
from .ble import SolityBleError
from .const import CONF_MAC, DOMAIN, PREWARM_MAX_SECONDS
from .entity import SolityBleSettingEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SolityBleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Solity BLE switches."""
    async_add_entities([SolityBleStandbySwitch(entry), SolityBleMuteSwitch(entry)])


class SolityBleMuteSwitch(SolityBleSettingEntity, SwitchEntity):
    """Mute (etiquette mode); writing it keeps the volume level."""

    _attr_icon = "mdi:volume-off"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: SolityBleConfigEntry) -> None:
        super().__init__(entry, "mute")

    @property
    def is_on(self) -> bool | None:
        f = self.function
        if f is None or f.mute is None:
            return None
        return f.mute == 1

    async def _write(self, on: bool) -> None:
        try:
            await self.coordinator.async_set_mute(on)
        except SolityBleError as err:
            raise HomeAssistantError(f"도어락 무음 변경 실패: {err}") from err

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._write(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._write(False)


class SolityBleStandbySwitch(SwitchEntity):
    """Hold a connected + authenticated BLE session while on."""

    _attr_has_entity_name = True
    _attr_translation_key = "standby"
    _attr_icon = "mdi:bluetooth-connect"
    _attr_should_poll = False

    def __init__(self, entry: SolityBleConfigEntry) -> None:
        self._client = entry.runtime_data.client
        mac = entry.data[CONF_MAC]
        self._attr_unique_id = f"{mac}_ble_prewarm_switch"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, mac)})

    @property
    def is_on(self) -> bool:
        return self._client.holding

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # Keep-alive reconnects: how often the lock dropped a held link.
        return {
            "hold_reconnects": self._client.hold_reconnects,
            "keepalive_reconnects": self._client.keepalive_reconnects,
        }

    async def async_added_to_hass(self) -> None:
        self._client.set_hold_listener(self._hold_changed)

    async def async_will_remove_from_hass(self) -> None:
        self._client.set_hold_listener(None)

    @callback
    def _hold_changed(self) -> None:
        if self.hass is not None:
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        try:
            await self._client.async_prewarm(PREWARM_MAX_SECONDS)
        except SolityBleError as err:
            raise HomeAssistantError(f"BLE 연결 대기 실패: {err}") from err

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._client.async_release()
