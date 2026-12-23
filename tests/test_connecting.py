"""Tests for finding, logging in to and reconnecting to a grill over Bluetooth."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from bleak.exc import BleakError
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.napoleon_home.repairs import async_create_fix_flow
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

DOMAIN = "napoleon_home"
DSN = "AC000W000000001"
PROBE = "sensor.grill_probe_1"


async def start(hass, entry) -> None:
    """Load the integration."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)


async def settle(hass) -> None:
    """Wait for connecting, logging in and polling, which run in the background."""
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_connects_when_the_grill_switches_on(hass, radio, add_entry) -> None:
    """The first advertisement leads to a login, a poll and working controls."""
    entry = add_entry()
    await start(hass, entry)
    assert radio.connections == 0
    assert hass.states.get(PROBE).state == "unavailable"

    radio.advertise()
    await settle(hass)
    assert radio.accepted == [True]
    assert float(hass.states.get(PROBE).state) == 71
    assert radio.properties["BSMODE"] == 1

    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.grill_probe_1_target", "value": 63}, blocking=True
    )
    assert radio.properties["TRGT_TMP_ONE"] == '{"ptr":[63.0]}'
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not radio.link.is_connected


async def test_connects_to_a_grill_that_is_already_on(hass, radio, add_entry) -> None:
    """Loading the integration does not have to wait for another advertisement."""
    radio.advertise()
    await start(hass, add_entry())
    assert radio.accepted == [True]


async def test_reconnects_after_losing_the_connection(hass, radio, add_entry) -> None:
    """The grill recovers without a reload."""
    await start(hass, add_entry())
    radio.advertise()
    await settle(hass)
    radio.properties["PRB_TMP_ONE"] = 74.0
    radio.link.drop()
    await settle(hass)
    assert radio.accepted == [True, True]
    assert float(hass.states.get(PROBE).state) == 74


@pytest.mark.xfail(strict=True, reason="Home Assistant drops repeated advertisements, and nothing else tries again")
async def test_failed_connection_is_tried_again(hass, radio, add_entry) -> None:
    """One failed attempt does not leave a grill that is still switched on disconnected."""
    await start(hass, add_entry())
    radio.connect_error = BleakError("failed")
    radio.advertise()
    await settle(hass)
    radio.connect_error = None
    radio.advertise()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
    await settle(hass)
    assert radio.accepted == [True]


@pytest.mark.xfail(strict=True, reason="Entities are not told about a disconnect, so they keep their last values")
async def test_entities_are_unavailable_after_a_disconnect(hass, radio, add_entry) -> None:
    """A grill that is switched off does not keep showing its last temperature."""
    await start(hass, add_entry())
    radio.advertise()
    await settle(hass)
    assert hass.states.get("binary_sensor.grill_status").state == "on"
    radio.connect_error = BleakError("switched off")
    radio.link.drop()
    await settle(hass)
    assert hass.states.get("binary_sensor.grill_status").state == "off"
    assert hass.states.get(PROBE).state == "unavailable"


async def test_long_messages_from_the_grill_are_joined(hass, radio, add_entry) -> None:
    """The grill splits messages that are too long for one packet."""
    radio.properties["GS_TNK_NAME"] = "A tank name that does not fit in a single Bluetooth packet"
    entry = add_entry()
    await start(hass, entry)
    radio.advertise()
    await settle(hass)
    assert entry.runtime_data[DSN].data.gas_tank_name == radio.properties["GS_TNK_NAME"]


async def test_grill_that_does_not_answer_is_tried_again(hass, radio, add_entry) -> None:
    """A login that times out is retried when the advertisement changes."""
    await start(hass, add_entry())
    radio.silent = True
    with patch("custom_components.napoleon_home.bluetooth.session.AUTH_TIMEOUT", 0.01):
        radio.advertise()
        await settle(hass)
    assert radio.accepted == []
    assert not radio.link.is_connected

    radio.silent = False
    radio.advertise(rssi=-70, name="Prestige-changed")
    await settle(hass)
    assert radio.accepted == [True]


async def test_stops_after_repeated_failures(hass, radio, add_entry) -> None:
    """A grill that keeps failing is left alone until the integration is reloaded."""
    entry = add_entry()
    await start(hass, entry)
    radio.connect_error = BleakError("failed")
    for attempt in range(8):
        radio.advertise(name=f"Prestige-{attempt}")
        await settle(hass)
    assert radio.connections == 5

    radio.connect_error = None
    assert await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    assert radio.accepted == [True]


async def raise_repair(hass, radio, entry, **problem) -> ir.IssueEntry:
    """Connect to a grill with a problem and return the repair it leads to."""
    for name, value in problem.items():
        setattr(radio, name, value)
    await start(hass, entry)
    radio.advertise()
    await settle(hass)
    [issue] = [i for i in ir.async_get(hass).issues.values() if i.domain == DOMAIN]
    return issue


async def test_unregistered_grill_raises_a_repair(hass, radio, add_entry) -> None:
    """The user is told to register the grill, and it is not tried again until then."""
    issue = await raise_repair(hass, radio, add_entry(), registered=False)
    assert issue.translation_key == "not_provisioned"
    radio.advertise(name="Prestige-changed")
    await settle(hass)
    assert radio.connections == 1


async def test_grill_paired_elsewhere_raises_a_repair(hass, radio, add_entry) -> None:
    """The user is told to reset the grill."""
    issue = await raise_repair(hass, radio, add_entry(), bonded_elsewhere=True)
    assert issue.translation_key == "already_bonded"


@pytest.mark.xfail(strict=True, reason="The advertisement callback is registered before retries are stopped")
async def test_grill_paired_elsewhere_is_not_tried_again(hass, radio, add_entry) -> None:
    """Trying again cannot work until the user has reset the grill."""
    await raise_repair(hass, radio, add_entry(), bonded_elsewhere=True)
    radio.advertise(name="Prestige-changed")
    await settle(hass)
    assert radio.connections == 1


@pytest.mark.xfail(strict=True, reason="The repair looks the grill up by address instead of serial number")
async def test_confirming_a_repair_connects_again(hass, radio, add_entry) -> None:
    """Confirming the repair is enough, without reloading the integration."""
    issue = await raise_repair(hass, radio, add_entry(), registered=False)
    radio.registered = True
    flow = await async_create_fix_flow(hass, issue.issue_id, issue.data)
    flow.hass = hass
    await flow.async_step_confirm({})
    await settle(hass)
    assert radio.accepted == [True]


async def test_polls_regularly_while_connected(hass, radio, add_entry) -> None:
    """Values the grill does not push still update."""
    await start(hass, add_entry())
    radio.advertise()
    await settle(hass)
    radio.properties["PRB_TMP_ONE"] = 80.0
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await settle(hass)
    assert float(hass.states.get(PROBE).state) == 80
