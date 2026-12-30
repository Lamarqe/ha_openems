"""Tests for the dashboard cards served by the OpenEMS integration."""

import hashlib
from http import HTTPStatus
import json
from pathlib import Path
import re

import openems_client
import pytest

from custom_components.openems import _CARDS_PATH
from custom_components.openems.const import DOMAIN
from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.typing import ClientSessionGenerator


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_cards_are_served(
    hass: HomeAssistant, hass_client_no_auth: ClientSessionGenerator
) -> None:
    """Test the cards are loaded by the frontend with a hash of their content."""
    assert await async_setup_component(hass, DOMAIN, {})
    content_hash = hashlib.sha256(_CARDS_PATH.read_bytes()).hexdigest()[:12]
    url = f"/openems/openems-cards.js?v={content_hash}"
    assert url in hass.data[DATA_EXTRA_MODULE_URL].urls

    client = await hass_client_no_auth()
    response = await client.get(url)
    assert response.status == HTTPStatus.OK
    assert "openems-evcs-card" in await response.text()


def test_card_entities_are_known_channels() -> None:
    """Test the cards only use keys of channels known to the library."""
    config_path = Path(openems_client.__file__).parent / "config"
    names = {
        channel if isinstance(channel, str) else channel["id"]
        for file in (
            "primary_channels",
            "enum_options",
            "number_properties",
            "time_options",
        )
        for group in json.loads((config_path / f"{file}.json").read_text("utf-8"))
        for channel in group["channels"]
    }
    known = {
        re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name.removeprefix("_Property")).lower()
        for name in names
    }
    used = set(
        re.findall(
            r'"(?:number|select|sensor|switch|time)\.([a-z_]+)"',
            _CARDS_PATH.read_text("utf-8"),
        )
    )
    assert used
    assert used - known == set()
