"""Tests for adding a grill and signing in again, from discovery to a working connection."""

from __future__ import annotations

from datetime import timedelta

import aiohttp
from bleak.exc import BleakError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.napoleon_home.const import CONF_DEVICES
from homeassistant.config_entries import SOURCE_BLUETOOTH, SOURCE_IGNORE, SOURCE_REAUTH
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

DOMAIN = "napoleon_home"
DSN = "AC000W000000001"
SIGN_IN = {"username": "user@example.com", "password": "secret", "region": "eu"}


async def settle(hass) -> None:
    """Wait for connecting, logging in and polling, which run in the background."""
    await hass.async_block_till_done(wait_background_tasks=True)


async def discover(hass, radio, **advertisement) -> list[dict]:
    """Switch the grill on and return the setup flows Home Assistant offers."""
    radio.advertise(**advertisement)
    await settle(hass)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert all(flow["context"]["source"] == SOURCE_BLUETOOTH for flow in flows)
    return flows


async def submit(hass, flow_id, data=None):
    """Submit a form."""
    result = await hass.config_entries.flow.async_configure(flow_id, data or {})
    await settle(hass)
    return result


async def confirm(hass, radio):
    """Discover the grill and confirm it."""
    [flow] = await discover(hass, radio)
    assert flow["step_id"] == "bluetooth_confirm"
    return await submit(hass, flow["flow_id"])


async def test_add_a_grill(hass, radio, account) -> None:
    """A discovered grill can be added, and works straight away."""
    result = await confirm(hass, radio)
    assert result["step_id"] == "key_retrieval"
    result = await submit(hass, result["flow_id"], SIGN_IN)
    assert result["type"] is FlowResultType.CREATE_ENTRY

    entry = result["result"]
    assert entry.unique_id == "user@example.com_eu"
    assert "password" not in entry.data
    device = entry.data[CONF_DEVICES][DSN]
    assert device["bt_mac_address"] == radio.address
    assert device["local_key"] == radio.key
    assert device["model"] == "prestige"
    assert entry.runtime_data[DSN].authenticated
    assert hass.states.get("sensor.grill_probe_1").state == "71.0"
    assert hass.states.get("sensor.grill_fuel_type").state == "propane"
    assert await hass.config_entries.async_unload(entry.entry_id)


def wrong_password(_radio, account) -> None:
    """Refuse the sign in."""
    account.password_status = 401


def no_internet(_radio, account) -> None:
    """Fail to reach the account."""
    account.error = aiohttp.ClientError()


def empty_account(_radio, account) -> None:
    """Have no grills in the account."""
    account.grills = {}


def unsupported_grill(_radio, account) -> None:
    """Have only a grill that is not supported."""
    account.grills = {DSN: ("Pro", "prestige-pro", "local-key", 1)}


def out_of_range(radio, _account) -> None:
    """Lose sight of the grill after it was found."""
    radio.connect_error = BleakError("out of range")


def other_key(_radio, account) -> None:
    """Have a key the grill does not accept."""
    account.grills = {DSN: ("Grill", "thermometer-mqtt-eu", "another-key", 2)}


@pytest.mark.parametrize(
    ("problem", "error"),
    [
        (wrong_password, "invalid_auth"),
        (no_internet, "cannot_connect"),
        (empty_account, "no_devices_found"),
        (unsupported_grill, "no_devices_found"),
        (out_of_range, "ble_auth_failed"),
        (other_key, "ble_key_rejected"),
    ],
)
async def test_problem_is_explained_and_can_be_retried(hass, radio, account, problem, error) -> None:
    """The form says what went wrong, and works once that is put right."""
    grills = account.grills
    result = await confirm(hass, radio)
    problem(radio, account)
    account.refresh()
    result = await submit(hass, result["flow_id"], SIGN_IN)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    account.password_status, account.error, account.grills, radio.connect_error = 200, None, grills, None
    account.refresh()
    result = await submit(hass, result["flow_id"], SIGN_IN)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert await hass.config_entries.async_unload(result["result"].entry_id)


