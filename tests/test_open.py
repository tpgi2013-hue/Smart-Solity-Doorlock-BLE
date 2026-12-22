"""2.1.1: 'unlocked' at the ack, already-open on one connection, battery sag."""
import asyncio
import base64
import time
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.solity_ble import ble as B
from custom_components.solity_ble.const import DOMAIN

MAC = "AA:BB:CC:DD:EE:FF"
APP = bytes(range(16))


class FakeLock:
    """The door lock: state shared by every connection to it."""

    def __init__(self):
        self.deadbolt = 1
        self.battery = 67
        self.opens = 0  # accepted open commands
        self.connects = 0
        self.connect_delay = 0.0
        self.on_reject = None

    async def connect(self, _cls, _dev, _name, disconnected_callback=None, **_):
        self.connects += 1
        await asyncio.sleep(self.connect_delay)
        return FakeClient(self)


class FakeClient:
    def __init__(self, lock):
        self.lock, self.is_connected, self.cb, self.iv = lock, True, None, None

    async def start_notify(self, _u, cb):
        self.cb = cb

    async def stop_notify(self, _u):
        pass

    async def disconnect(self):
        self.is_connected = False

    async def write_gatt_char(self, _u, data, response=True):
        lk = self.lock
        if B._valid_plain(data) and data[2] == B.CMD_EXCHANGE_KEY:
            rk = bytes(range(8))
            self.iv = APP[:8] + rk
            self.cb(None, B._build(B.ACK_EXCHANGE_KEY, rk))
            return
        cmd = B._decrypt(data, self.iv)[2]

        def send(c, p):
            self.cb(None, B._encrypt(B._build(c, p), self.iv))

        if cmd == B.CMD_AUTH_APP:
            send(B.ACK_AUTH_APP, b"\x00")
        elif cmd == B.CMD_STATUS_REQ:
            send(B.ACK_STATUS, bytes([lk.deadbolt, 1, lk.battery]))
        elif cmd == B.CMD_OPEN:
            if lk.deadbolt != 1 or lk.on_reject:
                send(B.ACK_OPEN, b"\x01")
                if lk.on_reject:
                    fn, lk.on_reject = lk.on_reject, None
                    fn()
            else:
                lk.deadbolt, lk.opens = 0, lk.opens + 1
                send(B.ACK_OPEN, b"\x00")
        elif cmd == B.CMD_LOG_REQ:
            send(B.ACK_LOG, b"\x00\x00")


@pytest.fixture
def lock():
    fake = FakeLock()
    with patch.object(B, "establish_connection", fake.connect), patch.object(
        B.bluetooth, "async_ble_device_from_address", return_value=object()
    ):
        yield fake


async def _setup(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        data={"name": "door", "mac": MAC, "app_key": base64.b64encode(APP).decode()},
        options={"read_log": True, "status_minutes": 30},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry, hass.states.async_entity_ids("lock")[0]


async def _done(hass, entry):
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _unlock(hass, eid):
    return hass.async_create_task(
        hass.services.async_call("lock", "unlock", {"entity_id": eid}, blocking=True)
    )


async def test_unlocked_shown_at_ack(hass, lock):
    entry, eid = await _setup(hass)
    t0 = time.monotonic()
    task = _unlock(hass, eid)
    while hass.states.get(eid).state != "unlocked":
        await asyncio.sleep(0.01)
        assert time.monotonic() - t0 < 2
    assert time.monotonic() - t0 < 0.3 and not task.done()
    await task
    assert lock.opens == 1 and hass.states.get(eid).state == "unlocked"
    await _done(hass, entry)


async def test_already_open_uses_one_connection(hass, lock):
    entry, eid = await _setup(hass)
    lock.deadbolt, before = 0, lock.connects  # opened with the password
    await _unlock(hass, eid)
    assert lock.connects == before + 1 and lock.opens == 0
    assert hass.states.get(eid).state == "unlocked"
    await _done(hass, entry)


async def test_motor_still_turning_when_rejected(hass, lock):
    entry, eid = await _setup(hass)
    before = lock.connects
    loop = asyncio.get_running_loop()
    lock.on_reject = lambda: loop.call_later(0.4, setattr, lock, "deadbolt", 0)
    await _unlock(hass, eid)
    assert lock.connects == before + 1 and lock.opens == 0
    assert hass.states.get(eid).state == "unlocked"
    await _done(hass, entry)


async def test_stale_rejection_is_retried_soon_but_not_late(hass, lock):
    entry, eid = await _setup(hass)
    lock.on_reject = lambda: None  # says "already", yet stays locked
    await _unlock(hass, eid)
    assert lock.opens == 1

    lock.deadbolt = 1
    lock.on_reject = lambda: None
    with patch("custom_components.solity_ble.lock.OPEN_RETRY_MAX_SECONDS", 0), pytest.raises(
        HomeAssistantError
    ):
        await _unlock(hass, eid)
    assert lock.opens == 1  # not opened a second time
    await _done(hass, entry)


async def test_battery_sag(hass):
    c = B.SolityBleClient(hass, MAC, APP)
    now = [1000.0]

    def read(level):
        return c._rest_corrected(B.SolityStatus(deadbolt=1, battery=level)).battery

    with patch.object(B.time, "monotonic", lambda: now[0]):
        assert read(67) == 67
        assert read(66) == 66  # ordinary drain
        assert read(58) == 66  # keypad lit, motor has not run yet
        now[0] += 2
        assert read(58) == 66
        now[0] += 15
        assert read(67) == 67  # recovered
        now[0] += 100
        assert read(58) == 67  # next visitor: not confirmed by the earlier dip
        now[0] += 61
        assert read(58) == 58  # stays low: real
        c._motor_at = now[0]
        assert read(50) == 58  # our own open
