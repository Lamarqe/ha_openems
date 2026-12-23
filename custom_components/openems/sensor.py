"""Component providing support for OpenEMS sensors."""

from dataclasses import dataclass
from datetime import time
import logging
from typing import TYPE_CHECKING, override

from openems_client.model import ChannelKind, Quantity
from openems_client.openems import OpenEMSComponent, OpenEMSDataHandler

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_ADVANCED_OPTIONS, CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING
from .entity import OpenEMSChannelEntity, channel_description_fields
from .helpers import OpenEMSConfigEntry, component_device

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

DEVICE_CLASSES: dict[Quantity, SensorDeviceClass] = {
    Quantity.APPARENT_POWER: SensorDeviceClass.APPARENT_POWER,
    Quantity.CURRENT: SensorDeviceClass.CURRENT,
    Quantity.DURATION: SensorDeviceClass.DURATION,
    Quantity.ENERGY: SensorDeviceClass.ENERGY,
    Quantity.ENERGY_STORAGE: SensorDeviceClass.ENERGY_STORAGE,
    Quantity.FREQUENCY: SensorDeviceClass.FREQUENCY,
    Quantity.POWER: SensorDeviceClass.POWER,
    Quantity.PRESSURE: SensorDeviceClass.PRESSURE,
    Quantity.REACTIVE_POWER: SensorDeviceClass.REACTIVE_POWER,
    Quantity.STATE_OF_CHARGE: SensorDeviceClass.BATTERY,
    Quantity.TEMPERATURE: SensorDeviceClass.TEMPERATURE,
    Quantity.VOLTAGE: SensorDeviceClass.VOLTAGE,
}


def _state_class(channel: OpenEMSDataHandler) -> SensorStateClass | None:
    if channel.cumulative:
        return SensorStateClass.TOTAL_INCREASING
    if channel.measurement:
        return SensorStateClass.MEASUREMENT
    # codes, IDs, settings and energy values which are no counter have no statistics
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OpenEMSConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up OpenEMS sensor entities."""

    def _create_sensor_entities(
        component: OpenEMSComponent,
    ) -> list[OpenEMSSensorEntity]:
        """Create sensor entities from channel list."""
        device = component_device(entry.runtime_data.edge_device.entry, component)

        entities: list[OpenEMSSensorEntity] = [
            OpenEMSSensorEntity(
                channel,
                OpenEMSSensorDescription(
                    **channel_description_fields(channel),
                    device_class=SensorDeviceClass.ENUM,
                    options=channel.option_keys,
                ),
                device,
            )
            for channel in component.channels_of(ChannelKind.ENUM_SENSOR)
        ]
        entities.extend(
            OpenEMSSensorEntity(
                channel,
                OpenEMSSensorDescription(
                    **channel_description_fields(channel),
                    device_class=DEVICE_CLASSES.get(channel.quantity)
                    if channel.quantity
                    else None,
                    state_class=_state_class(channel),
                    native_unit_of_measurement=channel.unit,
                    # An EV charging session counter resets between sessions.
                    ignore_decreasing=ignore_decreasing
                    and channel.key != "energy_session",
                ),
                device,
            )
            for channel in component.channels_of(ChannelKind.SENSOR)
        )
        entities.extend(
            OpenEMSSensorEntity(
                channel,
                OpenEMSSensorDescription(
                    **channel_description_fields(channel),
                    # text channels describe the devices, eg versions and serial numbers
                    entity_category=EntityCategory.DIAGNOSTIC,
                ),
                device,
            )
            for channel in component.channels_of(ChannelKind.TEXT_SENSOR)
        )
        return entities

    ignore_decreasing: bool = entry.options[CONF_ADVANCED_OPTIONS][
        CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING
    ]
    async_add_entities(
        entity
        for component in entry.runtime_data.enabled_components
        for entity in _create_sensor_entities(component)
    )


@dataclass(frozen=True, kw_only=True)
class OpenEMSSensorDescription(SensorEntityDescription):
    """Definition of OpenEMS sensor attributes."""

    # drop decreasing values of total increasing sensors, see advanced options
    ignore_decreasing: bool = False


class OpenEMSSensorEntity(OpenEMSChannelEntity[OpenEMSDataHandler], SensorEntity):
    """Representation of a sensor."""

    entity_description: OpenEMSSensorDescription

    def __init__(
        self,
        channel: OpenEMSDataHandler,
        entity_description: OpenEMSSensorDescription,
        device_info: dr.DeviceInfo,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(channel, entity_description, device_info)
        self.previous_increasing_value_not_null: float | None = None

    @property
    @override
    def native_value(self) -> str | float | int | None:
        """Return the value of the sensor."""
        val = self._channel.value
        if isinstance(val, int | float) and self._ignore_decrease(val):
            return self.previous_increasing_value_not_null
        if TYPE_CHECKING:
            # time values only come from time properties, not from sensor channels
            assert not isinstance(val, time)
        return val

    def _ignore_decrease(self, val: float) -> bool:
        """Return True if val is a decrease of a total increasing sensor to be ignored."""
        return (
            self.entity_description.state_class == SensorStateClass.TOTAL_INCREASING
            and self.entity_description.ignore_decreasing
            and self.previous_increasing_value_not_null is not None
            and self.previous_increasing_value_not_null > val
        )

    @callback
    @override
    def _handle_channel_update(self) -> None:
        """Remember the last accepted value of total increasing sensors, write the state."""
        val = self._channel.value
        if (
            self.entity_description.state_class == SensorStateClass.TOTAL_INCREASING
            and isinstance(val, int | float)
        ):
            if self._ignore_decrease(val):
                _LOGGER.debug(
                    "Ignoring new backend value %s for %s since it is smaller than the previous value %.1f and state class is total_increasing",
                    val,
                    self.entity_id,
                    self.previous_increasing_value_not_null,
                )
            else:
                self.previous_increasing_value_not_null = val
        self.async_write_ha_state()