async def test_grill_that_is_not_in_the_app_yet(hass, radio, account) -> None:
    """The user is asked to register the grill first, and can then carry on."""
    radio.registered = False
    result = await confirm(hass, radio)
    assert result["step_id"] == "provision_guide"
    result = await submit(hass, result["flow_id"])
    assert result["errors"] == {"base": "ble_not_provisioned"}
    radio.registered = True
    result = await submit(hass, result["flow_id"])
    assert result["step_id"] == "key_retrieval"


async def test_grill_paired_with_another_device(hass, radio, account) -> None:
    """The user is asked to reset the grill first, and can then carry on."""
    radio.bonded_elsewhere = True
    result = await confirm(hass, radio)
    assert result["step_id"] == "factory_reset_guide"
    result = await submit(hass, result["flow_id"])
    assert result["errors"] == {"base": "reset_not_detected"}
    radio.bonded_elsewhere = False
    result = await submit(hass, result["flow_id"])
    assert result["step_id"] == "key_retrieval"


async def test_configured_grill_is_not_discovered_again(hass, radio, add_entry) -> None:
    """A grill that is already set up is not offered."""
    add_entry()
    assert await discover(hass, radio) == []


async def test_unsupported_grill_is_not_discovered(hass, radio) -> None:
    """Other Napoleon products use the same Bluetooth service."""
    assert await discover(hass, radio, name="ProVX-123") == []


async def test_unnamed_grill_is_identified_by_connecting(hass, radio) -> None:
    """An advertisement does not always include a name."""
    [flow] = await discover(hass, radio, name=None)
    assert flow["context"]["title_placeholders"] == {"name": "Prestige-1F2"}


async def test_unnamed_unsupported_grill_is_not_offered(hass, radio) -> None:
    """The model read from the grill decides."""
    radio.characteristics["00000003"] = "another-model"
    assert await discover(hass, radio, name=None) == []


async def test_sign_in_again_after_the_key_changes(hass, radio, account, add_entry) -> None:
    """A rejected key asks for a sign in, which fetches the new key and reconnects."""
    entry = add_entry(local_key="old-key", dtype=1)
    assert await hass.config_entries.async_setup(entry.entry_id)
    radio.advertise()
    await settle(hass)
    assert radio.accepted == [False]
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await settle(hass)
    assert radio.accepted == [False], "the same key is not worth trying again"
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == SOURCE_REAUTH

    account.password_status = 401
    account.refresh()
    result = await submit(hass, flow["flow_id"], SIGN_IN)
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_DEVICES][DSN]["local_key"] == "old-key"

    account.password_status = 200
    account.refresh()
    result = await submit(hass, flow["flow_id"], SIGN_IN)
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_DEVICES][DSN]["local_key"] == radio.key
    assert entry.data[CONF_DEVICES][DSN]["dtype"] == 2
    assert radio.accepted[-1] is True
    assert entry.runtime_data[DSN].authenticated
    assert await hass.config_entries.async_unload(entry.entry_id)


SECOND = "AC000W000000002"
OTHER_MAC = "11:22:33:44:55:66"


def add_neighbour(radio, **state) -> None:
    """Put another grill in range."""
    neighbour = type(radio)()
    neighbour.address = OTHER_MAC
    neighbour.key = "neighbours-key"
    for name, value in state.items():
        setattr(neighbour, name, value)
    radio.neighbours.append(neighbour)
    neighbour.advertise(name="Prestige-999")


