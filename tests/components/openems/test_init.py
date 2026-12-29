"""Tests for the setup, unload, migration and devices of the OpenEMS integration."""

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from openems_client.edge_config import EdgeConfigChange
from openems_client.exceptions import (
    OpenEMSAuthError,
    OpenEMSConnectionError,
    OpenEMSError,
)
from freezegun.api import FrozenDateTimeFactory
import pytest
from syrupy.assertion import SnapshotAssertion

from custom_components.openems.const import (
    CONF_ADVANCED_OPTIONS,
    CONF_EDGE,
    CONF_FORWARD_INTERVAL,
    CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING,
    DOMAIN,
)
from homeassistant.config_entries import (
    RELOAD_AFTER_UPDATE_DELAY,
    SOURCE_REAUTH,
    ConfigEntryState,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_TYPE,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.typing import WebSocketGenerator

from .conftest import (
    ENTRY_DATA,
    ENTRY_OPTIONS,
    HOST,
    HOSTNAME,
    fake_connection,
    setup_integration,
    store_edge_config,
)

ESS_SOC = "sensor.fems12345_ess0_speichersystem_soc"


def _hostname_changed_reason(hostname: str, new_hostname: str) -> str:
    return (
        f"The edge reports the hostname {new_hostname} instead of {hostname}. "
        "Devices and entities are identified by the hostname: change it back and "
        "reload the integration, or remove the integration entry and add the system "
        "again, which creates new devices and entities"
    )


def _cached(hass_storage: dict[str, Any], entry: MockConfigEntry) -> Any:
    return hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]


async def test_setup_reads_and_caches_configuration(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
    edge_config: dict[str, Any],
) -> None:
    """Without a cached configuration, setup reads it from the edge and caches it."""
    await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert _cached(hass_storage, mock_config_entry) == edge_config
    mock_openems_client.check_edge_config.assert_not_awaited()


@pytest.mark.parametrize(
    ("change", "backends"),
    [
        pytest.param(EdgeConfigChange(), 1, id="unchanged"),
        pytest.param(EdgeConfigChange(added=frozenset({"meter1"})), 2, id="changed"),
    ],
)
async def test_setup_checks_cached_configuration(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
    edge_config: dict[str, Any],
    change: EdgeConfigChange,
    backends: int,
) -> None:
    """A cached configuration is checked after the setup, changes reload the entry."""
    store_edge_config(hass_storage, mock_config_entry, edge_config)
    current = {**edge_config, "meter1": edge_config["meter0"]}
    mock_openems_client.check_edge_config.side_effect = None
    mock_openems_client.check_edge_config.return_value = (current, change)

    await setup_integration(hass, mock_config_entry)

    mock_openems_client.read_edge_config.assert_not_awaited()
    assert _cached(hass_storage, mock_config_entry) == current
    assert mock_openems_client.create_backend.call_count == backends
    assert mock_config_entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("multi_edge", "new_hostname"),
    [
        pytest.param(False, "openems2", id="single_edge"),
        pytest.param(True, "openems2 0", id="multi_edge"),
    ],
)
async def test_setup_check_refuses_changed_hostname(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    device_registry: dr.DeviceRegistry,
    issue_registry: ir.IssueRegistry,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
    edge_config: dict[str, Any],
    new_hostname: str,
) -> None:
    """A changed hostname drops the cache, the reload refuses to set it up."""
    store_edge_config(hass_storage, mock_config_entry, edge_config)
    current = {**edge_config, "_host": {**edge_config["_host"], "Hostname": "openems2"}}
    mock_openems_client.check_edge_config.side_effect = None
    mock_openems_client.check_edge_config.return_value = (
        current,
        EdgeConfigChange(hostname="openems2"),
    )
    mock_openems_client.read_edge_config.side_effect = None
    mock_openems_client.read_edge_config.return_value = current
    # the edge reports the new hostname only after the first setup
    mock_openems_client.read_edge_hostname.side_effect = [
        mock_config_entry.unique_id,
        new_hostname,
    ]

    await setup_integration(hass, mock_config_entry)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    # the messages show the hostname, without the edge ID of multi edge backends
    assert mock_config_entry.reason == _hostname_changed_reason(HOSTNAME, "openems2")
    assert f"{DOMAIN}.{mock_config_entry.entry_id}" not in hass_storage
    # the devices of the previous setup are kept
    assert device_registry.async_get_child_device_by_identifier(
        (DOMAIN, f"{mock_config_entry.unique_id} ess0"), mock_config_entry.entry_id
    )
    issue = issue_registry.async_get_issue(
        DOMAIN, f"hostname_changed_{mock_config_entry.entry_id}"
    )
    assert issue.translation_placeholders == {
        "title": mock_config_entry.unique_id,
        "hostname": HOSTNAME,
        "new_hostname": "openems2",
    }


