"""Tests for setting up a grill."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from custom_components.napoleon_home.api import NapoleonHomeApiClientCommunicationError
from custom_components.napoleon_home.config_flow_handler.config_flow import (
    NapoleonHomeBLEConnectionError,
    NapoleonHomeConfigFlowHandler,
    NapoleonHomeMacAddressRequiredError,
)
from homeassistant.exceptions import ConfigEntryAuthFailed

CANDIDATES = [("DSN1", "Grill", "", "thermometer-mqtt-eu"), ("DSN2", "Other", "", "thermometer-mqtt-eu")]


@pytest.mark.parametrize(
    ("failures", "expected"),
    [
        ([NapoleonHomeBLEConnectionError()], "ble_auth_failed"),
        ([NapoleonHomeMacAddressRequiredError()], "ble_discovery_required"),
        ([NapoleonHomeApiClientCommunicationError()], "cannot_connect"),
        ([ValueError()], "unknown"),
        ([ConfigEntryAuthFailed(), ConfigEntryAuthFailed()], "ble_key_rejected"),
        ([ConfigEntryAuthFailed(), NapoleonHomeBLEConnectionError()], "ble_auth_failed"),
    ],
)
async def test_setup_reports_what_went_wrong(failures, expected) -> None:
    """A failed connection is not reported as an account with no grills."""
    flow = NapoleonHomeConfigFlowHandler()
    client = AsyncMock()
    client.async_fetch_key.return_value = ("key", 1)
    with patch.object(flow, "_async_finish", side_effect=failures):
        result, errors = await flow._async_try_candidates(CANDIDATES, client, "token")  # noqa: SLF001
    assert result is None
    assert errors == {"base": expected}