@pytest.mark.parametrize("state", [{"bonded_elsewhere": True}, {"registered": False}])
async def test_a_neighbours_grill_does_not_affect_setup(hass, radio, account, state) -> None:
    """The user must not be told to reset or register their own grill because of another one."""
    result = await confirm(hass, radio)
    add_neighbour(radio, **state)
    account.grills = {DSN: ("Grill", "thermometer-mqtt-eu", "another-key", 2)}
    account.refresh()
    result = await submit(hass, result["flow_id"], SIGN_IN)
    assert radio.neighbours[0].connections == 1
    assert radio.neighbours[0].forgotten == 0
    assert result["step_id"] == "key_retrieval"
    assert result["errors"] == {"base": "ble_key_rejected"}


async def test_second_grill_whose_serial_number_cannot_be_read(hass, radio, account, add_entry) -> None:
    """The grill that is already set up is passed over instead of ending setup."""
    hass.config_entries.async_update_entry(add_entry(bt_mac_address=OTHER_MAC), unique_id="someone@example.com_eu")
    account.grills[SECOND] = ("Second", "thermometer-mqtt-eu", radio.key, 2)
    account.refresh()
    del radio.characteristics["00000001"]
    result = await confirm(hass, radio)
    result = await submit(hass, result["flow_id"], SIGN_IN)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert list(result["result"].data[CONF_DEVICES]) == [SECOND]
    assert await hass.config_entries.async_unload(result["result"].entry_id)


async def test_ignored_grill_is_not_offered_again(hass, radio) -> None:
    """Ignoring a neighbour's grill lasts."""
    MockConfigEntry(domain=DOMAIN, source=SOURCE_IGNORE, unique_id=radio.address).add_to_hass(hass)
    assert await discover(hass, radio) == []
    assert radio.connections == 0


async def sign_in_again(hass, entry):
    """Submit the sign in form for an existing setup."""
    result = await entry.start_reauth_flow(hass)
    return await submit(hass, result["flow_id"], SIGN_IN)


async def test_sold_grill_does_not_block_signing_in(hass, radio, account, add_entry) -> None:
    """A grill that has left the account keeps its key while the others are updated."""
    entry = add_entry(local_key="old-key")
    device = entry.data[CONF_DEVICES][DSN]
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_DEVICES: {SECOND: {**device, "bt_mac_address": OTHER_MAC}, DSN: device}}
    )
    account.grills[SECOND] = ("Sold", "thermometer-mqtt-eu", "unused", 2)
    account.key_errors = {SECOND: 404}
    account.refresh()
    result = await sign_in_again(hass, entry)
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_DEVICES][DSN]["local_key"] == radio.key
    assert entry.data[CONF_DEVICES][SECOND]["local_key"] == "old-key"


@pytest.mark.parametrize(("status", "error"), [(404, "no_devices_found"), (500, "cannot_connect")])
async def test_sign_in_that_updates_nothing_is_not_reported_as_working(
    hass, radio, account, add_entry, status, error
) -> None:
    """The user is told when no key could be fetched."""
    entry = add_entry(local_key="old-key")
    account.key_errors = {DSN: status}
    account.refresh()
    result = await sign_in_again(hass, entry)
    assert result["errors"] == {"base": error}
    assert entry.data[CONF_DEVICES][DSN]["local_key"] == "old-key"


async def test_add_a_grill_that_was_reset(hass, radio, account) -> None:
    """A pairing left from an earlier setup does not get in the way."""
    radio.old_pairing = True
    result = await confirm(hass, radio)
    assert result["step_id"] == "key_retrieval"
    radio.old_pairing = True
    result = await submit(hass, result["flow_id"], SIGN_IN)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert radio.forgotten == 2
    assert await hass.config_entries.async_unload(result["result"].entry_id)


async def test_add_a_reset_grill_that_has_to_be_found_again(hass, radio, account) -> None:
    """The reset step is still shown until the adapter has found the grill again."""
    radio.old_pairing = True
    radio.must_be_found_again = True
    result = await confirm(hass, radio)
    assert result["step_id"] == "factory_reset_guide"
    radio.advertise()
    result = await submit(hass, result["flow_id"])
    assert result["step_id"] == "key_retrieval"