async def test_setup_refuses_other_edge_despite_cache(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    issue_registry: ir.IssueRegistry,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
    edge_config: dict[str, Any],
) -> None:
    """The live hostname is checked before the cached configuration is used."""
    store_edge_config(hass_storage, mock_config_entry, edge_config)
    mock_openems_client.read_edge_hostname.return_value = "openems2"

    await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    mock_openems_client.create_backend.assert_not_called()
    assert _cached(hass_storage, mock_config_entry) == edge_config
    assert issue_registry.async_get_issue(
        DOMAIN, f"hostname_changed_{mock_config_entry.entry_id}"
    )


async def test_setup_retries_when_hostname_cannot_be_read(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
) -> None:
    """Without the identity of the edge, the setup is retried."""
    mock_openems_client.read_edge_hostname.side_effect = OpenEMSError("no answer")

    await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY
    assert mock_config_entry.error_reason_translation_key == "cannot_read_configuration"
    mock_openems_client.create_backend.assert_not_called()


async def test_setup_fails_on_changed_hostname(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    device_registry: dr.DeviceRegistry,
    issue_registry: ir.IssueRegistry,
    mock_openems_client: MagicMock,
) -> None:
    """Without a cache, a changed hostname stops the setup until it matches again."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="openems1",
        version=5,
        minor_version=1,
        unique_id="openems1",
        data=ENTRY_DATA,
        options=ENTRY_OPTIONS,
    )
    await setup_integration(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.reason == _hostname_changed_reason("openems1", HOSTNAME)
    assert not dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert f"{DOMAIN}.{entry.entry_id}" not in hass_storage
    issue_id = f"hostname_changed_{entry.entry_id}"
    assert issue_registry.async_get_issue(DOMAIN, issue_id)

    hass.config_entries.async_update_entry(entry, unique_id=HOSTNAME)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert not issue_registry.async_get_issue(DOMAIN, issue_id)


async def test_setup_check_error_retries(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
    edge_config: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed check keeps the cached configuration and is retried."""
    store_edge_config(hass_storage, mock_config_entry, edge_config)
    current = {**edge_config, "meter1": edge_config["meter0"]}
    mock_openems_client.check_edge_config.side_effect = [
        OpenEMSError("no answer"),
        OpenEMSError("no answer"),
        (current, EdgeConfigChange(added=frozenset({"meter1"}))),
        # the check after the reload
        (current, EdgeConfigChange()),
    ]

    await setup_integration(hass, mock_config_entry)

    assert _cached(hass_storage, mock_config_entry) == edge_config
    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert f"Cannot check the configuration of edge {HOSTNAME}" in caplog.text

    for _ in range(2):
        freezer.tick(timedelta(seconds=60))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    assert mock_openems_client.check_edge_config.await_count == 4
    assert _cached(hass_storage, mock_config_entry) == current
    # the changed configuration reloads the entry
    assert mock_openems_client.create_backend.call_count == 2
    assert mock_config_entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("error", "state", "translation_key"),
    [
        pytest.param(
            OpenEMSAuthError("rejected"),
            ConfigEntryState.SETUP_ERROR,
            "invalid_auth",
            id="login_rejected",
        ),
        pytest.param(
            OpenEMSConnectionError("unreachable"),
            ConfigEntryState.SETUP_RETRY,
            "cannot_connect",
            id="unreachable",
        ),
        pytest.param(
            OpenEMSError("internal error"),
            ConfigEntryState.SETUP_RETRY,
            "login_failed",
            id="login_error",
        ),
    ],
)
async def test_setup_login_errors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
    error: OpenEMSError,
    state: ConfigEntryState,
    translation_key: str,
) -> None:
    """Login errors fail the setup with a translated reason."""
    mock_openems_client.connect.side_effect = error

    await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is state
    assert mock_config_entry.error_reason_translation_key == translation_key


