"""Config flow for the Fenecon FEMS & OpenEMS integration."""

from collections.abc import Mapping
import logging
from typing import Any, override

from openems_client.client import EdgeInfo, OpenEMSClient
from openems_client.const import (
    CONN_TYPE_CUSTOM_URL,
    CONN_TYPE_DIRECT_EDGE,
    CONN_TYPE_LOCAL_FEMS,
    CONN_TYPE_LOCAL_OPENEMS,
    CONN_TYPE_WEB_FENECON,
)
from openems_client.exceptions import OpenEMSAuthError, OpenEMSError
from openems_client.fems import is_fems
from openems_client.helpers import base_hostname
import probatio
from yarl import URL

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import (
    CONF_BASE,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_TYPE,
    CONF_URL,
    CONF_USERNAME,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow, SectionConfig, section
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    BooleanSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from . import const as c
from .helpers import OpenEMSConfigEntry, component_store, map_user_input

_LOGGER = logging.getLogger(__name__)

CONF_EDGES: str = "edges"
CONF_MORE_OPTIONS: str = "more_options"

# user of the local access every FEMS has, its passwords depend on the access rights
FEMS_LOCAL_USERNAME = "x"
PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _address(data: Mapping[str, Any]) -> str | None:
    """Return the address the connection data points to."""
    return data.get(CONF_HOST) or data.get(CONF_URL)


class OpenEMSConfigFlow(ConfigFlow, domain=c.DOMAIN):
    """Handle a config flow for Fenecon FEMS & OpenEMS."""

    VERSION = 5
    MINOR_VERSION = 1

    def __init__(self) -> None:
        """Initialize."""
        self._config_data: dict[str, Any] = {}
        # online edges of a multi edge backend, offered in the edges step
        self._edges: list[EdgeInfo] = []
        # form defaults of a discovered system
        self._discovered: dict[str, str] = {}

    def _step_user_data_schema(
        self, user_input: dict[str, Any] | None = None
    ) -> probatio.Schema:
        """Define the config flow input options."""
        if not user_input:
            user_input = {}
        conn_type = user_input.get(CONF_TYPE, CONN_TYPE_DIRECT_EDGE)
        schema: probatio.Schema = probatio.Schema(
            {
                probatio.Optional(
                    CONF_HOST, default=user_input.get(CONF_HOST, "")
                ): str,
                probatio.Required(
                    CONF_USERNAME, default=user_input.get(CONF_USERNAME, "")
                ): str,
                # never sent back to the frontend, also not the stored one on reconfigure
                probatio.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
                probatio.Required(CONF_MORE_OPTIONS): section(
                    probatio.Schema(
                        {
                            probatio.Required(
                                CONF_TYPE, default=conn_type
                            ): SelectSelector(
                                SelectSelectorConfig(
                                    options=[
                                        CONN_TYPE_DIRECT_EDGE,
                                        CONN_TYPE_LOCAL_FEMS,
                                        CONN_TYPE_LOCAL_OPENEMS,
                                        CONN_TYPE_WEB_FENECON,
                                        CONN_TYPE_CUSTOM_URL,
                                    ],
                                    translation_key="connection_type",
                                    multiple=False,
                                    mode=SelectSelectorMode.LIST,
                                )
                            ),
                            probatio.Optional(
                                CONF_URL, default=user_input.get(CONF_URL, "")
                            ): str,
                        }
                    ),
                    # only the default connection type needs no more options
                    SectionConfig(collapsed=conn_type == CONN_TYPE_DIRECT_EDGE),
                ),
            }
        )
        return schema

    def _step_edges_data_schema(self) -> probatio.Schema:
        """Define the edges step input options."""
        default_edge = (
            self._get_reconfigure_entry().data[c.CONF_EDGE]
            if self.source == SOURCE_RECONFIGURE
            else None
        )
        return probatio.Schema(
            {
                probatio.Required(
                    CONF_EDGES,
                    default=default_edge,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[edge.id for edge in self._edges],
                        multiple=False,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
            }
        )

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        if user_input is None:
            # the frontend runs the step again when it opens a discovered flow
            return self._show_form("user", self._discovered, {})
        return await self._async_validate_connection("user", user_input)

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """Handle a FEMS found by its hostname, its FEMS number."""
        entry = await self.async_set_unique_id(discovery_info.hostname)
        # entries via the FENECON portal or a custom URL have no host to update
        self._abort_if_unique_id_configured(
            updates={CONF_HOST: discovery_info.ip}
            if entry is not None and CONF_HOST in entry.data
            else None
        )
        self.context["title_placeholders"] = {"name": discovery_info.hostname}
        self._discovered = {
            CONF_HOST: discovery_info.ip,
            CONF_USERNAME: FEMS_LOCAL_USERNAME,
        }
        return await self.async_step_user()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the connection of the entry."""
        # the data of an entry whose migration failed still has the old format
        if self._get_reconfigure_entry().version != self.VERSION:
            return self.async_abort(reason="migration_failed")
        if user_input is None:
            return self._show_form(
                "reconfigure",
                user_input=dict(self._get_reconfigure_entry().data),
                errors={},
            )
        return await self._async_validate_connection("reconfigure", user_input)

    async def _async_validate_connection(
        self, step_id: str, user_input: dict[str, Any]
    ) -> ConfigFlowResult:
        """Validate the connection data, create or update the entry."""
        errors: dict[str, str] = {}
        more_options = user_input.pop(CONF_MORE_OPTIONS, {})
        user_input.update(more_options)
        for key in (CONF_HOST, CONF_URL):
            if key in user_input:
                user_input[key] = user_input[key].strip()

        if user_input[CONF_TYPE] in (
            CONN_TYPE_DIRECT_EDGE,
            CONN_TYPE_LOCAL_FEMS,
            CONN_TYPE_LOCAL_OPENEMS,
        ) and not user_input.get(CONF_HOST):
            errors[CONF_HOST] = "host_missing"
            return self._show_form(step_id, user_input, errors)

        if user_input[CONF_TYPE] == CONN_TYPE_CUSTOM_URL:
            if not user_input.get(CONF_URL):
                errors[CONF_MORE_OPTIONS] = "custom_url_missing"
                return self._show_form(step_id, user_input, errors)

            try:
                conn_url = URL(user_input[CONF_URL])
            except ValueError:
                errors[CONF_MORE_OPTIONS] = "invalid_url"
                return self._show_form(step_id, user_input, errors)

            if not conn_url.absolute:
                errors[CONF_MORE_OPTIONS] = "url_not_absolute"
                return self._show_form(step_id, user_input, errors)

        # avoid storing inactive config options in the config entry, also empty ones
        if user_input[CONF_TYPE] != CONN_TYPE_CUSTOM_URL:
            user_input.pop(CONF_URL, None)
        if user_input[CONF_TYPE] in (CONN_TYPE_WEB_FENECON, CONN_TYPE_CUSTOM_URL):
            user_input.pop(CONF_HOST, None)

        try:
            client = OpenEMSClient(
                map_user_input(user_input), async_get_clientsession(self.hass)
            )
        except ValueError:
            if user_input[CONF_TYPE] == CONN_TYPE_CUSTOM_URL:
                errors[CONF_MORE_OPTIONS] = "invalid_url"
            else:
                errors[CONF_HOST] = "invalid_host"
            return self._show_form(step_id, user_input, errors)

        self._config_data = user_input
        async with client:
            try:
                login = await client.connect()
            except OpenEMSAuthError:
                errors[CONF_BASE] = "invalid_auth"
                return self._show_form(step_id, user_input, errors)
            except OpenEMSError:
                errors[CONF_BASE] = "cannot_connect"
                return self._show_form(step_id, user_input, errors)
            except Exception:
                _LOGGER.exception("Unexpected error while connecting")
                errors[CONF_BASE] = "unknown"
                return self._show_form(step_id, user_input, errors)

            try:
                edges = await client.read_edges()
            except OpenEMSError:
                errors[CONF_BASE] = "cannot_read_components"
                return self._show_form(step_id, user_input, errors)
            except Exception:
                _LOGGER.exception("Unexpected error while reading the edges")
                errors[CONF_BASE] = "unknown"
                return self._show_form(step_id, user_input, errors)

            if login.multi_edge:
                self._edges = [edge for edge in edges if edge.online]
                if not self._edges:
                    errors[CONF_BASE] = "no_edges"
                    return self._show_form(step_id, user_input, errors)
                return self.async_show_form(
                    step_id="edges", data_schema=self._step_edges_data_schema()
                )

            if not edges:
                errors[CONF_BASE] = "no_edges"
                return self._show_form(step_id, user_input, errors)
            edge_id = edges[0].id
            self._config_data[c.CONF_EDGE] = edge_id
            try:
                hostname = await client.read_edge_hostname(edge_id)
            except OpenEMSError:
                errors[CONF_BASE] = "cannot_read_components"
                return self._show_form(step_id, user_input, errors)
            except Exception:
                _LOGGER.exception("Unexpected error while reading the edge")
                errors[CONF_BASE] = "unknown"
                return self._show_form(step_id, user_input, errors)
            return await self._create_or_update_entry(hostname)

    def _show_form(
        self, step_id: str, user_input: dict[str, Any] | None, errors: dict[str, str]
    ) -> ConfigFlowResult:
        data_schema = self._step_user_data_schema(user_input)
        return self.async_show_form(
            step_id=step_id, data_schema=data_schema, errors=errors
        )

    def _known_fems_entry(self, hostname: str) -> OpenEMSConfigEntry | None:
        """Return the existing entry of the same FEMS with the same connection type.

        A FEMS keeps its unique FEMS number, so a known FEMS at another address
        takes the new address over, including its edge ID on another backend.
        """
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(
            c.DOMAIN, hostname
        )
        conn_type = self._config_data[CONF_TYPE]
        if (
            entry is None
            or entry.data[CONF_TYPE] != conn_type
            or not is_fems(conn_type, hostname, {})
        ):
            return None
        return entry

    def _abort_if_hostname_in_use(self, hostname: str) -> None:
        """Abort with a hint if an entry with another address has the same hostname.

        Plain OpenEMS edges may keep a default hostname, so the hostname can belong to
        another system. A FEMS is named by its unique FEMS number.
        """
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(
            c.DOMAIN, hostname
        )
        if entry is None or is_fems(self._config_data[CONF_TYPE], hostname, {}):
            return
        if _address(entry.data) != _address(self._config_data):
            raise AbortFlow(
                "hostname_in_use",
                description_placeholders={
                    "hostname": base_hostname(hostname),
                    "title": entry.title,
                },
            )

    async def _create_or_update_entry(self, hostname: str) -> ConfigFlowResult:
        # system hostname of the edge (_host/Hostname), not a network address
        # a user flow wins over a pending discovery of the same system
        await self.async_set_unique_id(hostname, raise_on_progress=False)  # pylint: disable=unknown-option-value,home-assistant-unique-id-ip-based

        if self.source == SOURCE_RECONFIGURE:
            self._abort_if_unique_id_mismatch()
            reconfigure_entry = self._get_reconfigure_entry()
            # plain OpenEMS edges may share a default hostname, so drop the cache
            await component_store(self.hass, reconfigure_entry.entry_id).async_remove()
            return self.async_update_reload_and_abort(
                entry=reconfigure_entry, data=self._config_data
            )

        self._abort_if_hostname_in_use(hostname)
        if (entry := self._known_fems_entry(hostname)) is not None:
            # also reloads an entry which failed to set up, e.g. because its old
            # address leads to another edge now
            return self.async_update_reload_and_abort(
                entry,
                data_updates={
                    key: self._config_data[key]
                    for key in (CONF_HOST, CONF_URL, c.CONF_EDGE)
                    if key in self._config_data
                },
                reason="already_configured",
                reload_even_if_entry_is_unchanged=False,
            )
        self._abort_if_unique_id_configured()
        # initialize options with default settings
        options = {
            c.CONF_ADVANCED_OPTIONS: {
                c.CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING: False,
                c.CONF_FORWARD_INTERVAL: 0,
            },
        }

        return self.async_create_entry(
            title=hostname, data=self._config_data, options=options
        )

    async def async_step_edges(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle edges selection by user."""
        errors: dict[str, str] = {}
        if user_input is not None:
            edge_id = user_input[CONF_EDGES]
            self._config_data[c.CONF_EDGE] = edge_id
            async with OpenEMSClient(
                map_user_input(self._config_data), async_get_clientsession(self.hass)
            ) as client:
                try:
                    await client.connect()
                except OpenEMSAuthError:
                    # the edges form has no credentials, they are entered in the first step
                    return self._show_form(
                        "reconfigure" if self.source == SOURCE_RECONFIGURE else "user",
                        self._config_data,
                        {CONF_BASE: "invalid_auth"},
                    )
                except OpenEMSError:
                    errors[CONF_BASE] = "cannot_connect"
                except Exception:
                    _LOGGER.exception("Unexpected error while connecting")
                    errors[CONF_BASE] = "unknown"
                else:
                    try:
                        hostname = await client.read_edge_hostname(edge_id)
                    except OpenEMSError:
                        errors[CONF_EDGES] = "error_processing_edge"
                    except Exception:
                        _LOGGER.exception("Unexpected error while reading the edge")
                        errors[CONF_BASE] = "unknown"
                    else:
                        return await self._create_or_update_entry(hostname)

        return self.async_show_form(
            step_id="edges", data_schema=self._step_edges_data_schema(), errors=errors
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle a login rejected during setup."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for new credentials and validate them with a login."""
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()
        if user_input is not None:
            async with OpenEMSClient(
                map_user_input({**reauth_entry.data, **user_input}),
                async_get_clientsession(self.hass),
            ) as client:
                try:
                    await client.connect()
                    hostname = await client.read_edge_hostname(
                        reauth_entry.data[c.CONF_EDGE]
                    )
                except OpenEMSAuthError:
                    errors[CONF_BASE] = "invalid_auth"
                except OpenEMSError:
                    errors[CONF_BASE] = "cannot_connect"
                except Exception:
                    _LOGGER.exception("Unexpected error during reauthentication")
                    errors[CONF_BASE] = "unknown"
                else:
                    await self.async_set_unique_id(hostname)  # pylint: disable=unknown-option-value,home-assistant-unique-id-ip-based
                    self._abort_if_unique_id_mismatch()
                    return self.async_update_reload_and_abort(
                        reauth_entry, data_updates=user_input
                    )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_USERNAME, default=reauth_entry.data[CONF_USERNAME]
                    ): str,
                    probatio.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
                }
            ),
            description_placeholders={"name": reauth_entry.title},
            errors=errors,
        )

    @staticmethod
    @callback
    @override
    def async_get_options_flow(
        config_entry: OpenEMSConfigEntry,
    ) -> OpenEMSOptionsFlow:
        """Options callback for OpenEMS."""
        return OpenEMSOptionsFlow()


class OpenEMSOptionsFlow(OptionsFlowWithReload):
    """Handle OpenEMS options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the OpenEMS options."""
        return await self.async_step_advanced_options(user_input)

    async def async_step_advanced_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage advanced options."""
        if user_input is not None:
            options = {**self.config_entry.options, c.CONF_ADVANCED_OPTIONS: user_input}
            return self.async_create_entry(data=options)

        advanced = self.config_entry.options[c.CONF_ADVANCED_OPTIONS]
        schema = probatio.Schema(
            {
                probatio.Required(
                    c.CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING,
                    default=advanced[c.CONF_IGNORE_DECREASING_IF_TOTAL_INCREASING],
                ): BooleanSelector(BooleanSelectorConfig()),
                probatio.Required(
                    c.CONF_FORWARD_INTERVAL,
                    default=advanced[c.CONF_FORWARD_INTERVAL],
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=3600, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="advanced_options",
            data_schema=schema,
        )
