"""BearerPump routing tests.

The pump exists to serialize sends: two concurrent ``send()`` calls would
interleave their SAR frames and corrupt reassembly at the peer. Proxy
configuration must therefore go through the SAME pump as network PDUs even
though it travels under a different proxy message type.
"""

import asyncio

import pytest

from btmesh.proxy_pdu import MSG_TYPE_NETWORK_PDU, MSG_TYPE_PROXY_CONFIG
from btmesh.pump import BearerPump


class RecordingBearer:
    """Bearer stand-in recording every (msg_type, payload) it is handed."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, bytes]] = []

    async def send(self, msg_type: int, payload: bytes) -> None:
        self.sent.append((msg_type, payload))


async def _drain(bearer: RecordingBearer, expected: int) -> None:
    for _ in range(100):
        if len(bearer.sent) >= expected:
            return
        await asyncio.sleep(0.001)


async def test_put_can_override_the_message_type_preserving_order():
    """A per-PDU message type rides the same queue, so ordering is preserved."""
    bearer = RecordingBearer()
    pump = BearerPump(bearer, MSG_TYPE_NETWORK_PDU)
    pump.start()
    try:
        pump.put(b"\x01", msg_type=MSG_TYPE_PROXY_CONFIG)
        pump.put(b"\x02")  # falls back to the pump's default type
        await _drain(bearer, 2)
    finally:
        await pump.stop()

    assert bearer.sent == [
        (MSG_TYPE_PROXY_CONFIG, b"\x01"),
        (MSG_TYPE_NETWORK_PDU, b"\x02"),
    ]


async def test_flush_waits_until_every_queued_pdu_reached_the_bearer():
    """A fire-and-forget sender needs to know the PDU left before it returns.

    Without this, a caller that queues a PDU and immediately stops the pump
    (as a fire-and-forget group Set does, with no Status reply to await) races
    the drain: ``stop()`` cancels the task before it ever resumes from
    ``queue.get()``, and the PDU is silently dropped.
    """
    bearer = RecordingBearer()
    pump = BearerPump(bearer, MSG_TYPE_NETWORK_PDU)
    pump.start()
    try:
        pump.put(b"\x01")
        await pump.flush()
        assert bearer.sent == [(MSG_TYPE_NETWORK_PDU, b"\x01")]
    finally:
        await pump.stop()


class BrokenBearer:
    """Bearer whose GATT write fails, as on a link that just dropped."""

    async def send(self, msg_type: int, payload: bytes) -> None:
        raise ConnectionError("link lost")


async def test_flush_fails_at_once_when_the_pump_dies_on_the_write():
    """A dead pump never drains its queue, so ``flush`` used to wait forever.

    The caller (a group Set, which has no reply to wait for) only got out when
    its own command timeout fired, and learnt nothing about why.
    """
    pump = BearerPump(BrokenBearer(), MSG_TYPE_NETWORK_PDU)
    pump.start()
    try:
        pump.put(b"\x01")
        with pytest.raises(ConnectionError, match="link lost"):
            await asyncio.wait_for(pump.flush(), timeout=1)
    finally:
        await pump.stop()


async def test_flush_fails_at_once_on_a_pump_that_is_already_dead():
    pump = BearerPump(BrokenBearer(), MSG_TYPE_NETWORK_PDU)
    pump.start()
    try:
        pump.put(b"\x01")
        for _ in range(100):
            if pump.failure is not None:
                break
            await asyncio.sleep(0.001)
        pump.put(b"\x02")
        with pytest.raises(ConnectionError, match="link lost"):
            await asyncio.wait_for(pump.flush(), timeout=1)
    finally:
        await pump.stop()