async def test_setup_rejected_login_starts_reauth(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
) -> None:
    """A rejected login starts the reauthentication."""
    mock_openems_client.connect.side_effect = OpenEMSAuthError("rejected")

    await setup_integration(hass, mock_config_entry)

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_setup_configuration_error_closes_connection(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
) -> None:
    """A configuration which cannot be read closes the connection, setup is retried."""
    mock_openems_client.read_edge_config.side_effect = OpenEMSError("no answer")

    await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY
    assert mock_config_entry.error_reason_translation_key == "cannot_read_configuration"
    mock_openems_client.close.assert_awaited_once()


async def test_setup_failure_stops_backend(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
) -> None:
    """A setup failing after the backend took over the connection stops the backend."""
    with patch.object(
        hass.config_entries,
        "async_forward_entry_setups",
        side_effect=HomeAssistantError("platform setup failed"),
    ):
        await setup_integration(hass, mock_config_entry)

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    assert fake_connection(mock_openems_client).stopped


async def test_unload_stops_backend(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_openems_client: MagicMock,
) -> None:
    """Unloading the entry stops the backend."""
    assert await hass.config_entries.async_unload(init_integration.entry_id)

    assert init_integration.state is ConfigEntryState.NOT_LOADED
    assert fake_connection(mock_openems_client).stopped


@pytest.mark.usefixtures("init_integration")
async def test_homeassistant_stop_stops_backend(
    hass: HomeAssistant, mock_openems_client: MagicMock
) -> None:
    """Stopping Home Assistant stops the backend, the entry is not unloaded then."""
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    assert fake_connection(mock_openems_client).stopped


async def test_remove_entry_removes_cached_configuration(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    issue_registry: ir.IssueRegistry,
    init_integration: MockConfigEntry,
) -> None:
    """Removing the entry removes the cached edge configuration and its issue."""
    issue_id = f"hostname_changed_{init_integration.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="hostname_changed",
        translation_placeholders={
            "title": HOSTNAME,
            "hostname": HOSTNAME,
            "new_hostname": "openems2",
        },
    )

    assert await hass.config_entries.async_remove(init_integration.entry_id)
    await hass.async_block_till_done()

    assert f"{DOMAIN}.{init_integration.entry_id}" not in hass_storage
    assert not issue_registry.async_get_issue(DOMAIN, issue_id)


@pytest.mark.usefixtures("init_integration")
async def test_devices(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    snapshot: SnapshotAssertion,
) -> None:
    """The edge and its components are devices, components without primary channels start disabled."""
    for device in (
        *dr.async_entries_for_config_entry(device_registry, mock_config_entry.entry_id),
        *dr.async_child_entries_for_config_entry(
            device_registry, mock_config_entry.entry_id
        ),
    ):
        assert device == snapshot(name=device.name)


async def test_component_devices_keep_the_choice_of_the_user(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
) -> None:
    """Disabled component devices have no entities, enabling them reloads the entry."""
    mock_config_entry.add_to_hass(hass)
    for name, disabled_by in (
        ("ess0", dr.DeviceEntryDisabler.USER),
        ("_host", None),
    ):
        device_registry.async_get_or_create(
            config_entry_id=mock_config_entry.entry_id,
            identifiers={(DOMAIN, f"{HOSTNAME} {name}")},
            disabled_by=disabled_by,
        )
    # registered before the last restart
    device_registry.async_config_entry_unloaded(mock_config_entry.entry_id)

    await setup_integration(hass, mock_config_entry)

    host = device_registry.async_get_child_device_by_identifier(
        (DOMAIN, f"{HOSTNAME} _host"), mock_config_entry.entry_id
    )
    assert not host.disabled
    ess = device_registry.async_get_child_device_by_identifier(
        (DOMAIN, f"{HOSTNAME} ess0"), mock_config_entry.entry_id
    )
    assert ess.disabled_by is dr.DeviceEntryDisabler.USER
    assert not entity_registry.async_get(ESS_SOC)

    device_registry.async_update_child_device(ess.id, disabled_by=None)
    await hass.async_block_till_done()

    assert mock_openems_client.create_backend.call_count == 2
    assert entity_registry.async_get(ESS_SOC)


