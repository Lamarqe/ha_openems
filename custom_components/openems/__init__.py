"""The Fenecon FEMS & OpenEMS integration."""

import asyncio
from functools import partial
import hashlib
import logging
from pathlib import Path
from typing import Any

from openems_client.client import OpenEMSClient
from openems_client.const import CONN_TYPE_DIRECT_EDGE
from openems_client.edge_config import edge_hostname
from openems_client.exceptions import (
    OpenEMSAuthError,
    OpenEMSConnectionError,
    OpenEMSError,
)
from openems_client.helpers import base_hostname, edge_identifier
from openems_client.openems import CONFIG, OpenEMSBackend, OpenEMSComponent

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_TYPE, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_registry import async_migrate_entries
from homeassistant.helpers.event import async_track_device_registry_updated_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import UNDEFINED, ConfigType

from . import const as c
from .helpers import (
    DeviceRuntimeData,
    OpenEMSConfigEntry,
    RuntimeData,
    component_device,
    component_identifier,
    component_store,
    map_user_input,
)
from .services import async_setup_services

CONFIG_SCHEMA = cv.empty_config_schema(c.DOMAIN)

# options key of the component selection of configuration version 4
CONF_COMPONENTS = "components"

_LOGGER = logging.getLogger(__name__)

# dashboard cards, served and loaded by the integration
_CARDS_URL = f"/{c.DOMAIN}/openems-cards.js"
_CARDS_PATH = Path(__file__).parent / "frontend" / "openems-cards.js"

# seconds between checks of a cached edge configuration which failed
_CHECK_RETRY_INTERVAL = 60


_PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
    Platform.UPDATE,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the OpenEMS integration."""
    async_setup_services(hass)
    await _async_register_cards(hass)
    return True


async def _async_register_cards(hass: HomeAssistant) -> None:
    """Serve the dashboard cards and load them in the frontend."""
    await hass.http.async_register_static_paths(
        [StaticPathConfig(_CARDS_URL, str(_CARDS_PATH), cache_headers=True)]
    )
    # the hash makes browsers load the file again when it has changed
    content = await hass.async_add_executor_job(_CARDS_PATH.read_bytes)
    content_hash = hashlib.sha256(content).hexdigest()[:12]
    add_extra_js_url(hass, f"{_CARDS_URL}?v={content_hash}")


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: OpenEMSConfigEntry,
) -> None:
    """Set up Fenecon FEMS & OpenEMS from a config entry."""
    client = OpenEMSClient(
        map_user_input(dict(config_entry.data)), async_get_clientsession(hass)
    )
    edge_id = config_entry.data[c.CONF_EDGE]
    placeholders = {"host": str(client.host)}

    # the client closes the connection on failure
    try:
        await client.connect()
    except OpenEMSAuthError as ex:
        raise ConfigEntryAuthFailed(
            translation_domain=c.DOMAIN,
            translation_key="invalid_auth",
            translation_placeholders=placeholders,
        ) from ex
    except OpenEMSConnectionError as ex:
        raise ConfigEntryNotReady(
            translation_domain=c.DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders=placeholders,
        ) from ex
    except OpenEMSError as ex:
        raise ConfigEntryNotReady(
            translation_domain=c.DOMAIN,
            translation_key="login_failed",
            translation_placeholders=placeholders,
        ) from ex
    # also called when the setup fails, a no-op once the backend took over the connection
    config_entry.async_on_unload(client.close)

    # the address may lead to another edge now, check it before the cache is used
    try:
        hostname = await client.read_edge_hostname(edge_id)
    except OpenEMSError as ex:
        raise ConfigEntryNotReady(
            translation_domain=c.DOMAIN,
            translation_key="cannot_read_configuration",
            translation_placeholders=placeholders,
        ) from ex
    # devices and entities are identified by the hostname, keep them on a change
    # entries migrated from version 4 without an edge device have no unique ID
    if config_entry.unique_id is not None and hostname != config_entry.unique_id:
        _async_create_hostname_issue(hass, config_entry, hostname)
        raise ConfigEntryError(
            translation_domain=c.DOMAIN,
            translation_key="hostname_changed",
            translation_placeholders={
                "hostname": base_hostname(config_entry.unique_id),
                "new_hostname": base_hostname(hostname),
            },
        )
    ir.async_delete_issue(hass, c.DOMAIN, _hostname_issue_id(config_entry))

    # Read the edge configuration only if there is no cached one yet,
    # a cached one is checked in the background after the setup.
    store = component_store(hass, config_entry.entry_id)
    components = await store.async_load()
    cached = components is not None
    if components is None:
        try:
            components = await client.read_edge_config(edge_id)
        except OpenEMSError as ex:
            raise ConfigEntryNotReady(
                translation_domain=c.DOMAIN,
                translation_key="cannot_read_configuration",
                translation_placeholders=placeholders,
            ) from ex
        await store.async_save(components)

    backend = client.create_backend(edge_id, components)
    # also called when the setup fails, after unloading the platforms otherwise
    config_entry.async_on_unload(backend.stop)

    async def _async_stop_backend(event: Event) -> None:
        await backend.stop()

    # entries are not unloaded when Home Assistant stops
    config_entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop_backend)
    )

    advanced_options = config_entry.options[c.CONF_ADVANCED_OPTIONS]
    backend.the_edge.set_forward_interval(advanced_options[c.CONF_FORWARD_INTERVAL])
    backend.the_edge.set_ignore_counter_drops(
        advanced_options[c.CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING]
    )

    device_registry = dr.async_get(hass)
    edge_device_info = dr.DeviceInfo(
        identifiers={(c.DOMAIN, backend.the_edge.hostname)},
        name=backend.the_edge.hostname,
        manufacturer=backend.the_edge.manufacturer,
    )
    edge_device_entry: dr.DeviceEntry = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        **edge_device_info.as_dict(),
    )

    @callback
    def _update_sw_version() -> None:
        if (version := backend.the_edge.version) is not None:
            device_registry.async_update_device(
                edge_device_entry.id, sw_version=version
            )

    config_entry.async_on_unload(
        backend.the_edge.add_version_listener(_update_sw_version)
    )

    component_device_ids: list[str] = []
    enabled_components: list[OpenEMSComponent] = []
    for component in backend.the_edge.components.values():
        # disabled_by only applies to new devices, existing ones keep their state
        # main devices of former versions are converted to child devices, keeping their ID
        component_device_entry = device_registry.async_get_or_create_child(
            config_entry_id=config_entry.entry_id,
            disabled_by=(
                UNDEFINED
                if component.has_primary_channels
                else dr.DeviceEntryDisabler.INTEGRATION
            ),
            **component_device(edge_device_entry, component).as_dict(),
        )
        # a component may gain primary channels, eg with a newer library version
        if (
            component.has_primary_channels
            and component_device_entry.disabled_by is dr.DeviceEntryDisabler.INTEGRATION
            # child devices of a disabled device cannot be enabled
            and not edge_device_entry.disabled
        ):
            component_device_entry = device_registry.async_update_child_device(
                component_device_entry.id, disabled_by=None
            )
        if not component_device_entry.disabled:
            enabled_components.append(component)
        component_device_ids.append(component_device_entry.id)

    current_device_ids = {edge_device_entry.id, *component_device_ids}
    # child devices first, they are removed together with their parent device
    for device_entry in (
        *dr.async_child_entries_for_config_entry(
            device_registry, config_entry.entry_id
        ),
        *dr.async_entries_for_config_entry(device_registry, config_entry.entry_id),
    ):
        if device_entry.id not in current_device_ids:
            device_registry.async_remove_device(device_entry.id)

    config_entry.runtime_data = RuntimeData(
        backend=backend,
        edge_device=DeviceRuntimeData(info=edge_device_info, entry=edge_device_entry),
        enabled_components=enabled_components,
    )

    await hass.config_entries.async_forward_entry_setups(config_entry, _PLATFORMS)

    entity_registry = er.async_get(hass)

    # Core disables the entities of a disabled device and reloads the entry when it
    # enables them again. Reload when core won't: the device has no entities yet, or
    # only entities which stay disabled, e.g. non-primary channels.
    @callback
    def _handle_component_device_update(
        event: Event[dr.EventDeviceRegistryUpdatedData],
    ) -> None:
        if (
            event.data["action"] == "update"
            and "disabled_by" in event.data["changes"]
            and (device_entry := device_registry.async_get(event.data["device_id"]))
            and not device_entry.disabled
            and not any(
                entity_entry.disabled_by in (None, er.RegistryEntryDisabler.DEVICE)
                for entity_entry in er.async_entries_for_device(
                    entity_registry, device_entry.id, include_disabled_entities=True
                )
            )
        ):
            hass.config_entries.async_schedule_reload(config_entry.entry_id)

    config_entry.async_on_unload(
        async_track_device_registry_updated_event(
            hass, component_device_ids, _handle_component_device_update
        )
    )

    # the library stops reconnecting when the login is rejected, e.g. after a password change
    backend.start(auth_failed_callback=partial(config_entry.async_start_reauth, hass))

    if cached:
        config_entry.async_create_background_task(
            hass,
            _async_check_edge_components(hass, config_entry, client, components),
            "openems check edge configuration",
        )


def _hostname_issue_id(config_entry: OpenEMSConfigEntry) -> str:
    return f"hostname_changed_{config_entry.entry_id}"


@callback
def _async_create_hostname_issue(
    hass: HomeAssistant, config_entry: OpenEMSConfigEntry, new_hostname: str
) -> None:
    """Ask the user to resolve a hostname which differs from the one of the entry."""
    ir.async_create_issue(
        hass,
        c.DOMAIN,
        _hostname_issue_id(config_entry),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="hostname_changed",
        translation_placeholders={
            "title": config_entry.title,
            "hostname": base_hostname(str(config_entry.unique_id)),
            "new_hostname": base_hostname(new_hostname),
        },
    )


async def _async_check_edge_components(
    hass: HomeAssistant,
    config_entry: OpenEMSConfigEntry,
    client: OpenEMSClient,
    cached: dict[str, Any],
) -> None:
    """Read the edge configuration again, save it and reload if it changed."""
    backend: OpenEMSBackend = config_entry.runtime_data.backend
    failed = False
    while True:
        try:
            components, change = await client.check_edge_config(
                config_entry.data[c.CONF_EDGE], cached
            )
        except OpenEMSError as err:
            _LOGGER.log(
                logging.DEBUG if failed else logging.WARNING,
                "Cannot check the configuration of edge %s, retrying: %s",
                backend.the_edge.hostname,
                err,
            )
            failed = True
            await asyncio.sleep(_CHECK_RETRY_INTERVAL)
        else:
            break
    if change.hostname is not None:
        # the setup reads the configuration again and refuses the new hostname
        _LOGGER.warning(
            "Edge %s reports the hostname %s now, not setting it up again",
            backend.the_edge.hostname,
            change.hostname,
        )
        await component_store(hass, config_entry.entry_id).async_remove()
        hass.config_entries.async_schedule_reload(config_entry.entry_id)
        return
    if components == cached:
        return
    await component_store(hass, config_entry.entry_id).async_save(components)
    if change:
        _LOGGER.info(
            "Configuration of edge %s changed (added: %s, removed: %s, changed: %s), "
            "reloading",
            backend.the_edge.hostname,
            sorted(change.added),
            sorted(change.removed),
            sorted(change.changed),
        )
        hass.config_entries.async_schedule_reload(config_entry.entry_id)


async def async_unload_entry(
    hass: HomeAssistant, config_entry: OpenEMSConfigEntry
) -> None:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms_or_raise(config_entry, _PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant, config_entry: OpenEMSConfigEntry
) -> None:
    """Remove the cached edge configuration of a removed config entry."""
    await component_store(hass, config_entry.entry_id).async_remove()
    ir.async_delete_issue(hass, c.DOMAIN, _hostname_issue_id(config_entry))


async def async_migrate_entry(
    hass: HomeAssistant, config_entry: OpenEMSConfigEntry
) -> None:
    """Migrate old entry."""
    if config_entry.version == 1:
        store_conf: Store = Store(hass, 1, "openems_config")
        if not (config_data := await store_conf.async_load()):
            raise ConfigEntryError(
                translation_domain=c.DOMAIN,
                translation_key="migration_data_missing",
            )
        # migrate config into entry
        edge_id = next(iter(config_data))
        components = config_data[edge_id]["components"]
        new_data = {
            "user_input": config_entry.data.copy(),
            "components": components,
        }
        new_data["user_input"][c.CONF_EDGE] = edge_id
        new_data["user_input"][CONF_TYPE] = CONN_TYPE_DIRECT_EDGE
        # delete config store data
        await store_conf.async_remove()

        host = config_entry.data[CONF_HOST]
        options_key = "openems_options_" + host
        store_options: Store = Store[dict[str, bool]](hass, 1, options_key)
        options: dict[str, bool] | None = await store_options.async_load()
        if options:
            # delete options store data
            await store_options.async_remove()
        else:
            # initialize options with default settings
            options = {}
            for component in components:
                options[component] = CONFIG.has_primary_channels(component)

        hass.config_entries.async_update_entry(
            config_entry, data=new_data, options=options, version=2, minor_version=1
        )

        # update entities unique ids
        def update_unique_id(
            entity_entry: er.RegistryEntry,
        ) -> dict[str, Any] | None:
            """Update unique ID of entity entry."""
            unique_id_parts = entity_entry.unique_id.split("/")
            if len(unique_id_parts) != 4:
                return None
            unique_id_parts[1] = unique_id_parts[1].removeprefix("edge")
            return {"new_unique_id": "/".join(unique_id_parts)}

        await async_migrate_entries(hass, config_entry.entry_id, update_unique_id)

        _LOGGER.debug(
            "Migration to configuration version %s.%s successful",
            config_entry.version,
            config_entry.minor_version,
        )

    if config_entry.version == 2:
        # update device identifiers, as they got corrected with v1.1.0.
        device_registry = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(
            device_registry, config_entry.entry_id
        ):
            # 3-tuples (DOMAIN, edge_hostname, component_name) are illegal and become
            # 2-tuples (DOMAIN, edge_hostname + " " + component_name)
            new_identifiers = {
                (domain, " ".join(parts)) for domain, *parts in device.identifiers
            }
            if new_identifiers != device.identifiers:
                device_registry.async_update_device(
                    device.id, new_identifiers=new_identifiers
                )
        hass.config_entries.async_update_entry(config_entry, version=3, minor_version=1)
        _LOGGER.debug(
            "Migration to configuration version %s.%s successful",
            config_entry.version,
            config_entry.minor_version,
        )

    if config_entry.version == 3:
        old_options = dict(config_entry.options)
        new_options = {
            CONF_COMPONENTS: old_options,
            c.CONF_ADVANCED_OPTIONS: {
                c.CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING: False,
                c.CONF_FORWARD_INTERVAL: 0,
            },
        }
        hass.config_entries.async_update_entry(
            config_entry, options=new_options, version=4, minor_version=1
        )
        _LOGGER.debug(
            "Migration to configuration version %s.%s successful",
            config_entry.version,
            config_entry.minor_version,
        )

    if config_entry.version == 4:
        await _async_migrate_v4(hass, config_entry)
        _LOGGER.debug(
            "Migration to configuration version %s.%s successful",
            config_entry.version,
            config_entry.minor_version,
        )
        return

    raise ConfigEntryError(
        translation_domain=c.DOMAIN,
        translation_key="migration_unsupported_version",
        translation_placeholders={
            "version": f"{config_entry.version}.{config_entry.minor_version}"
        },
    )


async def _async_migrate_v4(
    hass: HomeAssistant, config_entry: OpenEMSConfigEntry
) -> None:
    """Migrate a version 4 entry to version 5.

    The component selection moves from the options to the device registry and the
    edge configuration from the entry data to a store. The edge hostname becomes the
    unique ID; a FEMS keeps no edge ID, also on multi edge backends. Entities of the
    removed refresh configuration button and of write-only channels are removed, and
    the devices are no web services anymore.
    """
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)

    options = dict(config_entry.options)
    components_options: dict[str, bool] = options.pop(CONF_COMPONENTS, {})
    components: dict[str, Any] = config_entry.data["components"]
    _remove_devices_without_identifiers(hass, config_entry)
    edge_device, old_identifier = _v4_edge_device(hass, config_entry)
    hostname: str | None
    if edge_device is None:
        hostname = _v4_hostname_without_device(hass, config_entry)
    else:
        # a FEMS keeps no edge ID
        hostname = edge_identifier(
            base_hostname(old_identifier),
            config_entry.data["user_input"][c.CONF_EDGE],
            multi_edge=old_identifier != base_hostname(old_identifier),
        )
        if hostname != old_identifier:
            if (
                other := hass.config_entries.async_entry_for_domain_unique_id(
                    c.DOMAIN, hostname
                )
            ) is not None:
                raise ConfigEntryError(
                    translation_domain=c.DOMAIN,
                    translation_key="migration_duplicate",
                    translation_placeholders={
                        "hostname": hostname,
                        "title": other.title,
                    },
                )
            _rename_identifier(hass, config_entry, old_identifier, hostname)
        for component_name, enabled in components_options.items():
            # the setup cannot convert a device which was registered as main device here
            component_entry = device_registry.async_get_or_create_child(
                config_entry_id=config_entry.entry_id,
                identifiers={(c.DOMAIN, hostname + " " + component_name)},
                parent_device_id=edge_device.id,
            )
            if not enabled and component_entry.disabled_by in (
                None,
                dr.DeviceEntryDisabler.DEVICE,
            ):
                device_registry.async_update_child_device(
                    component_entry.id, disabled_by=dr.DeviceEntryDisabler.USER
                )

    await component_store(hass, config_entry.entry_id).async_save(components)

    write_only_suffixes = tuple(
        f"/{component_name}/{channel['id']}"
        for component_name, component in components.items()
        for channel in component.get("channels", [])
        if channel.get("accessMode") == "WO"
        and not channel["id"].startswith("_Property")
    )
    for entity in er.async_entries_for_config_entry(
        entity_registry, config_entry.entry_id
    ):
        if (
            entity.domain == Platform.BUTTON
            and entity.unique_id.endswith("/refresh_configuration")
        ) or (
            entity.domain in (Platform.SENSOR, Platform.BINARY_SENSOR)
            and entity.unique_id.endswith(write_only_suffixes)
        ):
            entity_registry.async_remove(entity.entity_id)

    for device in dr.async_entries_for_config_entry(
        device_registry, config_entry.entry_id
    ):
        if device.entry_type is not None:
            device_registry.async_update_device(device.id, entry_type=None)

    hass.config_entries.async_update_entry(
        config_entry,
        data=dict(config_entry.data["user_input"]),
        options=options,
        unique_id=hostname,
        version=5,
        minor_version=1,
    )


def _remove_devices_without_identifiers(
    hass: HomeAssistant, config_entry: OpenEMSConfigEntry
) -> None:
    """Remove devices which lost their identifiers.

    The migration from version 2 of releases before 2.0.0 emptied the identifiers of
    some devices. The device registry refuses any update of such devices, also the one
    of the link when their edge device is removed. So remove linked devices first.
    """
    device_registry = dr.async_get(hass)
    for device in sorted(
        dr.async_entries_for_config_entry(device_registry, config_entry.entry_id),
        key=lambda device: device.via_device_id is None,
    ):
        if not device.identifiers:  # pragma: no cover
            device_registry.async_remove_device(device.id)


def _v4_edge_device(
    hass: HomeAssistant, config_entry: OpenEMSConfigEntry
) -> tuple[dr.DeviceEntry | None, str]:
    """Return the edge device of a version 4 entry and its identifier.

    Its identifier contains the edge ID on multi edge backends. Both variants exist if
    the connection type was changed, the one of the current type is preferred then.
    """
    hostname = edge_hostname(config_entry.data["components"])
    if hostname is None:
        return None, ""
    user_input = config_entry.data["user_input"]
    identifiers = [f"{hostname} {user_input[c.CONF_EDGE]}", hostname]
    if user_input[CONF_TYPE] == CONN_TYPE_DIRECT_EDGE:
        identifiers.reverse()
    device_registry = dr.async_get(hass)
    for identifier in identifiers:
        if device := device_registry.async_get_device_by_identifier(
            (c.DOMAIN, identifier), config_entry.entry_id
        ):
            return device, identifier
    return None, ""


def _v4_hostname_without_device(
    hass: HomeAssistant, config_entry: OpenEMSConfigEntry
) -> str | None:
    """Return the unique ID of a version 4 entry without an edge device.

    None if another entry has it already, or if it is unknown whether the edge ID is
    part of it: only for plain OpenEMS edges which may be behind a multi edge backend.
    """
    hostname = edge_hostname(config_entry.data["components"])
    if hostname is None:
        return None
    user_input = config_entry.data["user_input"]
    if (  # pragma: no cover
        user_input[CONF_TYPE] != CONN_TYPE_DIRECT_EDGE
        and edge_identifier(hostname, user_input[c.CONF_EDGE], multi_edge=True)
        != hostname
    ):
        return None
    if hass.config_entries.async_entry_for_domain_unique_id(  # pragma: no cover
        c.DOMAIN, hostname
    ):
        return None
    return hostname


def _rename_identifier(
    hass: HomeAssistant, config_entry: OpenEMSConfigEntry, old: str, new: str
) -> None:
    """Replace the edge identifier in the device identifiers and entity unique IDs."""
    device_registry = dr.async_get(hass)
    # devices of a former connection type already use the new identifier
    for device in dr.async_entries_for_config_entry(
        device_registry, config_entry.entry_id
    ):
        if any(  # pragma: no cover
            (value == new or value.startswith(new + " "))
            and not (value == old or value.startswith(old + " "))
            for _, value in device.identifiers
        ):
            device_registry.async_remove_device(device.id)
    for device in dr.async_entries_for_config_entry(
        device_registry, config_entry.entry_id
    ):
        identifiers = {
            (domain, new + value.removeprefix(old))
            if value == old or value.startswith(old + " ")
            else (domain, value)
            for domain, value in device.identifiers
        }
        if identifiers != device.identifiers:
            device_registry.async_update_device(device.id, new_identifiers=identifiers)
    entity_registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(
        entity_registry, config_entry.entry_id
    ):
        if entity.unique_id.startswith(old + "/"):
            entity_registry.async_update_entity(
                entity.entity_id,
                new_unique_id=new + entity.unique_id.removeprefix(old),
            )


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: OpenEMSConfigEntry, device_entry: dr.AnyDeviceEntry
) -> bool:
    """Handle user request to remove a (stale) device."""
    # without a running setup there is no edge configuration to compare with
    if entry.state is not ConfigEntryState.LOADED:
        return False
    edge = entry.runtime_data.backend.the_edge
    if (c.DOMAIN, edge.hostname) in device_entry.identifiers:
        return False
    return not any(
        component_identifier(component) in device_entry.identifiers
        for component in edge.components.values()
    )
