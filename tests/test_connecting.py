"""Tests for finding, logging in to and reconnecting to a grill over Bluetooth."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

from bleak.exc import BleakError
from bleak_retry_connector import BleakConnectionError, BleakNotFoundError
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed, mock_restore_cache_with_extra_data

from custom_components.napoleon_home.const import CONF_DEVICES
from custom_components.napoleon_home.repairs import async_create_fix_flow
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM

DOMAIN = "napoleon_home"
DSN = "AC000W000000001"
PROBE = "sensor.grill_probe_1"
TANK_KEYS = (
    "tank_weight",
    "tank_unit",
    "gas_tank_name",
    "empty_tank_weight",
    "full_tank_weight",
    "tank_calibrated",
)


async def start(hass, entry) -> None:
    """Load the integration."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)


async def settle(hass) -> None:
    """Wait for connecting, logging in and polling, which run in the background."""
    await hass.async_block_till_done(wait_background_tasks=True)


async def wait_for_retry(hass) -> None:
    """Move on to the next connection attempt."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await settle(hass)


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


async def test_failed_connection_is_tried_again(hass, radio, add_entry) -> None:
    """One failed attempt does not leave a grill that is still switched on disconnected."""
    await start(hass, add_entry())
    radio.connect_error = BleakError("failed")
    radio.advertise()
    await settle(hass)
    assert radio.connections == 1
    radio.connect_error = None
    radio.advertise()
    await wait_for_retry(hass)
    assert radio.accepted == [True]


@pytest.mark.parametrize("error", [BleakNotFoundError("off"), BleakConnectionError("off"), TimeoutError()])
async def test_grill_that_is_off_never_counts_as_faulty(hass, radio, add_entry, error) -> None:
    """A grill can be switched off for as long as the user likes."""
    await start(hass, add_entry())
    radio.advertise()
    await settle(hass)
    radio.connect_error = error
    radio.link.drop()
    await settle(hass)
    assert radio.connections == 2
    for _ in range(10):
        await wait_for_retry(hass)
    assert radio.connections == 12
    radio.connect_error = None
    await wait_for_retry(hass)
    assert radio.accepted == [True, True]


async def test_unloading_stops_retries(hass, radio, add_entry) -> None:
    """Nothing connects to the grill once the integration is unloaded."""
    entry = add_entry()
    await start(hass, entry)
    radio.connect_error = BleakConnectionError("failed")
    radio.advertise()
    await settle(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await wait_for_retry(hass)
    assert radio.connections == 1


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
    """A login that times out is retried."""
    await start(hass, add_entry())
    radio.silent = True
    with patch("custom_components.napoleon_home.bluetooth.session.AUTH_TIMEOUT", 0.01):
        radio.advertise()
        await settle(hass)
    assert radio.accepted == []
    assert not radio.link.is_connected

    radio.silent = False
    await wait_for_retry(hass)
    assert radio.accepted == [True]


async def test_stops_after_repeated_failures(hass, radio, add_entry) -> None:
    """A grill that keeps failing is left alone until the integration is reloaded."""
    entry = add_entry()
    await start(hass, entry)
    radio.connect_error = BleakError("failed")
    radio.advertise()
    await settle(hass)
    for _ in range(8):
        await wait_for_retry(hass)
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
    await wait_for_retry(hass)
    assert radio.connections == 1


async def test_grill_paired_elsewhere_raises_a_repair(hass, radio, add_entry) -> None:
    """The user is told to reset the grill."""
    issue = await raise_repair(hass, radio, add_entry(), bonded_elsewhere=True)
    assert issue.translation_key == "already_bonded"


async def test_grill_paired_elsewhere_is_not_tried_again(hass, radio, add_entry) -> None:
    """Trying again cannot work until the user has reset the grill."""
    await raise_repair(hass, radio, add_entry(), bonded_elsewhere=True)
    radio.advertise(name="Prestige-changed")
    await wait_for_retry(hass)
    assert radio.connections == 2
    assert radio.forgotten == 1


@pytest.mark.parametrize(
    ("name", "problem", "solved"), [("registered", False, True), ("bonded_elsewhere", True, False)]
)
async def test_confirming_a_repair_connects_again(hass, radio, add_entry, name, problem, solved) -> None:
    """Confirming the repair is enough, without reloading the integration."""
    issue = await raise_repair(hass, radio, add_entry(), **{name: problem})
    assert issue.translation_placeholders == {"name": "Grill"}
    setattr(radio, name, solved)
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


async def test_unloading_while_pairing_lets_go_of_the_grill(hass, radio, add_entry) -> None:
    """A grill that is left connected stops advertising, so it could not be found again."""
    entry = add_entry()
    await start(hass, entry)
    radio.pairing = asyncio.Event()
    radio.advertise()
    await hass.async_block_till_done()
    assert radio.link.is_connected
    assert await hass.config_entries.async_unload(entry.entry_id)
    await settle(hass)
    assert not radio.link.is_connected


async def test_timeout_after_connecting_lets_go_of_the_grill(hass, radio, add_entry) -> None:
    """A step that fails after connecting does not leave the connection open."""
    await start(hass, add_entry())
    radio.notify_error = TimeoutError()
    radio.advertise()
    await settle(hass)
    assert not radio.link.is_connected
    radio.notify_error = None
    await wait_for_retry(hass)
    assert radio.accepted == [True]


async def test_old_connection_closing_late_is_ignored(hass, radio, add_entry) -> None:
    """Only the current connection can make the entities unavailable."""
    await start(hass, add_entry())
    radio.advertise()
    await settle(hass)
    old = radio.link
    old.drop()
    await settle(hass)
    old._on_disconnect(old)  # noqa: SLF001
    await settle(hass)
    assert hass.states.get("binary_sensor.grill_status").state == "on"
    assert radio.connections == 2


async def test_last_cook_is_not_shown_on_reconnecting(hass, radio, add_entry) -> None:
    """An automation must not act on the temperature from the previous cook."""
    await start(hass, add_entry())
    radio.advertise()
    await settle(hass)
    seen = []
    async_track_state_change_event(hass, [PROBE], lambda event: seen.append(event.data["new_state"].state))
    radio.properties["PRB_TMP_ONE"] = 20.0
    radio.link.drop()
    await settle(hass)
    assert "unavailable" in seen
    assert "71.0" not in seen
    assert seen[-1] == "20.0"


async def test_pushes_do_not_delay_the_poll(hass, radio, add_entry) -> None:
    """Temperatures depend on the poll, however often other values are pushed."""
    entry = add_entry()
    await start(hass, entry)
    radio.advertise()
    await settle(hass)
    scheduled = entry.runtime_data[DSN]._unsub_refresh  # noqa: SLF001
    assert scheduled is not None
    radio.link.send({"o": "Odp", "i": 900, "p": {"n": "PRB_TMP_ONE", "v": 80.0}})
    await settle(hass)
    assert float(hass.states.get(PROBE).state) == 80
    assert entry.runtime_data[DSN]._unsub_refresh is scheduled  # noqa: SLF001


async def test_grill_that_drops_the_connection_as_it_powers_off(hass, radio, add_entry) -> None:
    """Losing the connection is what switching the grill off looks like."""
    await start(hass, add_entry())
    radio.advertise()
    await settle(hass)
    radio.drop_on = "TOFF"
    await hass.services.async_call("button", "press", {"entity_id": "button.grill_power_off"}, blocking=True)
    assert "TOFF" in [msg["p"].get("n") for msg in radio.received]


async def test_grill_already_on_and_paired_elsewhere_is_not_tried_again(hass, radio, add_entry) -> None:
    """Retries stop even when the grill was advertising before the integration loaded."""
    radio.bonded_elsewhere = True
    radio.advertise()
    await start(hass, add_entry())
    radio.advertise(name="Prestige-changed")
    await wait_for_retry(hass)
    assert radio.connections == 2


async def test_grill_paired_elsewhere_is_recognised_through_a_proxy(hass, radio, add_entry) -> None:
    """ESPHome reports the refusal differently from a built-in adapter."""
    radio.through_proxy = True
    issue = await raise_repair(hass, radio, add_entry(), bonded_elsewhere=True)
    assert issue.translation_key == "already_bonded"


async def test_messages_are_split_to_suit_a_proxy(hass, radio, add_entry) -> None:
    """The simulated grill refuses a message that is too long for one packet."""
    radio.through_proxy = True
    await start(hass, add_entry())
    radio.advertise()
    await settle(hass)
    assert radio.accepted == [True]


async def test_natural_gas_reported_by_the_grill_removes_tank_entities(hass, radio, add_entry) -> None:
    """The fuel type is remembered, and applied without the user doing anything."""
    entry = add_entry()
    radio.refused = set()
    radio.properties["DTYPE"] = 3
    await start(hass, entry)
    assert hass.states.get("sensor.grill_tank_weight") is not None
    radio.advertise()
    await settle(hass)
    assert entry.data[CONF_DEVICES][DSN]["dtype"] == 3
    left = {e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert not {f"{DSN}_{key}" for key in TANK_KEYS} & left
    assert f"{DSN}_probe_1" in left
    assert hass.states.get(PROBE).state == "71.0"
    assert radio.connections == 2, "one reload is enough"


@pytest.mark.parametrize("refuse_at", ["notify", "login"])
async def test_factory_reset_grill_pairs_again(hass, radio, add_entry, refuse_at) -> None:
    """A pairing the grill has forgotten is replaced straight away, without the user's help."""
    radio.old_pairing = True
    radio.refuse_at = refuse_at
    await start(hass, add_entry())
    radio.advertise()
    await settle(hass)
    assert radio.forgotten == 1
    assert radio.accepted == [True]
    assert not [i for i in ir.async_get(hass).issues.values() if i.domain == DOMAIN]