async def test_component_device_enabled_with_primary_channels(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
) -> None:
    """A device the integration disabled is enabled once its component has primary channels."""
    mock_config_entry.add_to_hass(hass)
    device_registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, f"{HOSTNAME} ess0")},
        disabled_by=dr.DeviceEntryDisabler.INTEGRATION,
    )
    # registered before the last restart
    device_registry.async_config_entry_unloaded(mock_config_entry.entry_id)

    await setup_integration(hass, mock_config_entry)

    ess = device_registry.async_get_child_device_by_identifier(
        (DOMAIN, f"{HOSTNAME} ess0"), mock_config_entry.entry_id
    )
    assert ess.disabled_by is None
    assert entity_registry.async_get(ESS_SOC)
    assert mock_openems_client.create_backend.call_count == 1


async def test_enabling_device_with_disabled_entities_reloads(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
) -> None:
    """Core enables no entity disabled by the integration, so the entry reloads."""
    mock_config_entry.add_to_hass(hass)
    ess = device_registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, f"{HOSTNAME} ess0")},
        disabled_by=dr.DeviceEntryDisabler.USER,
    )
    entity_registry.async_get_or_create(
        Platform.SENSOR,
        DOMAIN,
        f"{HOSTNAME}/0/ess0/Soc",
        config_entry=mock_config_entry,
        device_id=ess.id,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )
    # registered before the last restart
    device_registry.async_config_entry_unloaded(mock_config_entry.entry_id)
    await setup_integration(hass, mock_config_entry)

    device_registry.async_update_child_device(ess.id, disabled_by=None)
    await hass.async_block_till_done()

    assert mock_openems_client.create_backend.call_count == 2


async def test_disabling_component_device_with_entities(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    init_integration: MockConfigEntry,
    mock_openems_client: MagicMock,
) -> None:
    """Core handles devices with entities, the entry is reloaded only once by core."""
    ess = device_registry.async_get_child_device_by_identifier(
        (DOMAIN, f"{HOSTNAME} ess0"), init_integration.entry_id
    )

    device_registry.async_update_child_device(
        ess.id, disabled_by=dr.DeviceEntryDisabler.USER
    )
    await hass.async_block_till_done()

    assert entity_registry.async_get(ESS_SOC).disabled
    assert hass.states.get(ESS_SOC) is None
    assert mock_openems_client.create_backend.call_count == 1

    device_registry.async_update_child_device(ess.id, disabled_by=None)
    await hass.async_block_till_done()

    assert mock_openems_client.create_backend.call_count == 1
    # core reloads the entry after re-enabling the entities of the device
    freezer.tick(timedelta(seconds=RELOAD_AFTER_UPDATE_DELAY + 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert mock_openems_client.create_backend.call_count == 2
    assert hass.states.get(ESS_SOC)


@pytest.mark.usefixtures("mock_openems_client")
async def test_stale_component_devices_are_removed(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Devices of components which are not part of the edge anymore are removed."""
    mock_config_entry.add_to_hass(hass)
    for name in ("ess0", "meter1"):
        device_registry.async_get_or_create(
            config_entry_id=mock_config_entry.entry_id,
            identifiers={(DOMAIN, f"{HOSTNAME} {name}")},
        )
    # registered before the last restart
    device_registry.async_config_entry_unloaded(mock_config_entry.entry_id)

    await setup_integration(hass, mock_config_entry)

    assert device_registry.async_get_child_device_by_identifier(
        (DOMAIN, f"{HOSTNAME} ess0"), mock_config_entry.entry_id
    )
    assert not device_registry.async_get_child_device_by_identifier(
        (DOMAIN, f"{HOSTNAME} meter1"), mock_config_entry.entry_id
    )


@pytest.mark.usefixtures("mock_openems_client")
async def test_component_devices_become_child_devices(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Main devices of former versions are converted, IDs and user settings are kept."""
    mock_config_entry.add_to_hass(hass)
    edge_device = device_registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id, identifiers={(DOMAIN, HOSTNAME)}
    )
    ess = device_registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, f"{HOSTNAME} ess0")},
        name=f"{HOSTNAME} ess0",
        model="Speichersystem",
        via_device_id=edge_device.id,
    )
    device_registry.async_update_device(ess.id, name_by_user="Battery")
    soc = entity_registry.async_get_or_create(
        Platform.SENSOR,
        DOMAIN,
        f"{HOSTNAME}/0/ess0/Soc",
        config_entry=mock_config_entry,
        device_id=ess.id,
        suggested_object_id="fems12345_ess0_soc",
    )
    # registered before the last restart
    device_registry.async_config_entry_unloaded(mock_config_entry.entry_id)

    await setup_integration(hass, mock_config_entry)

    child = device_registry.async_get_child_device_by_identifier(
        (DOMAIN, f"{HOSTNAME} ess0"), mock_config_entry.entry_id
    )
    assert child.id == ess.id
    assert child.parent_device_id == edge_device.id
    assert child.name == "ess0 (Speichersystem)"
    assert child.name_by_user == "Battery"
    assert entity_registry.async_get(soc.entity_id).device_id == ess.id
    assert hass.states.get("sensor.fems12345_ess0_soc")
    # only the edge is a main device
    assert dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    ) == [device_registry.async_get(edge_device.id)]


