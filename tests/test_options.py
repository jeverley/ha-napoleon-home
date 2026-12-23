"""Tests for adding and removing grills from the options menu."""

from __future__ import annotations

from bleak.exc import BleakError
import pytest

from custom_components.napoleon_home.const import CONF_DEVICES
from homeassistant.config_entries import SOURCE_BLUETOOTH
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er

DOMAIN = "napoleon_home"
DSN = "AC000W000000001"
CONFIGURED = "AC000W000000009"
CONFIGURED_MAC = "11:22:33:44:55:66"
MODEL = "thermometer-mqtt-eu"


async def settle(hass) -> None:
    """Wait for connecting, logging in and polling, which run in the background."""
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.fixture
async def entry(hass, radio, account, add_entry):
    """Return a loaded setup with one grill, with another in the account that is switched on."""
    entry = add_entry()
    device = entry.data[CONF_DEVICES][DSN]
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_DEVICES: {CONFIGURED: {**device, "bt_mac_address": CONFIGURED_MAC, "name": "First"}}},
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    radio.advertise()
    await settle(hass)
    return entry


async def open_menu(hass, entry, step):
    """Open the options menu and choose a step."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})


async def submit(hass, result, data):
    """Submit a form."""
    result = await hass.config_entries.options.async_configure(result["flow_id"], data)
    await settle(hass)
    return result


@pytest.mark.parametrize("reported", ["AA:BB:CC:DD:EE:FF", "AA:BB:CC:DD:EE:FD", "00:00:00:00:00:77"])
async def test_add_a_grill(hass, radio, account, entry, reported) -> None:
    """The address that is saved is the one that answered, whatever the account says."""
    account.address = reported
    account.refresh()
    result = await submit(hass, await open_menu(hass, entry, "add_grill"), {"password": "secret"})
    assert result["reason"] == "grill_added"
    assert entry.data[CONF_DEVICES][DSN]["bt_mac_address"] == radio.address
    assert entry.runtime_data[DSN].authenticated
    assert set(entry.data[CONF_DEVICES]) == {CONFIGURED, DSN}


async def test_choose_which_grill_to_add(hass, radio, account, entry) -> None:
    """Every grill that is not set up yet is offered."""
    account.grills["AC000W000000003"] = ("Third", MODEL, "third-key", 2)
    account.refresh()
    result = await submit(hass, await open_menu(hass, entry, "add_grill"), {"password": "secret"})
    assert result["step_id"] == "pick_grill"
    result = await submit(hass, result, {"dsn": DSN})
    assert result["reason"] == "grill_added"
    assert set(entry.data[CONF_DEVICES]) == {CONFIGURED, DSN}


@pytest.mark.parametrize("several", [False, True])
@pytest.mark.parametrize(
    ("grill", "key_error", "error"),
    [
        ({}, 500, "cannot_connect"),
        ({}, 401, "invalid_auth"),
        ({"connect_error": BleakError("off")}, 200, "ble_auth_failed"),
        ({"key": "changed"}, 200, "ble_key_rejected"),
        ({"bonded_elsewhere": True}, 200, "already_bonded"),
        ({"registered": False}, 200, "ble_not_provisioned"),
    ],
)
async def test_problem_is_explained(hass, radio, account, entry, several, grill, key_error, error) -> None:
    """Nothing is saved for a grill that can't be used."""
    if several:
        account.grills["AC000W000000003"] = ("Third", MODEL, "third-key", 2)
    account.key_errors = {DSN: key_error}
    account.refresh()
    for name, value in grill.items():
        setattr(radio, name, value)
    result = await submit(hass, await open_menu(hass, entry, "add_grill"), {"password": "secret"})
    if several:
        result = await submit(hass, result, {"dsn": DSN})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert set(entry.data[CONF_DEVICES]) == {CONFIGURED}


async def test_configured_grills_are_left_alone(hass, radio, account, entry) -> None:
    """Trying a key on a grill that is in use would interrupt its connection."""
    first = type(radio)()
    first.address = CONFIGURED_MAC
    radio.neighbours.append(first)
    first.advertise(name="Prestige-111")
    await settle(hass)
    assert first.connections == 1
    radio.key = "changed"
    await submit(hass, await open_menu(hass, entry, "add_grill"), {"password": "secret"})
    assert first.connections == 1


async def test_remove_a_grill(hass, radio, account, entry) -> None:
    """Nothing is left behind, and the grill can be found again."""
    await submit(hass, await open_menu(hass, entry, "add_grill"), {"password": "secret"})
    for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN):
        hass.config_entries.flow.async_abort(flow["flow_id"])
    result = await submit(hass, await open_menu(hass, entry, "remove_grill"), {"mac": DSN})
    assert result["reason"] == "grill_removed"
    assert set(entry.data[CONF_DEVICES]) == {CONFIGURED}
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert [device.identifiers for device in devices] == [{(DOMAIN, CONFIGURED)}]
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert all(entity.unique_id.startswith(CONFIGURED) for entity in entities)

    radio.advertise()
    await settle(hass)
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == SOURCE_BLUETOOTH
