"""Tests for grill state and device profiles."""

from __future__ import annotations

import pytest

from custom_components.napoleon_home.data import NapoleonHomeGrillState, format_target, parse_target
from custom_components.napoleon_home.device_profiles import PRESTIGE_PRO_PROFILE, PRESTIGE_PROFILE


def test_target_uses_the_app_format() -> None:
    """Targets are written exactly as the app writes them."""
    assert format_target(63) == '{"ptr":[63.0]}'


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('{"ptr":[63.0]}', 63.0),
        ('{"ptr":[63.0,70.0]}', 63.0),
        ('{"ptr":[4095.0]}', None),
        ('{"ptr":[]}', None),
        ("{broken", None),
        (63, 63.0),
        ("63", 63.0),
        (0, None),
        (4095, None),
    ],
)
def test_parse_target(value, expected) -> None:
    """Every known target format is understood."""
    assert parse_target(value) == expected


def test_empty_poll_keeps_the_target() -> None:
    """Some firmware answers target polls with an empty string."""
    state = NapoleonHomeGrillState()
    state.update_from_property("TRGT_TMP_ONE", '{"ptr":[63.0]}')
    state.update_from_property("TRGT_TMP_ONE", "")
    assert state.target_temps[1] == 63.0


def test_dtype_numbering_differs_between_models() -> None:
    """DTYPE 3 is natural gas on Prestige but propane on Prestige Pro."""
    assert PRESTIGE_PROFILE.gas_models[3].fuel_type == "natural_gas"
    assert PRESTIGE_PRO_PROFILE.gas_models[3].fuel_type == "propane"