@pytest.mark.usefixtures("mock_openems_client")
async def test_component_devices_of_disabled_edge_device(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Component devices are disabled with the edge device and enabled again with it."""
    mock_config_entry.add_to_hass(hass)
    edge_device = device_registry.async_get_or_create(
        config_entry_id=mock_config_entry.entry_id,
        identifiers={(DOMAIN, HOSTNAME)},
        disabled_by=dr.DeviceEntryDisabler.USER,
    )

    await setup_integration(hass, mock_config_entry)

    identifier = (DOMAIN, f"{HOSTNAME} ess0")
    ess = device_registry.async_get_child_device_by_identifier(
        identifier, mock_config_entry.entry_id
    )
    assert ess.disabled_by is dr.DeviceEntryDisabler.DEVICE
    assert not entity_registry.async_get(ESS_SOC)
    assert "sets disabled_by" not in caplog.text

    device_registry.async_update_device(edge_device.id, disabled_by=None)
    await hass.async_block_till_done()

    ess = device_registry.async_get_child_device_by_identifier(
        identifier, mock_config_entry.entry_id
    )
    assert ess.disabled_by is None
    assert entity_registry.async_get(ESS_SOC)


@pytest.mark.parametrize(
    ("alias", "name"),
    [
        pytest.param("Speicher", "ess0 (Speicher)", id="alias"),
        pytest.param(" Speicher ", "ess0 (Speicher)", id="whitespace"),
        pytest.param("ess0", "ess0", id="same_as_name"),
        pytest.param("", "ess0", id="empty"),
        pytest.param(None, "ess0", id="none"),
    ],
)
@pytest.mark.usefixtures("mock_openems_client")
async def test_component_device_name(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    edge_config: dict[str, Any],
    alias: str | None,
    name: str,
) -> None:
    """The name of a component device contains the alias of the component."""
    edge_config["ess0"]["_PropertyAlias"] = alias

    await setup_integration(hass, mock_config_entry)

    device = device_registry.async_get_child_device_by_identifier(
        (DOMAIN, f"{HOSTNAME} ess0"), mock_config_entry.entry_id
    )
    assert device.name == name


@pytest.mark.usefixtures("init_integration")
async def test_rejected_reconnect_login_starts_reauth(
    hass: HomeAssistant, mock_openems_client: MagicMock
) -> None:
    """A login rejected during a reconnect starts the reauthentication."""
    fake_connection(mock_openems_client).reject_login()
    await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def _remove_device(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    entry: MockConfigEntry,
    identifier: str,
) -> dict[str, Any]:
    device: dr.AnyDeviceEntry
    if identifier.startswith(f"{HOSTNAME} "):
        edge_device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, HOSTNAME)}
        )
        device = device_registry.async_get_or_create_child(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, identifier)},
            parent_device_id=edge_device.id,
        )
    else:
        device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, identifier)}
        )
    assert await async_setup_component(hass, "config", {})
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {
            "type": "config/device_registry/remove_config_entry",
            "config_entry_id": entry.entry_id,
            "device_id": device.id,
        }
    )
    response: dict[str, Any] = await client.receive_json()
    return response


@pytest.mark.parametrize(
    ("identifier", "removable"),
    [
        pytest.param(HOSTNAME, False, id="edge"),
        pytest.param(f"{HOSTNAME} ess0", False, id="component"),
        pytest.param(f"{HOSTNAME} meter1", True, id="removed_component"),
        pytest.param("fems54321", True, id="other_edge"),
    ],
)
async def test_remove_device(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    init_integration: MockConfigEntry,
    identifier: str,
    removable: bool,
) -> None:
    """Only devices of components which are not part of the edge anymore are removable."""
    response = await _remove_device(
        hass, hass_ws_client, device_registry, init_integration, identifier
    )
    assert response["success"] is removable


@pytest.mark.parametrize("multi_edge", [True])
@pytest.mark.parametrize(
    ("identifier", "removable"),
    [
        pytest.param(HOSTNAME, False, id="edge"),
        pytest.param(f"{HOSTNAME} ess0", False, id="component"),
        pytest.param(f"{HOSTNAME} meter1", True, id="removed_component"),
        pytest.param(f"{HOSTNAME} 0 ess0", True, id="identifier_with_edge_id"),
        pytest.param("fems54321", True, id="other_edge"),
    ],
)
async def test_remove_device_multi_edge(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    init_integration: MockConfigEntry,
    identifier: str,
    removable: bool,
) -> None:
    """A FEMS keeps its identifier without edge ID on multi edge backends."""
    response = await _remove_device(
        hass, hass_ws_client, device_registry, init_integration, identifier
    )
    assert response["success"] is removable


async def test_remove_device_while_not_loaded(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_openems_client: MagicMock,
) -> None:
    """Without a loaded entry there is nothing to compare with, devices are kept."""
    mock_openems_client.connect.side_effect = OpenEMSConnectionError("unreachable")
    await setup_integration(hass, mock_config_entry)

    response = await _remove_device(
        hass, hass_ws_client, device_registry, mock_config_entry, f"{HOSTNAME} meter1"
    )

    assert response["error"]["message"] == (
        "Failed to remove device entry, rejected by integration"
    )


V4_COMPONENTS = {
    "_host": {"channels": [], "Hostname": HOSTNAME},
    "ess0": {"channels": []},
}
V4_DATA = {"user_input": ENTRY_DATA, "components": V4_COMPONENTS}
V1_OPTIONS_KEY = f"openems_options_{HOST}"


async def _migrate(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "options_storage",
    [
        pytest.param({}, id="default_options"),
        pytest.param(
            {
                V1_OPTIONS_KEY: {
                    "version": 1,
                    "minor_version": 1,
                    "key": V1_OPTIONS_KEY,
                    "data": {"ess0": True},
                }
            },
            id="stored_options",
        ),
    ],
)
@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_v1(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    entity_registry: er.EntityRegistry,
    options_storage: dict[str, Any],
) -> None:
    """Version 1 entries are migrated through all versions."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        data={key: ENTRY_DATA[key] for key in ("host", "username", "password")},
    )
    hass_storage["openems_config"] = {
        "version": 1,
        "minor_version": 1,
        "key": "openems_config",
        "data": {"0": {"components": {"ess0": {"channels": []}}}},
    }
    hass_storage.update(options_storage)
    entry.add_to_hass(hass)
    entity_registry.async_get_or_create(
        Platform.SENSOR, DOMAIN, f"{HOSTNAME}/edge0/ess0/Soc", config_entry=entry
    )
    # only channel entities have 4-part unique IDs with an edge ID to migrate
    other_unique_id = f"{HOSTNAME}/edge0/update"
    entity_registry.async_get_or_create(
        Platform.UPDATE, DOMAIN, other_unique_id, config_entry=entry
    )

    await _migrate(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert (entry.version, entry.minor_version) == (5, 1)
    assert entry.data == {**ENTRY_DATA, CONF_EDGE: "0", CONF_TYPE: "direct_edge"}
    assert entry.options == ENTRY_OPTIONS
    assert _cached(hass_storage, entry) == {"ess0": {"channels": []}}
    assert "openems_config" not in hass_storage
    assert V1_OPTIONS_KEY not in hass_storage
    assert entity_registry.async_get_entity_id(
        Platform.SENSOR, DOMAIN, f"{HOSTNAME}/0/ess0/Soc"
    )
    assert entity_registry.async_get_entity_id(Platform.UPDATE, DOMAIN, other_unique_id)


@pytest.mark.parametrize(
    ("version", "translation_key"),
    [
        pytest.param(1, "migration_data_missing", id="without_v1_configuration"),
        pytest.param(0, "migration_unsupported_version", id="unsupported_version"),
    ],
)
@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_error(
    hass: HomeAssistant, version: int, translation_key: str
) -> None:
    """Entries which cannot be migrated are not set up."""
    entry = MockConfigEntry(domain=DOMAIN, version=version, data=ENTRY_DATA)

    await _migrate(hass, entry)

    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    assert entry.error_reason_translation_key == translation_key
    assert entry.version == version


@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_v2_joins_component_device_identifiers(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """3-part device identifiers are joined, valid identifiers stay unchanged."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data=V4_DATA, options={"ess0": True}
    )
    entry.add_to_hass(hass)
    edge_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, HOSTNAME)}
    )
    component_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, HOSTNAME, "ess0")},
        via_device_id=edge_device.id,
    )
    # registered before the last restart
    device_registry.async_config_entry_unloaded(entry.entry_id)

    await _migrate(hass, entry)

    assert entry.version == 5
    assert device_registry.async_get(edge_device.id).identifiers == {(DOMAIN, HOSTNAME)}
    assert device_registry.async_get(component_device.id).identifiers == {
        (DOMAIN, f"{HOSTNAME} ess0")
    }


@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_v3(hass: HomeAssistant) -> None:
    """The component selection of version 3 becomes part of the options."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=V4_DATA, options={"ctrlDebugLog0": False}
    )

    await _migrate(hass, entry)

    assert entry.version == 5
    assert entry.options == ENTRY_OPTIONS


@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_v4_moves_component_selection_to_devices(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Deselected components get devices disabled by the user, options are cleaned."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        data=V4_DATA,
        options={
            "components": {"ess0": True, "meter0": False, "ctrlDebugLog0": False},
            **ENTRY_OPTIONS,
        },
    )
    entry.add_to_hass(hass)
    edge_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, HOSTNAME)}
    )
    for name in ("ess0", "meter0"):
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{HOSTNAME} {name}")},
            via_device_id=edge_device.id,
        )
    # registered before the last restart
    device_registry.async_config_entry_unloaded(entry.entry_id)

    await _migrate(hass, entry)

    assert entry.unique_id == HOSTNAME
    assert entry.options == ENTRY_OPTIONS
    assert {
        name: device_registry.async_get_child_device_by_identifier(
            (DOMAIN, f"{HOSTNAME} {name}"), entry.entry_id
        ).disabled_by
        for name in ("ess0", "meter0", "ctrlDebugLog0")
    } == {
        "ess0": None,
        "meter0": dr.DeviceEntryDisabler.USER,
        "ctrlDebugLog0": dr.DeviceEntryDisabler.USER,
    }


