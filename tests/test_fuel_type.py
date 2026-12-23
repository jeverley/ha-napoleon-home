"""Tests for finding out and choosing a grill's fuel type."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from custom_components.napoleon_home.api import NapoleonHomeApiClient, NapoleonHomeApiClientError
from custom_components.napoleon_home.const import AYLA_REGIONS, CONF_DEVICES, DOMAIN
from homeassistant.helpers.aiohttp_client import async_get_clientsession

DSN = "AC000W000000001"

CLIENT = "custom_components.napoleon_home.config_flow_handler.config_flow.NapoleonHomeApiClient"


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ([{"property": {"name": "TUNIT", "value": 0}}, {"property": {"name": "DTYPE", "value": 2}}], 2),
        ([{"property": {"name": "DTYPE", "value": None}}], None),
        ([], None),
        ({"error": "unexpected"}, None),
        (NapoleonHomeApiClientError("offline"), None),
    ],
)
async def test_fetch_dtype(hass, response, expected) -> None:
    """Setup carries on without a fuel type if the cloud can't provide it."""
    client = NapoleonHomeApiClient(AYLA_REGIONS["eu"], async_get_clientsession(hass))
    with patch.object(client, "_api_wrapper", side_effect=[response]):
        assert await client.async_fetch_dtype("token", DSN) == expected


def added_tank_weights(entry) -> set[str]:
    """Return the grills that currently have tank entities."""
    return {dsn for dsn, coordinator in entry.runtime_data.items() if coordinator.has_gas_tank}


async def test_choose_fuel_type_in_options(hass, setup_grill) -> None:
    """Choosing natural gas leaves out the tank entities, and automatic brings them back."""
    setup = await setup_grill()
    label = f"Grill ({DSN})"
    for choice, stored in (("natural_gas", "natural_gas"), ("automatic", None)):
        result = await hass.config_entries.options.async_init(setup.entry.entry_id)
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "fuel_type"})
        result = await hass.config_entries.options.async_configure(result["flow_id"], {label: choice})
        assert result["reason"] == "fuel_type_saved"
        await hass.async_block_till_done()
        assert setup.entry.data[CONF_DEVICES][DSN].get("fuel_type") == stored
        assert (DSN in added_tank_weights(setup.entry)) is (stored is None)


@pytest.mark.parametrize(("fetched", "stored"), [(1, 1), (None, 3)])
async def test_reauth_refreshes_fuel_type(hass, setup_grill, fetched, stored) -> None:
    """Signing in again reads the fuel type, and keeps the old one if that fails."""
    setup = await setup_grill(dtype=3)
    result = await setup.entry.start_reauth_flow(hass)
    with patch(CLIENT) as client:

        async def _keys(*_args):
            return {DSN: ("new", 2)}, "access", "refresh", 0.0

        async def _dtype(*_args):
            return fetched

        client.return_value.async_refresh_local_keys = _keys
        client.return_value.async_fetch_dtype = _dtype
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"username": "user@example.com", "password": "x", "region": "eu"}
        )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert hass.config_entries.async_entries(DOMAIN)[0].data[CONF_DEVICES][DSN]["dtype"] == stored
