"""Tests for connecting, supported models and diagnostics."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.napoleon_home.const import CONF_DEVICES
from custom_components.napoleon_home.device_profiles import (
    DEVICE_BLE_NAME_PREFIXES,
    PRESTIGE_PROFILE,
    SUPPORTED_OEM_MODELS,
    resolve_profile,
)
from custom_components.napoleon_home.diagnostics import async_get_config_entry_diagnostics

DSN = "AC000W000000001"
LISTENERS = "custom_components.napoleon_home.coordinator.listeners"


def test_only_verified_models_are_offered() -> None:
    """Models nobody has tested are not picked up by discovery or the account list."""
    assert PRESTIGE_PROFILE.oem_models == SUPPORTED_OEM_MODELS
    assert DEVICE_BLE_NAME_PREFIXES == ("Prestige",)
    assert resolve_profile("thermometer-mqtt-us") is PRESTIGE_PROFILE


@pytest.mark.parametrize("model", ["prestige_pro", "electric_grill"])
async def test_unsupported_grill_from_a_beta_is_skipped(hass, setup_grill, caplog, model) -> None:
    """A grill added by a beta does not stop the others from loading."""
    setup = await setup_grill()
    device = setup.entry.data[CONF_DEVICES][DSN]
    hass.config_entries.async_update_entry(
        setup.entry,
        data={**setup.entry.data, CONF_DEVICES: {DSN: device, "OTHER": {**device, "name": "Pro", "model": model}}},
    )
    await hass.async_block_till_done()
    assert list(setup.entry.runtime_data) == [DSN]
    assert "Skipping Pro" in caplog.text


async def test_disconnect_while_setting_battery_saver_can_reconnect(hass, setup_grill, grill) -> None:
    """Waiting for the first write does not block reconnecting."""
    setup = await setup_grill()
    coordinator = setup.coordinator
    coordinator._session = None  # noqa: SLF001
    grill.reply = lambda _msg: []
    with (
        patch(f"{LISTENERS}.NapoleonHomeBLESession", return_value=grill.session),
        patch.object(grill.session, "connect", AsyncMock()),
        patch.object(grill.session, "authenticate", AsyncMock()),
    ):
        await asyncio.wait_for(coordinator._connect_and_run(None), timeout=1)  # noqa: SLF001
    assert coordinator.authenticated
    assert grill.written("BSMODE") == [1]
    assert not coordinator._connecting  # noqa: SLF001
    await grill.session.disconnect()


async def test_diagnostics_hide_personal_details(hass, setup_grill) -> None:
    """Nothing that identifies the account or the grill is included."""
    setup = await setup_grill()
    hass.config_entries.async_update_entry(
        setup.entry, data={**setup.entry.data, "access_token": "secret-access", "refresh_token": "secret-refresh"}
    )
    await hass.async_block_till_done()
    text = json.dumps(await async_get_config_entry_diagnostics(hass, setup.entry), default=str)
    for secret in ("secret-access", "secret-refresh", "user@example.com", DSN, "AA:BB:CC:DD:EE:FF", '"key"'):
        assert secret not in text
