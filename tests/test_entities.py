"""Tests for entities, from a service call through to the message the grill receives."""

from __future__ import annotations

import pytest

from custom_components.napoleon_home.const import DOMAIN
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

DSN = "AC000W000000001"


async def call(hass, domain, service, entity_id, **data) -> None:
    """Call a service and wait for it."""
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)


async def test_accepted_change_is_shown(hass, setup_grill, grill) -> None:
    """Each control updates once the grill accepts its value."""
    await setup_grill()
    await call(hass, "select", "select_option", "select.grill_temperature_unit", option="fahrenheit")
    await call(hass, "select", "select_option", "select.grill_display_brightness", option="high")
    await call(hass, "number", "set_value", "number.grill_automatic_shutoff", value=3)
    await call(hass, "light", "turn_off", "light.grill_knob_lights")

    assert hass.states.get("select.grill_temperature_unit").state == "fahrenheit"
    assert hass.states.get("select.grill_display_brightness").state == "high"
    assert float(hass.states.get("number.grill_automatic_shutoff").state) == 3
    assert hass.states.get("light.grill_knob_lights").state == "off"
    assert [(m["p"]["n"], m["p"]["v"]) for m in grill.writes] == [
        ("TUNIT", 1),
        ("BRT_LVL", 5),
        ("AUTO_T_OUT", 180),
        ("LCD_OFF", 1),
    ]


async def test_refused_change_raises_and_keeps_the_old_value(hass, setup_grill, grill) -> None:
    """A refused change is reported and never shown."""
    await setup_grill()
    grill.reply = lambda msg: [{"o": "opr", "i": msg["i"], "s": 5}]
    with pytest.raises(HomeAssistantError) as err:
        await call(hass, "select", "select_option", "select.grill_temperature_unit", option="fahrenheit")
    assert err.value.translation_key == "write_rejected"
    assert err.value.translation_placeholders == {"property": "TUNIT", "status": "5"}
    assert hass.states.get("select.grill_temperature_unit").state == "celsius"


async def test_change_while_disconnected_raises(setup_grill, grill) -> None:
    """A change is not silently dropped while the grill is away."""
    setup = await setup_grill()
    grill.is_connected = False
    with pytest.raises(HomeAssistantError) as err:
        await setup.coordinator.async_set_property("TUNIT", 0, 1)
    assert err.value.translation_key == "write_not_connected"
    assert not grill.writes


async def test_value_pushed_by_the_grill_wins(hass, setup_grill, grill) -> None:
    """If the grill pushes a different value with its reply, that value is shown."""
    await setup_grill()
    grill.reply = lambda msg: [
        {"o": "Odp", "i": 99, "p": {"n": "AUTO_T_OUT", "v": 120}},
        *grill.accept(msg),
    ]
    await call(hass, "number", "set_value", "number.grill_automatic_shutoff", value=3)
    assert float(hass.states.get("number.grill_automatic_shutoff").state) == 2


async def test_empty_target_push_does_not_hide_the_new_target(hass, setup_grill, grill) -> None:
    """An empty push says nothing about the target, so the accepted one is shown."""
    await setup_grill()
    grill.reply = lambda msg: [{"o": "Odp", "i": 99, "p": {"n": msg["p"]["n"], "v": ""}}, *grill.accept(msg)]
    await call(hass, "number", "set_value", "number.grill_probe_1_target", value=63)
    assert float(hass.states.get("number.grill_probe_1_target").state) == 63


async def test_power_off_may_disconnect(hass, setup_grill, grill) -> None:
    """The grill may switch off before replying, which is not a failure."""

    def _power_down(_msg):
        grill.is_connected = False
        grill.session._fail_pending_writes()  # noqa: SLF001
        return []

    await setup_grill()
    grill.reply = _power_down
    await call(hass, "button", "press", "button.grill_power_off")
    assert grill.written("TOFF") == [1]


async def test_set_and_clear_target(hass, setup_grill, grill) -> None:
    """Targets are set and cleared in the app's format."""
    await setup_grill()
    await call(hass, "number", "set_value", "number.grill_probe_1_target", value=63)
    assert float(hass.states.get("number.grill_probe_1_target").state) == 63
    await call(hass, "button", "press", "button.grill_clear_probe_1_target")
    assert hass.states.get("number.grill_probe_1_target").state == "unknown"
    assert grill.written("TRGT_TMP_ONE") == ['{"ptr":[63.0]}', '{"ptr":[4095.0]}']
    assert grill.writes[0]["p"]["t"] == 4