async def test_factory_reset_grill_that_has_to_be_found_again(hass, radio, add_entry) -> None:
    """An adapter that forgets the grill as well needs a moment, which is not a refusal."""
    radio.old_pairing = True
    radio.must_be_found_again = True
    await start(hass, add_entry())
    radio.advertise()
    await settle(hass)
    assert radio.accepted == []
    assert not [i for i in ir.async_get(hass).issues.values() if i.domain == DOMAIN]
    radio.advertise()
    await wait_for_retry(hass)
    assert radio.accepted == [True]


async def test_proxy_that_cannot_forget_a_pairing(hass, radio, add_entry) -> None:
    """The user is told, as nothing else can be done."""
    radio.can_forget = False
    issue = await raise_repair(hass, radio, add_entry(), old_pairing=True)
    assert issue.translation_key == "already_bonded"
    assert radio.connections == 1


async def test_grill_can_be_reset_more_than_once(hass, radio, add_entry) -> None:
    """A login that works allows pairing again the next time."""
    await start(hass, add_entry())
    radio.advertise()
    await settle(hass)
    for count in (1, 2):
        radio.old_pairing = True
        radio.link.drop()
        await settle(hass)
        assert radio.forgotten == count
        assert radio.accepted[-1] is True
        assert len(radio.accepted) == count + 1


