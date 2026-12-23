"""Tests for upgrading a setup made by v1.1.0."""

from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.napoleon_home.const import CONF_DEVICES
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr, entity_registry as er

DOMAIN = "napoleon_home"
DSN = "AC000W000000001"

# Recorded by loading v1.1.0 and listing its entities.
V1_1_0_ENTITIES = {
    "binary_sensor": ["battery_saver_mode", "status"],
    "button": ["power_off"],
    "light": ["knob_lights"],
    "number": [
        "automatic_shutoff",
        "empty_tank_weight",
        "full_tank_weight",
        "grill_target",
        "probe_1_target",
        "probe_2_target",
        "probe_3_target",
    ],
    "select": ["display_brightness", "tank_unit", "temperature_unit"],
    "sensor": [
        "battery",
        "country",
        "firmware",
        "gas_tank_name",
        "grill",
        "probe_1",
        "probe_2",
        "probe_3",
        "region",
        "tank_weight",
    ],
}


def v1_1_0_entry(region: str = "eu", **kwargs) -> MockConfigEntry:
    """Return the data v1.1.0 stored for one grill."""
    data = {
        "region": region,
        "username": "user@example.com",
        "access_token": "access",
        "refresh_token": "refresh",
        "token_expiry": 1750000000.0,
        CONF_DEVICES: {
            DSN: {
                "bt_mac_address": "AA:BB:CC:DD:EE:FF",
                "local_key": "local-key",
                "local_key_id": 7,
                "name": "Grill",
            }
        },
    }
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"user@example.com_{region}",
        **{"version": 1, "minor_version": 1, "data": data, **kwargs},
    )


async def test_upgrade_keeps_the_grill_and_its_entities(hass, radio) -> None:
    """Nothing has to be set up again, and renamed entities keep their names."""
    entry = v1_1_0_entry(options={"poll_interval": 60})
    entry.add_to_hass(hass)
    before = entry.data[CONF_DEVICES][DSN]
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, DSN)})
    registry = er.async_get(hass)
    entity_ids = {
        (platform, key): registry.async_get_or_create(
            platform,
            DOMAIN,
            f"{DSN}_{key}",
            config_entry=entry,
            device_id=device.id,
            suggested_object_id=f"my_{key}",
        ).entity_id
        for platform, keys in V1_1_0_ENTITIES.items()
        for key in keys
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    radio.advertise()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (entry.version, entry.minor_version) == (1, 2)
    assert entry.data[CONF_DEVICES][DSN] == {**before, "model": "prestige", "oem_model": "thermometer-mqtt-eu"}
    assert entry.data["refresh_token"] == "refresh"
    assert entry.options == {"poll_interval": 60}
    assert radio.accepted == [True]

    retired = entity_ids.pop(("select", "tank_unit"))
    assert registry.async_get(retired) is None
    for entity_id in entity_ids.values():
        assert registry.async_get(entity_id).device_id == device.id
        assert hass.states.get(entity_id) is not None, f"{entity_id} is no longer provided"
        assert not hass.states.get(entity_id).attributes.get("restored"), f"{entity_id} is no longer provided"
    assert float(hass.states.get("sensor.my_probe_1").state) == 71
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(("region", "oem_model"), [("eu", "thermometer-mqtt-eu"), ("us", "thermometer-mqtt-us")])
async def test_upgrade_works_out_the_model_from_the_region(hass, radio, region, oem_model) -> None:
    """v1.1.0 only supported Prestige grills, which differ by region."""
    entry = v1_1_0_entry(region)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.data[CONF_DEVICES][DSN]["oem_model"] == oem_model


async def test_newer_setup_is_refused(hass, radio) -> None:
    """A setup changed by a later version is left alone."""
    entry = v1_1_0_entry(minor_version=3)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR
