"""Tests for the OpenEMS sensor platform."""

from datetime import timedelta
import json
from pathlib import Path
from unittest.mock import MagicMock

from freezegun.api import FrozenDateTimeFactory
from openems_client.model import ChannelKind
from openems_client.testing import FakeConnection
import pytest
from syrupy.assertion import SnapshotAssertion

from custom_components import openems
from custom_components.openems.const import CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING
from homeassistant.components.sensor import SensorStateClass
from homeassistant.config_entries import RELOAD_AFTER_UPDATE_DELAY
from homeassistant.const import STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    snapshot_platform,
)

from .conftest import fake_connection, setup_integration

GRID_BUY_ENERGY = "sensor.fems12345_sum_grid_buy_active_energy"
GRID_POWER = "sensor.fems12345_sum_grid_active_power"
EV_SESSION_ENERGY = "sensor.fems12345_evcs0_energy_session"
# not a primary channel, so disabled by default
CELL_TEMPERATURE = "sensor.fems12345_ess0_max_cell_temperature"


@pytest.fixture
def platforms() -> list[Platform]:
    """Set up the sensor platform only."""
    return [Platform.SENSOR]


@pytest.mark.usefixtures("entity_registry_enabled_by_default", "init_integration")
async def test_entities(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the sensor entities."""
    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


@pytest.mark.usefixtures("init_integration")
async def test_state_follows_channel_data(
    hass: HomeAssistant, mock_openems_client: MagicMock
) -> None:
    """Channel data sent by the edge updates the state."""
    connection = fake_connection(mock_openems_client)

    connection.push_current_data({"_sum/GridActivePower": 1500})
    await hass.async_block_till_done()
    assert hass.states.get(GRID_POWER).state == "1500"

    # the library reports the connection loss, the entities become unavailable
    connection.lose_connection()
    await hass.async_block_till_done()
    assert hass.states.get(GRID_POWER).state == STATE_UNAVAILABLE

    connection.push_current_data({"_sum/GridActivePower": 1600})
    await hass.async_block_till_done()
    assert hass.states.get(GRID_POWER).state == "1600"


@pytest.mark.parametrize(
    ("mock_config_entry", "expected"),
    [
        pytest.param(
            {CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING: True}, "7006850", id="ignored"
        ),
        pytest.param(
            {CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING: False},
            "7000000",
            id="accepted",
        ),
    ],
    indirect=["mock_config_entry"],
)
@pytest.mark.usefixtures("init_integration")
async def test_decreasing_total_increasing_value(
    hass: HomeAssistant, mock_openems_client: MagicMock, expected: str
) -> None:
    """A decreasing total increasing value is dropped if the option is set."""
    fake_connection(mock_openems_client).push_current_data(
        {"_sum/GridBuyActiveEnergy": 7000000}
    )
    await hass.async_block_till_done()

    assert hass.states.get(GRID_BUY_ENERGY).state == expected


@pytest.mark.parametrize(
    "mock_config_entry",
    [
        pytest.param(
            {CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING: False}, id="filter-off"
        ),
        pytest.param(
            {CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING: True}, id="filter-on"
        ),
    ],
    indirect=True,
)
@pytest.mark.parametrize("channel_data", [{"evcs0/EnergySession": 5000}], indirect=True)
@pytest.mark.usefixtures("entity_registry_enabled_by_default", "init_integration")
async def test_ev_session_energy_resets(
    hass: HomeAssistant, mock_openems_client: MagicMock
) -> None:
    """An EV session reset is accepted even with the decrease filter on."""
    connection = fake_connection(mock_openems_client)
    readings = (5000, 0, 2000)
    states = []
    for value in readings:
        connection.push_current_data({"evcs0/EnergySession": value})
        await hass.async_block_till_done()
        state = hass.states.get(EV_SESSION_ENERGY)
        assert state is not None
        assert state.attributes["state_class"] == SensorStateClass.TOTAL_INCREASING
        states.append(state.state)
    assert states == [str(value) for value in readings]


@pytest.mark.usefixtures("init_integration")
async def test_enum_options_are_translated(mock_openems_client: MagicMock) -> None:
    """Every option of the enum sensors has a translated state."""
    strings = json.loads(
        (Path(openems.__file__).parent / "strings.json").read_text(encoding="utf-8")
    )
    sensors = strings["entity"]["sensor"]
    for component in mock_openems_client.backend.the_edge.components.values():
        for channel in component.channels_of(ChannelKind.ENUM_SENSOR):
            missing = set(channel.option_keys) - set(sensors[channel.key]["state"])
            assert not missing, (channel.unique_id, missing)


async def _subscribed_channels(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, connection: FakeConnection
) -> list[str]:
    """Return the channels of the last subscription, after the next update of it."""
    freezer.tick(timedelta(seconds=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    return next(
        request.params["channels"]
        for request in reversed(connection.requests)
        if request.method == "subscribeChannels"
    )


async def test_non_primary_sensor_is_enabled_on_request(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
) -> None:
    """A non-primary sensor is disabled and its channel unsubscribed until enabled."""
    # set up with the frozen time, so that the subscription updates follow it
    await setup_integration(hass, mock_config_entry)
    entity_entry = entity_registry.async_get(CELL_TEMPERATURE)
    assert entity_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(CELL_TEMPERATURE) is None
    connection = fake_connection(mock_openems_client)
    assert "ess0/MaxCellTemperature" not in await _subscribed_channels(
        hass, freezer, connection
    )

    entity_registry.async_update_entity(CELL_TEMPERATURE, disabled_by=None)
    freezer.tick(timedelta(seconds=RELOAD_AFTER_UPDATE_DELAY + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    # the reload created a new backend
    connection = fake_connection(mock_openems_client)
    assert "ess0/MaxCellTemperature" in await _subscribed_channels(
        hass, freezer, connection
    )
    connection.push_current_data({"ess0/MaxCellTemperature": 25})
    await hass.async_block_till_done()
    assert hass.states.get(CELL_TEMPERATURE).state == "25"