@pytest.mark.parametrize("tunit", [0, 1])
async def test_temperatures_convert_once(hass, setup_grill, grill, tunit) -> None:
    """The grill always speaks Celsius, whatever unit it displays."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    await setup_grill()
    grill.push({"o": "Odp", "i": 1, "p": {"n": "TUNIT", "v": tunit}})
    grill.push({"o": "gpr", "i": 2, "p": {"n": "PRB_TMP_ONE", "v": 100.0}})
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.grill_probe_1").state) == pytest.approx(212)
    await call(hass, "number", "set_value", "number.grill_probe_1_target", value=212)
    assert grill.written("TRGT_TMP_ONE") == ['{"ptr":[100.0]}']


async def test_targets_forgotten_on_disconnect(hass, setup_grill) -> None:
    """Targets may change while the grill is away, so old ones are not kept."""
    setup = await setup_grill()
    await call(hass, "number", "set_value", "number.grill_probe_1_target", value=63)
    setup.coordinator._on_disconnect(setup.coordinator._session)  # noqa: SLF001
    assert setup.coordinator.data.target_temps[1] is None


@pytest.mark.parametrize(
    ("device", "fuel_type", "has_tank"),
    [
        ({}, "unknown", True),
        ({"dtype": 1}, "propane", True),
        ({"dtype": 3}, "natural_gas", False),
        ({"fuel_type": "propane"}, "propane", True),
        ({"dtype": 1, "fuel_type": "natural_gas"}, "natural_gas", False),
    ],
)
async def test_tank_entities_follow_fuel_type(hass, setup_grill, device, fuel_type, has_tank) -> None:
    """Only natural gas rules tank entities out, and the user's choice comes first."""
    await setup_grill(**device)
    assert hass.states.get("sensor.grill_fuel_type").state == fuel_type
    assert (hass.states.get("sensor.grill_tank_weight") is not None) is has_tank


async def test_fuel_type_reported_by_the_grill(hass, setup_grill, grill) -> None:
    """A grill that does report its fuel type needs no setting."""
    setup = await setup_grill()
    grill.push({"o": "gpr", "i": 1, "p": {"n": "DTYPE", "v": 2}})
    await hass.async_block_till_done()
    assert setup.entry.data["devices"][DSN]["dtype"] == 2
    assert setup.entry.runtime_data[DSN].fuel_type == "propane"


async def test_tank_unit_is_unknown_until_reported(hass, setup_grill, grill) -> None:
    """The unit is not guessed."""
    await setup_grill()
    assert hass.states.get("sensor.grill_tank_unit").state == "unknown"
    grill.push({"o": "gpr", "i": 1, "p": {"n": "GS_UNT", "v": 1}})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.grill_tank_unit").state == "lbs"


async def test_tank_weights_in_pounds(hass, setup_grill, grill) -> None:
    """Pounds are converted to the grams the grill stores, from a range starting at zero."""
    await setup_grill(dtype=1)
    await call(hass, "number", "set_value", "number.grill_empty_tank_weight", value=10)
    grill.push({"o": "gpr", "i": 1, "p": {"n": "GS_UNT", "v": 1}})
    await hass.async_block_till_done()

    state = hass.states.get("number.grill_empty_tank_weight")
    assert state.attributes["min"] == 0
    assert state.attributes["unit_of_measurement"] == "lb"
    assert float(state.state) == pytest.approx(22.0)
    await call(hass, "number", "set_value", "number.grill_empty_tank_weight", value=20)
    assert grill.written("EMTY_TNK_W") == [10000, 9072]


async def test_retired_selects_are_removed(hass, setup_grill) -> None:
    """Selects from earlier versions do not linger as unavailable."""
    registry = er.async_get(hass)
    for key in ("tank_unit", "device_model"):
        registry.async_get_or_create("select", DOMAIN, f"{DSN}_{key}")
    setup = await setup_grill(dtype=1)
    assert registry.async_get_entity_id("select", DOMAIN, f"{DSN}_tank_unit") is None
    assert registry.async_get_entity_id("select", DOMAIN, f"{DSN}_device_model") is None
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), setup.entry.entry_id)
    assert device.model == "Prestige 500"


async def test_battery_saver_refusal_does_not_raise(setup_grill, grill, caplog) -> None:
    """A failed background write is logged instead of breaking the connection."""
    setup = await setup_grill()
    grill.reply = lambda msg: [{"o": "opr", "i": msg["i"], "s": 5}]
    await setup.coordinator._async_apply_bsmode()  # noqa: SLF001
    assert "could not set BSMODE=1" in caplog.text


async def test_grill_temperature_does_not_need_a_connected_flag(hass, setup_grill, grill) -> None:
    """Channel 4 is part of the grill, so there is nothing to plug in."""
    await setup_grill()
    grill.push({"o": "gpr", "i": 1, "p": {"n": "PRB_STAT", "v": 1}})
    grill.push({"o": "gpr", "i": 2, "p": {"n": "PRB_TMP_FOUR", "v": 200.0}})
    grill.push({"o": "gpr", "i": 3, "p": {"n": "PRB_TMP_TWO", "v": 60.0}})
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.grill_grill").state) == 200
    assert hass.states.get("sensor.grill_probe_2").state == "unavailable"
