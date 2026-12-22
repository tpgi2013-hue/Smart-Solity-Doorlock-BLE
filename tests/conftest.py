import pytest

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def _bluetooth(mock_bluetooth):
    """HA's Bluetooth stack with a mocked adapter (the flow lists discoveries)."""
    yield
