"""Lock platform for Solity BLE (direct).

The real deadbolt state comes from the lock's status frame (read on a timer
and after every command). Right after an open the entity shows 'unlocked'
optimistically for the lock's auto-relock window, then falls back to the real
status. The entity is always available — opening over BLE must work even when
the cloud side is down, which is the whole point.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from homeassistant.components.lock import LockEntity, LockEntityFeature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
import voluptuous as vol

from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import SolityBleConfigEntry
from .ble import SolityBleError, SolityBleRejected
from .const import (
    CONF_MAC,
    CONF_NAME,
    DOMAIN,
    MANUFACTURER,
    MODEL,
    OPEN_RETRY_MAX_SECONDS,
    OPTIMISTIC_UNLOCK_SECONDS,
)
from .coordinator import SolityBleCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SolityBleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Solity BLE lock."""
    async_add_entities([SolityBleLock(entry)])
    # solity_ble.open: lock.open plus who is opening, for the access list
    # (e.g. opener: "얼굴인식 (재현)").
    entity_platform.async_get_current_platform().async_register_entity_service(
        "open", {vol.Optional("opener"): cv.string}, "async_open_by"
    )


class SolityBleLock(CoordinatorEntity[SolityBleCoordinator], LockEntity):
    """A Solity door lock opened directly over BLE."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = LockEntityFeature.OPEN

    def __init__(self, entry: SolityBleConfigEntry) -> None:
        super().__init__(entry.runtime_data.coordinator)
        self._client = entry.runtime_data.client
        mac = entry.data[CONF_MAC]
        self._attr_unique_id = f"{mac}_ble_lock"
        self._optimistic_unlocked = False
        self._cancel_relock = None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, mac)},
            connections={("bluetooth", mac)},
            name=entry.data.get(CONF_NAME) or "Solity Doorlock (BLE)",
            manufacturer=MANUFACTURER,
            model=MODEL,
        )

    @property
    def available(self) -> bool:
        # Always available: BLE open must work regardless of cloud/poll state.
        return True

    @property
    def is_locked(self) -> bool | None:
        if self._optimistic_unlocked:
            return False
        data = self.coordinator.data
        if data is not None and data.is_locked is not None:
            return data.is_locked
        return True  # assume locked until a status read says otherwise

    @callback
    def _clear_relock(self) -> None:
        if self._cancel_relock is not None:
            self._cancel_relock()
            self._cancel_relock = None

    async def _opener_from_context(self) -> str | None:
        """Name who sent this open: the automation/script, else the HA user."""
        ctx = self._context
        if ctx is None:
            return None
        name = self.coordinator.run_name(ctx.id) or self.coordinator.run_name(
            ctx.parent_id
        )
        if name:
            return f"원격 ({name})"
        if ctx.user_id:
            user = await self.hass.auth.async_get_user(ctx.user_id)
            if user is not None and user.name:
                return f"원격 ({user.name})"
        return None

    async def async_open_by(self, opener: str | None = None) -> None:
        """solity_ble.open service."""
        await self.async_unlock(opener=opener)

    async def async_unlock(self, **kwargs: Any) -> None:
        """Retract the deadbolt over BLE (optimistic until auto-relock)."""
        # Resolve before any await: the entity context can be replaced by a
        # later call while this one waits on BLE.
        opener = kwargs.get("opener") or await self._opener_from_context()
        started = time.monotonic()

        @callback
        def _accepted() -> None:
            # The lock took the command: show 'unlocked' now, not after the
            # status/log reads and hang-up that follow (~0.5 s).
            if opener:
                self.coordinator.note_remote_open(opener)
            self._show_unlocked()

        try:
            status = await self._client.async_open(on_ack=_accepted)
        except SolityBleRejected as err:
            if self._rejected_state_is(err, False) or await self._real_state_is(False):
                # Already open (keypad, card or from inside) — nothing to do.
                _LOGGER.info("Solity BLE open skipped: deadbolt already open")
                self.async_write_ha_state()
                return
            if time.monotonic() - started > OPEN_RETRY_MAX_SECONDS:
                # Checking took long (slow reconnect). The door was open when
                # the lock answered and has locked since: opening it again now
                # would unlock a door nobody is waiting at.
                _LOGGER.warning("Solity BLE open not repeated: door was already open")
                raise HomeAssistantError(
                    "도어락이 이미 열려 있다고 답한 뒤 다시 잠겨 열기를 반복하지 않음"
                ) from err
            # The lock said "already" but reads locked: a stale answer.
            # Try once more on a fresh connection.
            _LOGGER.warning("Solity BLE open rejected while locked (%s), retrying", err)
            try:
                status = await self._client.async_open(on_ack=_accepted)
            except SolityBleError as err2:
                _LOGGER.warning("Solity BLE open failed: %s", err2)
                raise HomeAssistantError(f"BLE 열림 실패: {err2}") from err2
        except SolityBleError as err:
            _LOGGER.warning("Solity BLE open failed: %s", err)
            raise HomeAssistantError(f"BLE 열림 실패: {err}") from err

        # The captured status predates the open (battery/counts valid): only for
        # the sensors, the entity shows 'unlocked' since _accepted.
        self.coordinator.apply_status(status)

    @callback
    def _show_unlocked(self) -> None:
        """Show 'unlocked' for the auto-relock window, then the real state."""
        self._clear_relock()
        self._optimistic_unlocked = True
        self.async_write_ha_state()

        async def _end_optimism() -> None:
            # Read the real state first and only then drop the optimistic
            # 'unlocked', so the entity never flashes 'locked' before the read.
            try:
                await self.coordinator.async_refresh()
            finally:
                self._optimistic_unlocked = False
                self.async_write_ha_state()

        @callback
        def _relock(_now) -> None:
            self._cancel_relock = None
            self.hass.async_create_task(_end_optimism())

        self._cancel_relock = async_call_later(
            self.hass, OPTIMISTIC_UNLOCK_SECONDS, _relock
        )

    @callback
    def _rejected_state_is(self, err: SolityBleRejected, locked: bool) -> bool:
        """State read together with the rejection (no second connection)."""
        if err.status is None or err.status.is_locked is not locked:
            return False
        self.coordinator.accept_read(err.status)
        return True

    async def _real_state_is(self, locked: bool) -> bool:
        """After a rejected command, re-read status so the state is real.

        Returns True when the fresh status says the deadbolt is already in the
        wanted position (the command was rejected because nothing to do).
        """
        await self.coordinator.async_refresh()
        data = self.coordinator.data
        return data is not None and data.is_locked is locked

    async def async_open(self, **kwargs: Any) -> None:
        await self.async_unlock(**kwargs)

    async def async_lock(self, **kwargs: Any) -> None:
        """Throw the deadbolt over BLE."""
        try:
            status = await self._client.async_close()
        except SolityBleRejected as err:
            if self._rejected_state_is(err, True) or await self._real_state_is(True):
                # Already locked — the shown state was stale.
                _LOGGER.info("Solity BLE close skipped: deadbolt already locked")
                self._clear_relock()
                self._optimistic_unlocked = False
                self.async_write_ha_state()
                return
            _LOGGER.warning("Solity BLE close rejected while open (%s), retrying", err)
            try:
                status = await self._client.async_close()
            except SolityBleError as err2:
                _LOGGER.warning("Solity BLE close failed: %s", err2)
                raise HomeAssistantError(f"BLE 잠금 실패: {err2}") from err2
        except SolityBleError as err:
            _LOGGER.warning("Solity BLE close failed: %s", err)
            raise HomeAssistantError(f"BLE 잠금 실패: {err}") from err
        self._clear_relock()
        self._optimistic_unlocked = False
        self.coordinator.apply_status(status)
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        # A fresh status read corrects the real state once optimism expires.
        if not self._optimistic_unlocked:
            super()._handle_coordinator_update()

    async def async_will_remove_from_hass(self) -> None:
        self._clear_relock()
        self.coordinator.cancel_recheck()
        await super().async_will_remove_from_hass()