@pytest.mark.parametrize(
    "problem",
    [
        {"connect_error": BleakConnectionError("weak signal")},
        {"connect_error": BleakError("failed")},
        {"notify_error": BleakError("disconnected")},
        {"notify_error": TimeoutError()},
        {"silent": True},
        {"key": "changed"},
        {"registered": False},
    ],
)
async def test_other_problems_never_forget_the_pairing(hass, radio, add_entry, problem) -> None:
    """A grill that is set up accepts no new pairings, so a good one must be kept."""
    for name, value in problem.items():
        setattr(radio, name, value)
    await start(hass, add_entry())
    with patch("custom_components.napoleon_home.bluetooth.session.AUTH_TIMEOUT", 0.01):
        radio.advertise()
        await settle(hass)
        for _ in range(6):
            await wait_for_retry(hass)
    assert radio.connections > 0
    assert radio.forgotten == 0


TANK = "sensor.grill_tank_weight"


async def test_tank_weight_and_fuel_type_stay_while_the_grill_is_off(hass, radio, add_entry) -> None:
    """The gas left can be checked before a cook, but other readings would mislead."""
    radio.properties |= {"TNK_WT": 9000.0, "BT_LVL": 4}
    await start(hass, add_entry(dtype=1))
    assert hass.states.get(TANK).state == "unavailable"
    assert hass.states.get("sensor.grill_fuel_type").state == "propane"
    radio.advertise()
    await settle(hass)
    assert hass.states.get("sensor.grill_battery").state == "80"
    radio.connect_error = BleakNotFoundError()
    radio.link.drop()
    await settle(hass)
    available = {state.entity_id for state in hass.states.async_all() if state.state != "unavailable"}
    assert available == {TANK, "sensor.grill_fuel_type", "binary_sensor.grill_status"}
    assert float(hass.states.get(TANK).state) == 9

    radio.connect_error = None
    radio.properties["TNK_WT"] = 5000.0
    radio.advertise()
    await wait_for_retry(hass)
    assert float(hass.states.get(TANK).state) == 5
    radio.link.send({"o": "Odp", "i": 900, "p": {"n": "TNK_WT", "v": -14400.0}})
    await settle(hass)
    assert hass.states.get(TANK).state == "unknown"


async def test_unknown_fuel_type_is_unavailable_while_the_grill_is_off(hass, radio, add_entry) -> None:
    """There is nothing to show until the grill or the user says what it is."""
    await start(hass, add_entry())
    assert hass.states.get("sensor.grill_fuel_type").state == "unavailable"


@pytest.mark.parametrize(("value", "unit", "reported"), [(9.0, "kg", None), (19.8, "lb", 1)])
async def test_tank_weight_survives_a_restart(hass, radio, add_entry, value, unit, reported) -> None:
    """The last reading comes back in the same unit, until the grill sends another."""
    mock_restore_cache_with_extra_data(
        hass, [(State(TANK, str(value)), {"native_value": value, "native_unit_of_measurement": unit})]
    )
    hass.config.units = US_CUSTOMARY_SYSTEM if unit == "lb" else METRIC_SYSTEM
    await start(hass, add_entry())
    state = hass.states.get(TANK)
    assert float(state.state) == value
    assert state.attributes["unit_of_measurement"] == unit
    radio.properties |= {"TNK_WT": 5000.0} | ({"GS_UNT": reported} if reported else {})
    radio.advertise()
    await settle(hass)
    assert float(hass.states.get(TANK).state) == (11 if unit == "lb" else 5)