@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_v4_without_edge_device(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Without an edge device no component devices are created."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        data=V4_DATA,
        options={"components": {"ctrlDebugLog0": False}, **ENTRY_OPTIONS},
    )

    await _migrate(hass, entry)

    assert entry.version == 5
    assert entry.options == ENTRY_OPTIONS
    assert not dr.async_entries_for_config_entry(device_registry, entry.entry_id)


@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_v4_moves_configuration_to_store(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The edge configuration moves to the store, the connection data is flattened."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        data=V4_DATA,
        options={"components": {}, **ENTRY_OPTIONS},
    )

    await _migrate(hass, entry)

    assert (entry.version, entry.minor_version) == (5, 1)
    assert entry.data == ENTRY_DATA
    assert _cached(hass_storage, entry) == V4_COMPONENTS


@pytest.mark.parametrize(
    ("old_identifier", "identifier"),
    [
        pytest.param(HOSTNAME, HOSTNAME, id="single_edge"),
        pytest.param(f"{HOSTNAME} 0", HOSTNAME, id="multi_edge_fems"),
        pytest.param("openems 0", "openems 0", id="multi_edge_openems"),
    ],
)
@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_v4_sets_unique_id_from_edge_device(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    old_identifier: str,
    identifier: str,
) -> None:
    """The unique ID comes from the edge device, a FEMS keeps no edge ID."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        data={
            "user_input": ENTRY_DATA,
            "components": {
                **V4_COMPONENTS,
                "_host": {"channels": [], "Hostname": old_identifier.split(" ")[0]},
            },
        },
        options={"components": {}, **ENTRY_OPTIONS},
    )
    entry.add_to_hass(hass)
    edge_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, old_identifier)}
    )
    ess = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{old_identifier} ess0")},
        via_device_id=edge_device.id,
    )
    soc = entity_registry.async_get_or_create(
        Platform.SENSOR,
        DOMAIN,
        f"{old_identifier}/0/ess0/Soc",
        config_entry=entry,
        device_id=ess.id,
    )

    await _migrate(hass, entry)

    assert (entry.version, entry.minor_version) == (5, 1)
    assert entry.unique_id == identifier
    assert device_registry.async_get(edge_device.id).identifiers == {
        (DOMAIN, identifier)
    }
    assert device_registry.async_get(ess.id).identifiers == {
        (DOMAIN, f"{identifier} ess0")
    }
    assert (
        entity_registry.async_get(soc.entity_id).unique_id == f"{identifier}/0/ess0/Soc"
    )


@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_v4_refuses_duplicate_fems(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """A FEMS which is already set up in another entry is not migrated."""
    MockConfigEntry(domain=DOMAIN, title="local", unique_id=HOSTNAME).add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        data=V4_DATA,
        options={"components": {}, **ENTRY_OPTIONS},
    )
    entry.add_to_hass(hass)
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{HOSTNAME} 0")}
    )

    await _migrate(hass, entry)

    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    assert entry.version == 4


@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_v4_removes_refresh_configuration_button(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """The entity of the removed refresh configuration button is removed."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        data=V4_DATA,
        options={"components": {}, **ENTRY_OPTIONS},
    )
    entry.add_to_hass(hass)
    for key in ("refresh_configuration", "restart"):
        entity_registry.async_get_or_create(
            Platform.BUTTON, DOMAIN, f"{HOSTNAME}/0/{key}", config_entry=entry
        )

    await _migrate(hass, entry)

    assert not entity_registry.async_get_entity_id(
        Platform.BUTTON, DOMAIN, f"{HOSTNAME}/0/refresh_configuration"
    )
    assert entity_registry.async_get_entity_id(
        Platform.BUTTON, DOMAIN, f"{HOSTNAME}/0/restart"
    )


