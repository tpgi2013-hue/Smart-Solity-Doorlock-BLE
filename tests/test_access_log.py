"""2.1.0: the access-log sensor shows today's count, the list in 'entries'."""
from datetime import timedelta
from types import SimpleNamespace

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockEntityPlatform,
    async_fire_time_changed,
)

from custom_components.solity_ble.coordinator import SolityAccess
from custom_components.solity_ble.sensor import SolityBleAccessLogSensor



class FakeCoordinator:
    def __init__(self):
        self.listeners = []

    def add_access_listener(self, cb):
        self.listeners.append(cb)
        return lambda: self.listeners.remove(cb)

    def push(self, access):
        for cb in list(self.listeners):
            cb(access)


def _access(at, method="실내", event_type="open", opener=None):
    return SolityAccess(event_type, method, 32, None, None, at, 67, "log", opener)


async def _sensor(hass):
    coord = FakeCoordinator()
    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=coord),
        data={"mac": "AA:BB:CC:DD:EE:FF", "name": "현관"},
    )
    sensor = SolityBleAccessLogSensor(entry)
    await MockEntityPlatform(hass).async_add_entities([sensor])
    await hass.async_block_till_done()
    return sensor, coord


async def test_counts_today_sorted_and_resets_at_midnight(hass, freezer):
    await hass.config.async_set_time_zone("Asia/Seoul")
    freezer.move_to("2026-12-22 13:00:00+09:00")
    sensor, coord = await _sensor(hass)
    ENTITY = sensor.entity_id
    assert ENTITY
    assert hass.states.get(ENTITY).state == "0"

    now = dt_util.now()
    coord.push(_access(now - timedelta(minutes=5)))
    coord.push(_access(now, opener="얼굴인식 (지완)"))
    coord.push(_access(now - timedelta(hours=1), method="비밀번호"))  # late, today
    coord.push(_access(now - timedelta(days=1)))  # yesterday: not counted
    coord.push(_access(now, event_type="close"))  # closes are not opens
    coord.push(_access(now, opener="얼굴인식 (지완)"))  # same entry again

    st = hass.states.get(ENTITY)
    assert st.state == "3"
    assert st.attributes["entries"] == [
        "13:00:00 얼굴인식 (지완)",
        "12:55:00 실내",
        "12:00:00 비밀번호",
    ]
    assert st.attributes["date"] == "2026-12-22"

    freezer.move_to("2026-12-23 00:00:00+09:00")
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    st = hass.states.get(ENTITY)
    assert st.state == "0" and st.attributes["entries"] == []
    assert st.attributes["date"] == "2026-12-23"
