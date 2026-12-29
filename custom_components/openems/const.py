"""Constants for the Fenecon FEMS & OpenEMS integration."""

from enum import StrEnum

DOMAIN: str = "openems"


class OpenEMSService(StrEnum):
    """Actions of the OpenEMS integration."""

    UPDATE_COMPONENT_CONFIG = "update_component_config"
    WRITE_CHANNEL = "write_channel"
    GET_ENERGY_SCHEDULE = "get_energy_schedule"


class OpenEMSServiceArgument(StrEnum):
    """Fields of the OpenEMS actions."""

    PROPERTIES = "properties"
    CHANNEL = "channel"
    VALUE = "value"
    UPDATE_CYCLE = "update_cycle"
    TIMEOUT = "timeout"
    CONFIG_ENTRY_ID = "config_entry_id"
    START = "start"


CONF_EDGE: str = "edge"
CONF_ADVANCED_OPTIONS: str = "advanced_options"
CONF_FORWARD_INTERVAL: str = "forward_interval"
CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING: str = (
    "ignore_decreasing_if_total_increasing"
)