@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_v4_removes_write_only_sensors(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    edge_config: dict[str, Any],
) -> None:
    """The sensor entities of write-only channels are removed."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        data={"user_input": ENTRY_DATA, "components": edge_config},
        options={"components": {}, **ENTRY_OPTIONS},
    )
    entry.add_to_hass(hass)
    for channel in ("SetActivePowerEquals", "Soc"):
        entity_registry.async_get_or_create(
            Platform.SENSOR, DOMAIN, f"{HOSTNAME}/0/ess0/{channel}", config_entry=entry
        )

    await _migrate(hass, entry)

    assert not entity_registry.async_get_entity_id(
        Platform.SENSOR, DOMAIN, f"{HOSTNAME}/0/ess0/SetActivePowerEquals"
    )
    assert entity_registry.async_get_entity_id(
        Platform.SENSOR, DOMAIN, f"{HOSTNAME}/0/ess0/Soc"
    )


@pytest.mark.usefixtures("mock_setup_entry")
async def test_migrate_v4_resets_device_entry_type(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """The edge and its components are no web services."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        data=V4_DATA,
        options={"components": {}, **ENTRY_OPTIONS},
    )
    entry.add_to_hass(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, HOSTNAME)},
        entry_type=dr.DeviceEntryType.SERVICE,
    )

    await _migrate(hass, entry)

    assert (entry.version, entry.minor_version) == (5, 1)
    assert device_registry.async_get(device.id).entry_type is None
