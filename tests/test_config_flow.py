"""2.0.0 setup flow: account sign-in, Bluetooth discovery, manual entry."""
from unittest.mock import patch

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from homeassistant import config_entries
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.solity_ble.cloud import (
    CloudLock,
    SolityCloudAuthError,
    parse_locks,
)
from custom_components.solity_ble.const import DOMAIN

MAC = "2C:02:9F:52:6B:43"
KEY = "AAECAwQFBgcICQoLDA0ODw=="  # 16 bytes
UUID = "48400001-b5a3-f393-e0a9-e50e24dcca9e"
FETCH = "custom_components.solity_ble.config_flow.async_fetch_locks"
SEEN = "custom_components.solity_ble.config_flow.bluetooth.async_discovered_service_info"
SETUP = "custom_components.solity_ble.async_setup_entry"


def _info(mac=MAC, name="SS_526B43"):
    adv = AdvertisementData(
        local_name=name,
        manufacturer_data={0xFFFF: b"HG\x00" + bytes.fromhex(mac.replace(":", "")) + b"\xcd"},
        service_data={},
        service_uuids=[UUID],
        tx_power=None,
        rssi=-60,
        platform_data=(),
    )
    return BluetoothServiceInfoBleak.from_device_and_advertisement_data(
        BLEDevice(mac, name, {}), adv, "local", 0.0, True
    )


def _lock(device_id="M1", name="현관", key=KEY, raw=None):
    return CloudLock(device_id, name, key, raw or {"myDeviceId": device_id})


async def test_account_single_lock_one_discovered(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "account"}
    )
    with patch(FETCH, return_value=[_lock()]), patch(SEEN, return_value=[_info()]):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "a@b.c", "password": "pw"}
        )
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "finish"
        schema = {str(k): k for k in result["data_schema"].schema}
        assert schema["mac"].default() == MAC  # pre-filled from discovery
        assert schema["read_log"].default() is False
        with patch(SETUP, return_value=True):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"name": "현관", "mac": MAC, "read_log": False}
            )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"name": "현관", "mac": MAC, "app_key": KEY}
    assert result["options"] == {"read_log": False}
    assert result["result"].unique_id == MAC


async def test_bluetooth_discovery_then_account_picks_matching_lock(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=_info()
    )
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "account"}
    )
    other = _lock("M2", "창고", raw={"myDeviceId": "M2", "bleMac": "11:22:33:44:55:66"})
    mine = _lock("M1", "현관", raw={"myDeviceId": "M1", "bleMac": MAC.lower()})
    with patch(FETCH, return_value=[other, mine]), patch(SEEN, return_value=[]):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "a@b.c", "password": "pw"}
        )
        # the record naming the discovered MAC is chosen without asking
        assert result["step_id"] == "finish"
        with patch(SETUP, return_value=True):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"name": "현관", "mac": MAC, "read_log": True}
            )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["app_key"] == KEY
    assert result["options"] == {"read_log": True}


async def test_account_errors(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "account"}
    )
    with patch(FETCH, side_effect=SolityCloudAuthError("x")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "a@b.c", "password": "bad"}
        )
    assert result["errors"] == {"base": "invalid_auth"}
    with patch(FETCH, return_value=[_lock(key=None)]):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "a@b.c", "password": "pw"}
        )
    assert result["errors"] == {"base": "no_app_key"}
    with patch(FETCH, return_value=[]):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "a@b.c", "password": "pw"}
        )
    assert result["errors"] == {"base": "no_locks"}


async def test_account_two_locks_asks(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "account"}
    )
    with patch(FETCH, return_value=[_lock("M1"), _lock("M2", "창고")]), patch(
        SEEN, return_value=[]
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "a@b.c", "password": "pw"}
        )
        assert result["step_id"] == "pick_lock"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"lock": "M2"}
        )
        assert result["step_id"] == "finish"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"name": "창고", "mac": "bad", "read_log": False}
        )
        assert result["errors"] == {"mac": "invalid_mac"}


async def test_manual_entry_and_duplicate(hass):
    MockConfigEntry(domain=DOMAIN, unique_id="AA:BB:CC:DD:EE:FF").add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "manual"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"name": "x", "mac": MAC.lower(), "app_key": "!!", "read_log": False},
    )
    assert result["errors"] == {"app_key": "invalid_app_key"}
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"name": "x", "mac": MAC.lower(), "app_key": KEY, "read_log": False},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["mac"] == MAC and result["options"] == {"read_log": False}

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "manual"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"name": "x", "mac": "AA:BB:CC:DD:EE:FF", "app_key": KEY, "read_log": False},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_discovery_of_configured_lock_aborts(hass):
    MockConfigEntry(domain=DOMAIN, unique_id=MAC).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=_info()
    )
    assert result["type"] is FlowResultType.ABORT


def test_parse_locks_finds_nested_key_and_skips_members():
    contents = {
        "myDeviceList": [
            {"myDeviceId": "M1", "myDeviceNickName": "현관", "deviceInfo": {"regDeviceAppKey": KEY}},
        ],
        "shareDeviceList": [{"myDeviceId": "M2", "myDeviceNickName": "공유"}],
        "count": 2,
    }
    locks = parse_locks(contents)
    assert [(lock.device_id, lock.app_key) for lock in locks] == [("M1", KEY), ("M2", None)]
    assert _lock(raw={"mac": "2c029f526b43"}).mentions_mac(MAC)
    assert not _lock(raw={"mac": "112233445566"}).mentions_mac(MAC)
