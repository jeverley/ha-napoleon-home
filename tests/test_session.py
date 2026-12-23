"""Tests for the Bluetooth session."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from custom_components.napoleon_home.bluetooth import NapoleonHomeDisconnectedError, NapoleonHomeWriteRejectedError
from custom_components.napoleon_home.const import PROP_TYPE_INT
from homeassistant.exceptions import ConfigEntryAuthFailed


async def test_accepted_write_returns(grill) -> None:
    """A reply without a status means the grill accepted the write."""
    await grill.session.write_property("TUNIT", PROP_TYPE_INT, 1)
    assert grill.writes[0]["p"] == {"n": "TUNIT", "t": 0, "v": 1}


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ({"o": "opr", "s": 5}, 5),
        ({"o": "opr", "p": {"n": "DTYPE", "s": 5}}, 5),
        ({"o": "ukn", "s": 3}, 3),
        ({"o": "ukn"}, 1),
    ],
)
async def test_refused_write_raises(grill, reply, status) -> None:
    """A refusal raises, even when it leaves out the property name."""
    grill.reply = lambda msg: [{**reply, "i": msg["i"]}]
    with pytest.raises(NapoleonHomeWriteRejectedError) as err:
        await grill.session.write_property("DTYPE", PROP_TYPE_INT, 1)
    assert err.value.status == status


async def test_reply_to_another_write_is_ignored(grill) -> None:
    """Only a reply with the same message ID settles a write."""
    grill.reply = lambda msg: [{"o": "opr", "i": msg["i"] + 1}]
    with (
        patch("custom_components.napoleon_home.bluetooth.session.WRITE_TIMEOUT", 0.01),
        pytest.raises(TimeoutError),
    ):
        await grill.session.write_property("TUNIT", PROP_TYPE_INT, 1)
    assert not grill.session._pending_writes  # noqa: SLF001


async def test_disconnect_releases_a_waiting_write(grill) -> None:
    """A disconnect ends the wait straight away."""
    grill.reply = lambda _msg: []
    task = asyncio.create_task(grill.session.write_property("TUNIT", PROP_TYPE_INT, 1))
    await asyncio.sleep(0)
    await grill.session.disconnect()
    with pytest.raises(NapoleonHomeDisconnectedError):
        await task


@pytest.mark.parametrize("reply", [{"o": "oac", "s": 4, "p": {"t": 2}}, {"o": "oac", "p": {"t": 2, "s": 4}}])
async def test_rejected_key_raises(grill, reply) -> None:
    """A rejected key is noticed wherever the grill puts the status."""

    async def _write(opcode, payload=None, *, ack_seq=None) -> None:
        grill.push({"o": "oac", "p": {"t": 1, "c": "AAAA"}} if payload["t"] == 1 else reply)

    with patch.object(grill.session, "write_msg", _write), pytest.raises(ConfigEntryAuthFailed):
        await grill.session.authenticate("key")
