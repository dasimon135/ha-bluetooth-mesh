"""Tests for the mesh runtime coordinator (Task B3, on-demand model).

The coordinator now connects to the proxy *per command*, runs, and disconnects
again — freeing the lamp's single proxy slot after every command. Here the two
BLE seams are mocked — ``find_proxy_address`` and ``async_connect_bearer`` from
:mod:`.mesh_transport` — and a ``FakeController`` is injected in place of the
real :class:`btmesh.controller.MeshController`, so no radios are touched. Run in
the daikin_madoka venv (HA + HHCC)::

    PYTHONPATH="tests/ha/_winshims;src" .../daikin_madoka/.venv/Scripts/python.exe \
        -m pytest tests/ha/test_coordinator.py -q
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# The library venv (uv run pytest) also collects tests/ha but has no HA; this
# skips there and runs for real in the daikin_madoka venv.
pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bluetooth_mesh import coordinator as coordinator_mod
from custom_components.bluetooth_mesh.btmesh.fanout import FanoutBearer
from custom_components.bluetooth_mesh.const import (
    CONF_ALL_PROXIES,
    CONF_CONNECT_JSON,
    CONF_KEEPALIVE,
    CONF_SRC_ADDR,
    DOMAIN,
)
from custom_components.bluetooth_mesh.coordinator import (
    SEQ_SAFETY_MARGIN,
    SILENT_THRESHOLD,
    STORAGE_VERSION,
    UNREACHABLE_THRESHOLD,
    MeshCoordinator,
)
from custom_components.bluetooth_mesh.mesh_transport import MeshTransportError

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sample.connect.json"
PROXY_ADDR = "AA:BB:CC:DD:EE:FF"
# A second proxy for the tests that assert the held address can move.
OTHER_PROXY_ADDR = "C3:EB:49:65:67:55"
UNICAST = 0x000C


class FakeController:
    """Stand-in for MeshController: records lifecycle + moving seq/tid cursors.

    The coordinator now builds ``MeshController(..., seq=self._seq,
    tid=self._tid)`` and reads back both ``controller.seq`` and
    ``controller.tid`` after each command, so this fake must expose a ``tid``
    attribute and advance it (like ``seq``) whenever it emits a Set message.
    """

    def __init__(self, seq: int = 0x100, tid: int = 0) -> None:
        self.started = False
        self.stopped = False
        self.seq = seq
        self.tid = tid
        self.calls: list[tuple] = []
        # Mirrors MeshController.failed: True once the TX pump died, i.e. the
        # controller can no longer transmit anything (commands still return
        # None rather than raising, so this flag is the only signal).
        self.failed = False
        # Mirrors MeshController: the last authenticated Secure Network Beacon
        # and the IV Index this controller encrypts with.
        self.beacon = None
        self.iv_index = 0
        self.transitions: list[float | None] = []
        # What the node answers to a Composition Data Get (None = silence).
        self.composition = "composition-sentinel"

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def set_onoff(
        self, unicast: int, on: bool, *, timeout: float = 5.0, retries: int = 1,
        transition: float | None = None,
    ) -> bool:
        self.calls.append(("set_onoff", unicast, on))
        self.transitions.append(transition)
        self.seq += 1
        self.tid = (self.tid + 1) & 0xFF
        return on

    async def get_onoff(self, unicast: int, *, timeout: float = 5.0) -> bool:
        self.calls.append(("get_onoff", unicast))
        return True

    async def set_lightness(
        self, unicast: int, level_0_1: float, *, timeout: float = 5.0,
        transition: float | None = None,
    ) -> int:
        self.calls.append(("set_lightness", unicast, level_0_1))
        self.transitions.append(transition)
        self.seq += 1
        self.tid = (self.tid + 1) & 0xFF
        return round(level_0_1 * 0xFFFF)

    async def set_ctl(
        self, unicast: int, level_0_1: float, kelvin: int, *, timeout: float = 5.0,
        transition: float | None = None,
    ) -> int:
        self.calls.append(("set_ctl", unicast, level_0_1, kelvin))
        self.transitions.append(transition)
        self.seq += 1
        self.tid = (self.tid + 1) & 0xFF
        return kelvin

    async def set_ctl_temperature(
        self, unicast: int, kelvin: int, *, timeout: float = 5.0,
        transition: float | None = None,
    ) -> int:
        self.calls.append(("set_ctl_temperature", unicast, kelvin))
        self.transitions.append(transition)
        self.seq += 1
        self.tid = (self.tid + 1) & 0xFF
        return kelvin

    async def get_composition(
        self, unicast: int, *, page: int = 0, timeout: float = 5.0
    ):
        self.calls.append(("get_composition", unicast))
        self.seq += 1
        return self.composition

    async def set_group_onoff(
        self, group_address: int, on: bool, *, transition: float | None = None
    ) -> None:
        self.calls.append(("set_group_onoff", group_address, on))
        self.transitions.append(transition)
        self.seq += 1
        self.tid = (self.tid + 1) & 0xFF

    async def set_group_lightness(
        self, group_address: int, level_0_1: float, *,
        transition: float | None = None,
    ) -> None:
        self.calls.append(("set_group_lightness", group_address, level_0_1))
        self.transitions.append(transition)
        self.seq += 1
        self.tid = (self.tid + 1) & 0xFF


def _make_entry(hass) -> MockConfigEntry:
    """A config entry carrying the sanitized sample .connect JSON."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECT_JSON: FIXTURE.read_text(encoding="utf-8")},
        unique_id="0F0E0D0C-0B0A-0908-0706-050403020100",
    )
    entry.add_to_hass(hass)
    return entry


@contextlib.contextmanager
def _patch_transport(controller, *, address=PROXY_ADDR, ctor_side_effect=None):
    """Patch the BLE seams (transport + discovery) and MeshController.

    Yields the mocked BLE *client* so tests can assert it was disconnected after
    every command (the core requirement of the on-demand model). Its
    ``disconnect`` is an ``AsyncMock`` so ``await client.disconnect()`` works.
    """
    kwargs = (
        {"side_effect": ctor_side_effect}
        if ctor_side_effect is not None
        else {"return_value": controller}
    )
    client = MagicMock()
    client.disconnect = AsyncMock()
    with (
        patch.object(coordinator_mod, "find_proxy_address", return_value=address),
        patch.object(
            coordinator_mod,
            "async_connect_bearer",
            new=AsyncMock(return_value=(client, MagicMock())),
        ),
        patch.object(coordinator_mod, "MeshController", **kwargs),
        patch.object(coordinator_mod, "discovered_proxies", return_value=[]),
        # Push discovery goes through HA's bluetooth manager, which no test
        # here sets up; the dedicated test re-patches this with its own stub.
        patch.object(
            coordinator_mod,
            "async_register_proxy_callback",
            return_value=lambda: None,
        ),
    ):
        yield client


async def test_command_reuses_held_connection_persists_seq_frees_on_stop(hass) -> None:
    """A command runs on the kept-alive connection, saves seq, holds the link,
    and only frees the lamp's slot on stop."""
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()

        # The initial probe made us available.
        assert coord.available is True
        assert coord.network.nodes[0].unicast == UNICAST

        result = await coord.async_set_onoff(UNICAST, True)
        assert result is True
        assert fake.calls[-1] == ("set_onoff", UNICAST, True)

        # Keep-alive: the connection is HELD after the command, not dropped, so
        # the next command skips the multi-second connect.
        assert coord._controller is fake

        # SEQ (and the IV Index it is only unique within) mirrored to the Store.
        stored = await coord._store.async_load()
        assert stored == {"seq": fake.seq, "iv_index": 0}

        # No repair issue while healthy.
        assert (
            ir.async_get(hass).async_get_issue(
                DOMAIN, f"proxy_unreachable_{entry.entry_id}"
            )
            is None
        )

    await coord.async_stop()
    # Stop frees the slot: controller stopped, client disconnected, ref cleared.
    assert coord._controller is None
    assert fake.stopped is True
    assert client.disconnect.await_count >= 1


async def test_async_set_group_onoff_sends_unacknowledged_and_says_it_left(
    hass,
) -> None:
    """A group Set is fire-and-forget: nothing to settle on, but it did leave.

    Unlike ``async_set_onoff``, which waits for the target's Status, a group
    address gets no single reply to wait for (ha-bluetooth-mesh#33) — an acked
    Set there would get one Status per subscribed member instead. What it can
    report is whether it was sent, so the group can put its members back when
    it was not.
    """
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()

        result = await coord.async_set_group_onoff(0xC028, True)

        assert result is True
        assert fake.calls[-1] == ("set_group_onoff", 0xC028, True)
    await coord.async_stop()


async def test_async_set_group_lightness_sends_unacknowledged(hass) -> None:
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()

        result = await coord.async_set_group_lightness(0xC028, 1.0)

        assert result is True
        assert fake.calls[-1] == ("set_group_lightness", 0xC028, 1.0)
    await coord.async_stop()


async def test_keepalive_permanent_by_default_never_arms_idle(hass) -> None:
    """Default keep-alive (0) holds the connection with NO idle-drop timer."""
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        assert coord._idle_timeout == 0  # shipped default: always connected
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        assert coord._controller is fake  # held
        assert coord._idle_unsub is None  # but never dropped for inactivity
        await coord.async_stop()


async def test_keepalive_timeout_arms_and_stop_cancels_idle_drop(hass) -> None:
    """A positive keep-alive option arms the idle-drop timer; stop cancels it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECT_JSON: FIXTURE.read_text(encoding="utf-8")},
        options={CONF_KEEPALIVE: 30},
        unique_id="0F0E0D0C-0B0A-0908-0706-050403020100",
    )
    entry.add_to_hass(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        assert coord._idle_timeout == 30
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        assert coord._controller is fake
        assert coord._idle_unsub is not None  # idle drop scheduled
    await coord.async_stop()
    assert coord._idle_unsub is None  # cancelled on stop


async def test_failed_controller_start_disconnects_the_client(hass) -> None:
    """A connect that dies after the BLE link is up must still free the slot.

    ``async_connect_bearer`` returns a CONNECTED client; if bringing the mesh
    controller up on top of it then fails (a GATT subscribe error, or the
    connect timeout firing during ``start()``), that client is the only thing
    holding the lamp's single proxy slot. Leaking it locks out Home Assistant
    AND the vendor app — and the coordinator then blames an unreachable proxy
    while itself holding the slot.
    """
    entry = _make_entry(hass)

    class FailingStartController(FakeController):
        async def start(self) -> None:
            raise RuntimeError("could not subscribe to the proxy Data Out")

    with _patch_transport(FailingStartController()) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()  # probes once, and the connect fails

        assert coord._controller is None
        assert coord._client is None
        assert client.disconnect.await_count == 1  # the slot was handed back
    await coord.async_stop()


async def test_failed_controller_construction_disconnects_the_client(hass) -> None:
    """Same guarantee when the controller cannot even be built."""
    entry = _make_entry(hass)

    def ctor(network, bearer, *, src_addr, seq, tid, iv_index, app_key):
        raise ValueError("bad network model")

    with _patch_transport(None, ctor_side_effect=ctor) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()

        assert coord._controller is None
        assert client.disconnect.await_count == 1
    await coord.async_stop()


async def test_dead_transport_drops_the_held_connection(hass) -> None:
    """A controller whose TX pump died is torn down, not held for reuse.

    Commands are best-effort: a dead transport makes them return None, exactly
    like an unconfirmed Status, so nothing raises and the error path never runs.
    Without an explicit check the coordinator would keep the wedged controller
    forever — the entity stays available while every command silently does
    nothing until the entry is reloaded.
    """
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        assert coord._controller is fake  # healthy: held for the next command

        fake.failed = True  # the GATT write failed; the pump is dead
        await coord.async_set_onoff(UNICAST, False)

        assert coord._controller is None  # dropped, so the next call reconnects
        assert fake.stopped is True
        assert client.disconnect.await_count >= 1
    await coord.async_stop()


async def test_dead_transport_is_never_reused_by_the_next_command(hass) -> None:
    """A held controller that died between commands is replaced, not reused.

    The pump dies asynchronously, so it can fail just after a command returned
    and the post-command check saw a healthy controller. The next command must
    still notice before reusing the link.
    """
    entry = _make_entry(hass)
    built: list[FakeController] = []

    def ctor(network, bearer, *, src_addr, seq, tid, iv_index, app_key):
        built.append(FakeController(seq=seq, tid=tid))
        return built[-1]

    with _patch_transport(None, ctor_side_effect=ctor):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        held = coord._controller

        # It died after the command returned, so the coordinator still holds it.
        held.failed = True
        await coord.async_set_onoff(UNICAST, False)

        assert coord._controller is not held  # reconnected instead of reusing
        assert held.stopped is True
        assert coord._controller.calls[-1] == ("set_onoff", UNICAST, False)
    await coord.async_stop()


async def test_the_proxy_address_is_published_once_connected(hass) -> None:
    """The address is what makes the held slot resolvable outside this
    integration: the sensor platform writes it onto the device as a
    `connections` entry. Before the first connect there is none to publish, and
    inventing one would claim a slot nobody holds."""
    entry = _make_entry(hass)

    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)
        assert coord.proxy_address is None

        await coord.async_start()
        assert coord.proxy_address == PROXY_ADDR
    await coord.async_stop()


async def test_the_proxy_address_survives_a_teardown(hass) -> None:
    """Dropping it whenever the link goes idle would make the device
    unresolvable at exactly the moment somebody asks who holds the slot -- and
    the link being idle is the normal state of an on-demand connection."""
    entry = _make_entry(hass)

    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord._teardown()

        assert coord.proxy_address == PROXY_ADDR
    await coord.async_stop()


async def test_a_reconnect_to_another_proxy_republishes_the_address(hass) -> None:
    """A mesh proxy address is *random static* and the mesh may be reached
    through a different node entirely, so the published one can go stale while
    we still believe we are available.

    `_set_available` stays silent without a transition, so this change has to
    announce itself -- otherwise the device would keep claiming a BLE
    connection it no longer has, and a slot reader resolving that address would
    name this device for somebody else's slot.
    """
    entry = _make_entry(hass)
    events: list[str | None] = []

    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        coord.async_add_listener(lambda: events.append(coord.proxy_address))

        # Still available, so only the address change can speak here.
        # Deliberately not PROXY_ADDR: the whole assertion is that a DIFFERENT
        # address speaks for itself.
        with patch.object(
            coordinator_mod, "find_proxy_address", return_value=OTHER_PROXY_ADDR
        ):
            await coord._teardown()
            await coord.async_set_onoff(UNICAST, True)

        assert coord.proxy_address == OTHER_PROXY_ADDR
        assert events == [OTHER_PROXY_ADDR]
    await coord.async_stop()


async def test_listeners_fire_only_on_an_availability_transition(hass) -> None:
    """Entities are told when the mesh comes back, not on every connect.

    They cannot poll for it — the light platform reads availability straight
    off the coordinator — and re-reading the lamp on every successful command
    would churn its single proxy slot for nothing.
    """
    entry = _make_entry(hass)
    fake = FakeController()
    events: list[bool] = []

    with _patch_transport(fake) as client:
        coord = MeshCoordinator(hass, entry)
        coord.async_add_listener(lambda: events.append(coord.available))

        await coord.async_start()  # first successful connect: unavailable -> available
        assert events == [True]

        await coord.async_set_onoff(UNICAST, True)  # still available, no event
        assert events == [True]

        # Now make every connect fail until the threshold flips us to stale.
        client.is_connected = False
        with patch.object(coordinator_mod, "find_proxy_address", return_value=None):
            for _ in range(UNREACHABLE_THRESHOLD):
                await coord.async_set_onoff(UNICAST, True)

        assert events == [True, False]
    await coord.async_stop()


async def test_removing_a_listener_stops_the_notifications(hass) -> None:
    entry = _make_entry(hass)
    events: list[bool] = []
    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)
        remove = coord.async_add_listener(lambda: events.append(coord.available))
        remove()
        await coord.async_start()
        assert events == []
    await coord.async_stop()


class _Beacon:
    """Stand-in for btmesh.beacon.SecureNetworkBeacon."""

    def __init__(self, iv_index: int, iv_update: bool = False) -> None:
        self.iv_index = iv_index
        self.iv_update = iv_update


async def test_iv_index_is_seeded_from_the_store(hass) -> None:
    """The persisted IV Index wins over the one frozen in the .connect export."""
    entry = _make_entry(hass)
    store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.seq")
    await store.async_save({"seq": 0x100, "iv_index": 7})

    seen: list[int] = []

    def ctor(network, bearer, *, src_addr, seq, tid, iv_index, app_key):
        seen.append(iv_index)
        return FakeController(seq=seq, tid=tid)

    with _patch_transport(None, ctor_side_effect=ctor):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        assert seen[0] == 7
    await coord.async_stop()


async def test_a_new_iv_index_is_adopted_persisted_and_restarts_the_seq(hass) -> None:
    """An IV Update the export knows nothing about must not silence us.

    Our IV Index going stale is fatal in silence: every PDU we send is dropped
    by the mesh and every PDU we receive fails the IVI check. The subnet
    announces the truth in its Secure Network Beacon, so adopt it — and restart
    the SEQ cursor, which is only unique per IV Index.
    """
    entry = _make_entry(hass)
    fake = FakeController(seq=0x500)
    fake.beacon = _Beacon(iv_index=9)
    with _patch_transport(fake) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)

        stored = await coord._store.async_load()
        assert stored["iv_index"] == 9
        assert stored["seq"] == 0  # a fresh IV Index restarts the SEQ space
        # The live link still encrypts with the old index, so it is dropped and
        # the next command reconnects on the new one.
        assert coord._controller is None
        assert client.disconnect.await_count >= 1
    await coord.async_stop()


async def test_a_matching_beacon_changes_nothing(hass) -> None:
    """The normal case: the beacon confirms what we already use."""
    entry = _make_entry(hass)
    fake = FakeController(seq=0x500)
    fake.beacon = _Beacon(iv_index=0)  # the fixture network's IV Index
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)

        stored = await coord._store.async_load()
        assert stored["seq"] == fake.seq  # untouched
        assert coord._controller is fake  # link kept
    await coord.async_stop()


async def test_the_authenticated_beacon_is_kept_for_diagnostics(hass) -> None:
    """Whether the subnet beacons, and whether it authenticates, is the fastest
    way to tell a key mismatch from a silent node — so surface it."""
    entry = _make_entry(hass)
    fake = FakeController()
    fake.beacon = _Beacon(iv_index=0)
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        assert coord.beacon is None  # nothing seen yet
        await coord.async_set_onoff(UNICAST, True)
        assert coord.beacon is not None
        assert coord.beacon.iv_index == 0
    await coord.async_stop()


async def test_seq_is_written_with_a_delay_not_on_every_command(hass) -> None:
    """One flash write per button press is not acceptable on an SD card.

    Home Assistant debounces Store writes for exactly this, and flushes them on
    shutdown. Startup is the one write that is not debounced: it puts the
    margin on disk before anything is sent.
    """
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await _wait_for(lambda: coord._controller is fake)
        await coord._flush_state()  # the disk is level with the cursor
        with patch.object(
            coord._store, "async_delay_save"
        ) as delayed, patch.object(coord._store, "async_save") as immediate:
            await coord.async_set_onoff(UNICAST, True)
            delayed.assert_called_once()
            assert delayed.call_args.args[1] == coordinator_mod.SEQ_SAVE_DELAY
            assert not immediate.called
    await coord.async_stop()


async def test_a_burst_cannot_outrun_the_safety_margin(hass) -> None:
    """The debounce pushes the write back on every call, so it bounds nothing.

    Forty GETs less than ten seconds apart (eight CTL lamps re-read after a
    reconnect) used to write nothing until they were over; a crash in there
    restarted below numbers already spent. Half a margin ahead of the disk, the
    write happens now.
    """
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await _wait_for(lambda: coord._controller is fake)
        await coord._flush_state()  # the disk is level with the cursor

        # Not ``async_load``: it answers with the write still pending, so it
        # cannot tell a cursor that is on disk from one that is merely queued.
        delays: list[float] = []
        queue_write = coord._store.async_delay_save

        def spy(data_func, delay=0):
            delays.append(delay)
            queue_write(data_func, delay)

        half = SEQ_SAFETY_MARGIN // 2
        with patch.object(coord._store, "async_delay_save", side_effect=spy):
            for _ in range(half):
                await coord.async_set_onoff(UNICAST, True)

        # One SEQ per command here: debounced until the cursor is half a margin
        # ahead of the disk, and written at once from there.
        assert delays == [coordinator_mod.SEQ_SAVE_DELAY] * (half - 1) + [0]
    await coord.async_stop()


async def test_the_margin_is_on_disk_before_anything_is_sent(hass) -> None:
    """Until the first write the file held the OLD cursor.

    A crash in that window made the next start land on the same value again
    and reuse whatever had gone out in between.
    """
    entry = _make_entry(hass)
    store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.unique_id.lower()}.seq")
    await store.async_save({"seq": 1000, "iv_index": 0})
    with _patch_transport(FakeController(), address=None):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()

        assert (await coord._store.async_load())["seq"] == 1000 + SEQ_SAFETY_MARGIN
    await coord.async_stop()


async def test_the_cursor_survives_removing_and_re_adding_the_integration(
    hass,
) -> None:
    """The nodes do not forget the SEQ they accepted when HA forgets the entry.

    Keyed on the entry id, a re-added integration restarted at 0 and every
    command was dropped as a replay until the cursor had climbed back.
    """
    first = _make_entry(hass)
    with _patch_transport(FakeController(seq=5000)):
        coord = MeshCoordinator(hass, first)
        await coord.async_start()
        await _wait_for(lambda: coord._controller is not None)
        await coord.async_stop()
    await hass.config_entries.async_remove(first.entry_id)

    again = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECT_JSON: FIXTURE.read_text(encoding="utf-8")},
        unique_id=first.unique_id,
    )
    again.add_to_hass(hass)
    assert again.entry_id != first.entry_id
    with _patch_transport(FakeController(), address=None):
        coord = MeshCoordinator(hass, again)
        await coord.async_start()

        assert coord.seq >= 5000 + SEQ_SAFETY_MARGIN
    await coord.async_stop()


async def test_a_cursor_kept_under_the_entry_id_is_moved_not_lost(hass) -> None:
    """Up to v0.9.0 the file was keyed on the entry id."""
    entry = _make_entry(hass)
    legacy = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.seq")
    await legacy.async_save({"seq": 700, "iv_index": 3})
    with _patch_transport(FakeController(), address=None):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()

        assert coord.seq == 700 + SEQ_SAFETY_MARGIN
        assert coord.iv_index == 3
        assert (await coord._store.async_load())["seq"] == 700 + SEQ_SAFETY_MARGIN
        assert await legacy.async_load() is None
    await coord.async_stop()


async def test_an_iv_index_behind_ours_is_ignored(hass, caplog) -> None:
    """An IV Index only grows; a lagging node must not drag us back.

    Adopting it restarted the SEQ cursor at 0 under an index the mesh had left,
    and again at 0 under the current one at the next healthy connection, this
    time reusing numbers already spent under it.
    """
    entry = _make_entry(hass)
    store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.unique_id.lower()}.seq")
    await store.async_save({"seq": 100, "iv_index": 5})
    fake = FakeController()
    fake.beacon = type("Beacon", (), {"iv_index": 4, "iv_update": False})()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        await coord.async_set_onoff(UNICAST, True)

        assert coord.iv_index == 5
        assert coord.seq == fake.seq  # not restarted
        assert coord._controller is fake  # and the link was not dropped for it
    await coord.async_stop()

    warnings = [r for r in caplog.records if "ignoring IV Index" in r.getMessage()]
    assert len(warnings) == 1


async def test_stop_flushes_the_cursor_immediately(hass) -> None:
    """Debouncing must not lose the cursor when the entry is unloaded."""
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        await coord.async_stop()

    stored = await coord._store.async_load()
    assert stored["seq"] == fake.seq


async def test_setup_does_not_block_on_the_first_connect(hass) -> None:
    """A cold proxy must not hold up Home Assistant's startup.

    async_start awaited a full connect — up to CONNECT_TIMEOUT plus bleak's
    retries — inside async_setup_entry, well past the 10s mark where Home
    Assistant starts warning that an integration is slow to set up, delaying
    everything queued behind it.
    """
    entry = _make_entry(hass)
    fake = FakeController()

    slow_connect = AsyncMock()

    async def _slow(*args, **kwargs):
        await asyncio.sleep(0.4)
        return MagicMock(), MagicMock()

    slow_connect.side_effect = _slow

    with (
        _patch_transport(fake),
        patch.object(coordinator_mod, "async_connect_bearer", new=slow_connect),
    ):
        coord = MeshCoordinator(hass, entry)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await coord.async_start()
        elapsed = loop.time() - started

        assert elapsed < 0.2, f"async_start blocked for {elapsed:.2f}s"

        # Background tasks are deliberately NOT awaited by async_block_till_done
        # — that is exactly what makes them background — so wait on the outcome.
        for _ in range(200):
            if coord.available:
                break
            await asyncio.sleep(0.01)
        assert coord.available is True  # the probe landed on its own
    await coord.async_stop()


async def test_a_matching_proxy_advert_triggers_a_reconnect(hass) -> None:
    """Recovery should not wait out the retry tick when the proxy reappears.

    mesh_transport.async_register_proxy_callback has existed and been tested
    since the first release without ever being called.
    """
    entry = _make_entry(hass)
    fake = FakeController()
    callbacks: list = []

    def register(hass_, net_key, on_found):
        callbacks.append(on_found)
        return lambda: None

    with (
        _patch_transport(fake),
        patch.object(
            coordinator_mod, "async_register_proxy_callback", side_effect=register
        ),
    ):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await hass.async_block_till_done()
        assert callbacks, "no push-discovery callback registered"

        # Lose the link and know it, then have the proxy re-appear. Both halves
        # matter: with keep-alive 0 the startup probe now HOLDS the link, and a
        # held link is itself proof of reachability the probe will not repeat.
        async with coord._lock:
            await coord._teardown()
        coord._available = False
        callbacks[0](PROXY_ADDR)
        await hass.async_block_till_done()
        assert coord.available is True
    await coord.async_stop()


async def test_no_proxy_stays_unavailable_and_raises_issue(hass) -> None:
    """No proxy → unavailable (no raise); a repair appears past the threshold."""
    entry = _make_entry(hass)
    with (
        patch.object(coordinator_mod, "find_proxy_address", return_value=None),
        patch.object(
            coordinator_mod,
            "async_connect_bearer",
            new=AsyncMock(return_value=(MagicMock(), MagicMock())),
        ),
        patch.object(coordinator_mod, "MeshController", return_value=FakeController()),
        patch.object(coordinator_mod, "discovered_proxies", return_value=[]),
    ):
        coord = MeshCoordinator(hass, entry)
        # async_start fires one probe (miss #1); drive commands up to threshold.
        await coord.async_start()
        for _ in range(UNREACHABLE_THRESHOLD - 1):
            assert await coord.async_set_onoff(UNICAST, True) is None

        assert coord.available is False  # did not raise to the caller
        issue = ir.async_get(hass).async_get_issue(
            DOMAIN, f"proxy_unreachable_{entry.entry_id}"
        )
        assert issue is not None
        assert issue.translation_key == "proxy_unreachable"
    await coord.async_stop()


async def test_seq_margin_applied_once_not_per_command(hass) -> None:
    """Seed = stored + margin on the first command; the next reuses the advanced
    seq WITHOUT re-adding the margin (the historical per-command inflation bug)."""
    entry = _make_entry(hass)
    store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.seq")
    await store.async_save({"seq": 0x5000})

    ctor_seqs: list[int] = []

    def ctor(network, bearer, *, src_addr, seq, tid, iv_index, app_key):
        ctor_seqs.append(seq)
        assert src_addr == coordinator_mod.SRC_ADDR
        return FakeController(seq=seq, tid=tid)

    with _patch_transport(None, ctor_side_effect=ctor) as client:
        coord = MeshCoordinator(hass, entry)
        # async_start awaits one probe (a pure connect — sends no command, so it
        # does not advance seq), so the first controller is built at the seeded
        # cursor and the seed is NOT consumed by the probe.
        await coord.async_start()

        await coord.async_set_onoff(UNICAST, True)  # first real command (+1)
        # Force the second command to RECONNECT rather than reuse the held link,
        # so we can assert a fresh controller seeds from the ADVANCED cursor (the
        # margin is never re-added on reconnect).
        client.is_connected = False
        await coord.async_set_onoff(UNICAST, True)  # second real command

    seeded = 0x5000 + SEQ_SAFETY_MARGIN
    # Three controllers were built: the startup probe, the first command, and —
    # after the forced reconnect — the second. The probe sends no command so it
    # does not advance seq, so the first *command* still sees the seeded cursor;
    # the reconnecting second sees it advanced by exactly 1 (margin applied once,
    # never re-added on reconnect).
    assert ctor_seqs[-2] == seeded  # first command: stored + margin (once)
    assert ctor_seqs[-1] == seeded + 1  # second: advanced by 1, margin NOT re-added
    await coord.async_stop()


async def test_stop_cancels_periodic_probe(hass) -> None:
    """async_stop cancels the periodic availability probe and goes unavailable."""
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        assert coord.available is True
        assert coord._probe_unsub is not None

        await coord.async_stop()

    assert coord.available is False
    assert coord._probe_unsub is None


# ------------------------------- source address / application key resolution

_APP_KEY_0 = "63964771734fbd76e3b40519d1d94a48"
_APP_KEY_1 = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"


def _doc(nodes, app_keys=None):
    """A minimal connect document (the fixture, reshaped for one assertion)."""
    return {
        "meshName": "T",
        "meshUUID": "0F0E0D0C-0B0A-0908-0706-050403020100",
        "netKeys": [{"key": "7dd7364cd842ad18c17c2b820c84c3d6", "index": 0}],
        "appKeys": app_keys or [{"key": _APP_KEY_0, "index": 0}],
        "nodes": nodes,
    }


def _lamp(unicast, *, bind=(0,), elements=1):
    return {
        "UUID": f"n{unicast}",
        "unicastAddress": f"{unicast:04X}",
        "deviceKey": "9d6dd0e96eb25dc19a40ed9914f8f03f",
        "cid": "07E9",
        "elements": [
            {
                "index": index,
                "models": [{"modelId": "1300", "bind": list(bind)}],
            }
            for index in range(elements)
        ],
    }


def _entry_for(hass, doc) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECT_JSON: json.dumps(doc)},
        unique_id="0F0E0D0C-0B0A-0908-0706-050403020100",
    )
    entry.add_to_hass(hass)
    return entry


async def test_source_address_defaults_to_7fff_when_nothing_owns_it(hass) -> None:
    entry = _entry_for(hass, _doc([_lamp(0x000C)]))
    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)

    assert coord.src_addr == 0x7FFF


async def test_source_address_steps_off_an_address_the_export_owns(hass) -> None:
    """Sharing a unicast with a real node mutes us for good.

    That node's peers hold a replay-protection entry for the address; our
    sequence cursor starts far below whatever it reached, so every message we
    send is discarded as a replay — no error, no Status, no physical effect,
    and re-importing the export changes nothing.
    """
    # Two elements at 0x7FFE → the node owns 0x7FFE and 0x7FFF.
    entry = _entry_for(hass, _doc([_lamp(0x7FFE, elements=2)]))
    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)

    assert coord.src_addr == 0x7FFD


async def test_app_key_follows_what_the_driven_models_bind(hass) -> None:
    """Encrypting under a key the models never bound is silently fatal."""
    entry = _entry_for(
        hass,
        _doc(
            [_lamp(0x000C, bind=(4,))],
            app_keys=[
                {"key": _APP_KEY_0, "index": 0},
                {"key": _APP_KEY_1, "index": 4},
            ],
        ),
    )
    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)

    assert coord.app_key_index == 4


async def test_the_resolved_key_and_address_reach_the_controller(hass) -> None:
    """Resolving them is worthless if the controller is built with the others."""
    entry = _entry_for(
        hass,
        _doc(
            [_lamp(0x7FFF, bind=(4,))],
            app_keys=[
                {"key": _APP_KEY_0, "index": 0},
                {"key": _APP_KEY_1, "index": 4},
            ],
        ),
    )
    fake = FakeController()
    with _patch_transport(fake):
        with patch.object(
            coordinator_mod, "MeshController", return_value=fake
        ) as ctor:
            coord = MeshCoordinator(hass, entry)
            await coord.async_start()
            kwargs = ctor.call_args.kwargs
            await coord.async_stop()

    assert kwargs["src_addr"] == 0x7FFE
    assert kwargs["app_key"] == bytes.fromhex(_APP_KEY_1)


async def test_a_silent_subnet_is_reported_once(hass, caplog) -> None:
    """No beacon means the IV Index is a guess, and a wrong guess is invisible.

    The export carries no IV Index at all, so 0 is an assumption; the subnet's
    Secure Network Beacon is the only thing that can confirm or correct it. A
    node that never beacons leaves us encrypting with an index the mesh may
    have moved past, discarding everything we send — worth saying once.
    """
    entry = _make_entry(hass)
    fake = FakeController()  # .beacon stays None
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        with caplog.at_level("WARNING"):
            await coord.async_set_onoff(UNICAST, True)
            await coord.async_set_onoff(UNICAST, False)
        await coord.async_stop()

    assert coord.beacon is None
    assert caplog.text.count("no Secure Network Beacon") == 1


async def test_composition_probe_reaches_the_controller(hass) -> None:
    """The device-keyed probe is what tells "never arrived" from "ignored"."""
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()

        result = await coord.async_get_composition(UNICAST)

        assert result == "composition-sentinel"
        assert ("get_composition", UNICAST) in fake.calls
        await coord.async_stop()


async def test_a_configured_source_address_overrides_the_derived_one(hass) -> None:
    """The last hypothesis an export cannot rule out needs a way to be tested.

    An export lists no provisioner node, so the address the vendor app gave
    itself is invisible. If that address is ours, every message we send is
    dropped as a replay before any model sees it, and nothing anywhere says so.
    Moving off it is the only way to find out.
    """
    entry = _entry_for(hass, _doc([_lamp(0x000C)]))
    hass.config_entries.async_update_entry(entry, options={CONF_SRC_ADDR: 0x0030})
    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)

    assert coord.src_addr == 0x0030


async def test_a_configured_address_a_node_already_owns_is_refused(hass) -> None:
    """Deliberate or not, that address is unusable — fall back rather than mute."""
    entry = _entry_for(hass, _doc([_lamp(0x000C, elements=2)]))
    hass.config_entries.async_update_entry(entry, options={CONF_SRC_ADDR: 0x000D})
    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)

    assert coord.src_addr == 0x7FFF


async def test_a_configured_address_outside_the_unicast_range_is_refused(hass) -> None:
    entry = _entry_for(hass, _doc([_lamp(0x000C)]))
    hass.config_entries.async_update_entry(entry, options={CONF_SRC_ADDR: 0xC000})
    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)

    assert coord.src_addr == 0x7FFF


async def test_no_configured_address_keeps_the_derived_default(hass) -> None:
    entry = _entry_for(hass, _doc([_lamp(0x000C)]))
    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)

    assert coord.src_addr == 0x7FFF


# ---------------------------------------------------------------------------
# keep-alive 0 means "always connected", not "held until it happens to drop"
#
# 2026-09-04, David's network: with the link released, the morning's first
# command paid an 11 s connect through the proxy habluetooth preferred that
# minute (atomesalon at -94 dBm). Holding the link only helps if something
# re-establishes it when it drops, and if the startup probe keeps it.


async def _wait_for(predicate, *, tries: int = 200) -> None:
    """Background tasks are NOT awaited by async_block_till_done; poll instead."""
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.01)


async def test_an_unexpected_drop_reconnects_when_keepalive_is_permanent(hass) -> None:
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        connects_before = coordinator_mod.async_connect_bearer.await_count
        assert coord._controller is fake

        # The proxy drops the link under us: bleak fires the callback we gave it.
        client.set_disconnected_callback.assert_called()
        on_drop = client.set_disconnected_callback.call_args.args[0]
        client.is_connected = False
        on_drop(client)

        await _wait_for(
            lambda: coordinator_mod.async_connect_bearer.await_count > connects_before
        )
        await _wait_for(lambda: coord._controller is not None)
        assert coord._controller is not None  # re-established and HELD
    await coord.async_stop()


async def test_an_unexpected_drop_is_left_alone_when_keepalive_is_timed(hass) -> None:
    """A timed keep-alive exists to hand the slot back: never reconnect unasked."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECT_JSON: FIXTURE.read_text(encoding="utf-8")},
        options={CONF_KEEPALIVE: 30},
        unique_id="0F0E0D0C-0B0A-0908-0706-050403020100",
    )
    entry.add_to_hass(hass)
    fake = FakeController()
    with _patch_transport(fake) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        connects_before = coordinator_mod.async_connect_bearer.await_count

        on_drop = client.set_disconnected_callback.call_args.args[0]
        client.is_connected = False
        on_drop(client)
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()

        assert coordinator_mod.async_connect_bearer.await_count == connects_before
    await coord.async_stop()


async def test_our_own_teardown_never_triggers_a_reconnect(hass) -> None:
    """bleak fires the callback on OUR disconnect too; that is not a drop."""
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        on_drop = client.set_disconnected_callback.call_args.args[0]
        await coord.async_stop()
        connects_before = coordinator_mod.async_connect_bearer.await_count

        client.is_connected = False
        on_drop(client)
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()

        assert coordinator_mod.async_connect_bearer.await_count == connects_before
        assert coord._controller is None


async def test_the_startup_probe_holds_the_link_when_keepalive_is_permanent(hass) -> None:
    """Always-connected starts at startup, not at the first click."""
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await _wait_for(lambda: coord.available)
        assert coord._controller is fake
        client.disconnect.assert_not_awaited()
        await coord.async_stop()


async def test_the_startup_probe_releases_the_link_when_keepalive_is_timed(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECT_JSON: FIXTURE.read_text(encoding="utf-8")},
        options={CONF_KEEPALIVE: 30},
        unique_id="0F0E0D0C-0B0A-0908-0706-050403020100",
    )
    entry.add_to_hass(hass)
    fake = FakeController()
    with _patch_transport(fake) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await _wait_for(lambda: coord.available)
        await _wait_for(lambda: client.disconnect.await_count >= 1)
        assert coord._controller is None
        await coord.async_stop()


@pytest.mark.parametrize("state", ["stopping", "not_running"])
async def test_a_drop_during_shutdown_is_not_reconnected(hass, state) -> None:
    """Home Assistant tears the BLE links down before unloading this entry.

    Seen live on 2026-09-04 07:53: the link dropped as the proxies went away,
    the watchdog fired before async_stop had set _stopped, and four connect
    attempts failed with "Bluetooth is already shutdown". Harmless, but it is
    work and log noise on every shutdown for a link nobody wants back.

    Both states matter. The first guard tested ``hass.is_stopping`` and passed
    here, then fired again live at 08:43: the ESPHome API links are closed in
    the CLOSE stage, after the final writes, when the core state is already
    ``not_running`` — which ``is_stopping`` does not cover.
    """
    from homeassistant.core import CoreState

    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        on_drop = client.set_disconnected_callback.call_args.args[0]
        connects_before = coordinator_mod.async_connect_bearer.await_count

        hass.set_state(getattr(CoreState, state))
        try:
            client.is_connected = False
            on_drop(client)
            await asyncio.sleep(0.05)
            await hass.async_block_till_done()
        finally:
            hass.set_state(CoreState.running)

        assert coordinator_mod.async_connect_bearer.await_count == connects_before
        await coord.async_stop()


# ---------------------------------------------------------------------------
# A permanent link that is lost must be re-established even when the first
# attempt misses — availability hysteresis is for probes, not for recovery.
#
# 2026-09-04 09:50:20, David's network: the held link (atomesalon, -94 dBm)
# dropped, the watchdog fired, and its one reconnect attempt found no 0x1828
# advert yet ("adverts HA sees: none") — the node had just stopped being
# connected and its cached advert had expired hours ago. One miss does not
# flip _available (threshold 3), and both recovery paths — the periodic probe
# and push discovery — only act while unavailable. Nobody reconnected for ten
# hours; the 19:43 click paid the connect the option exists to avoid.


async def _drop_and_miss_once(hass, coord, client):
    """Lose the held link with the reconnect attempt finding no proxy."""
    on_drop = client.set_disconnected_callback.call_args.args[0]
    with patch.object(coordinator_mod, "find_proxy_address", return_value=None):
        client.is_connected = False
        on_drop(client)
        await _wait_for(lambda: coord._controller is None)
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()
    # The trap this reproduces: one miss, still "available", no held link.
    assert coord._controller is None
    assert coord.available is True


async def test_a_lost_permanent_link_is_retried_on_the_next_advert(hass) -> None:
    entry = _make_entry(hass)
    fake = FakeController()
    callbacks: list = []

    def register(hass_, net_key, on_found):
        callbacks.append(on_found)
        return lambda: None

    with (
        _patch_transport(fake) as client,
        patch.object(
            coordinator_mod, "async_register_proxy_callback", side_effect=register
        ),
    ):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        await _drop_and_miss_once(hass, coord, client)
        connects_before = coordinator_mod.async_connect_bearer.await_count

        callbacks[0](PROXY_ADDR)  # the node advertises again

        await _wait_for(lambda: coord._controller is not None)
        assert coord._controller is not None
        assert coordinator_mod.async_connect_bearer.await_count == connects_before + 1
    await coord.async_stop()


async def test_a_lost_permanent_link_is_retried_by_the_periodic_probe(hass) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake) as client:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        await _drop_and_miss_once(hass, coord, client)
        connects_before = coordinator_mod.async_connect_bearer.await_count

        # The probe armed while "available" fires on the slow interval; it must
        # act on the missing link rather than trust the availability flag.
        async_fire_time_changed(
            hass, dt_util.utcnow() + coordinator_mod.PROBE_INTERVAL_AVAILABLE
            + timedelta(seconds=1)
        )
        await hass.async_block_till_done()

        await _wait_for(lambda: coord._controller is not None)
        assert coord._controller is not None
        assert coordinator_mod.async_connect_bearer.await_count == connects_before + 1
    await coord.async_stop()


async def test_a_connect_failure_names_its_type_and_warns_once(hass, caplog) -> None:
    """An empty exception message must not produce an empty reason in the log.

    ``asyncio.timeout`` raises a ``TimeoutError`` whose ``str()`` is the empty
    string, so logging the message alone printed ``mesh connect failed:`` and
    stopped there — the one line meant to explain why the integration went
    unavailable said nothing at all, which is exactly what an unexplained
    2026-09-05 stall left behind. The type is now part of the reason.

    Level matters too: a miss is routine on a single-slot lamp, so the ones
    below ``UNREACHABLE_THRESHOLD`` stay at debug, while the miss that actually
    costs availability warns — once. Probing carries on for as long as we are
    down, and a warning per retry would bury the first one.
    """
    entry = _make_entry(hass)
    # Raised from inside the guarded block, like a real connect/GATT failure.
    with _patch_transport(FakeController(), ctor_side_effect=TimeoutError()):
        coord = MeshCoordinator(hass, entry)
        with caplog.at_level("DEBUG"):
            for _ in range(UNREACHABLE_THRESHOLD + 2):
                assert await coord.async_set_onoff(UNICAST, True) is None
        await coord.async_stop()

    assert coord.available is False
    logged = [
        r for r in caplog.records if r.getMessage().startswith("mesh connect failed:")
    ]
    assert logged, "the failure was not logged at all"
    # No record may stop at the colon: that is the bug this test exists for.
    assert all(r.getMessage() == "mesh connect failed: TimeoutError" for r in logged)

    warned = [r for r in logged if r.levelname == "WARNING"]
    assert len(warned) == 1


# ---------------------------------------------------------------------------
# A node that is hammered never recovers.
#
# 2026-09-10 20:48, David's network: a reload of the entry dropped the held
# link, and every path that reconnects — push discovery on each 0x1828 advert,
# the 15 s probe, the drop watchdog — fired the moment the lock was free, each
# one four GATT connects under bleak-retry-connector. Forty minutes and 61
# failed connects later (BlueSight: ``kind: storm``) the node still refused
# everyone, the vendor app included. Disabling the integration for 130 s and
# enabling it again connected in 8 s. The node was never wedged: it never had a
# quiet moment. The BRC1H pairing storm in daikin_madoka is the same mechanism,
# and the cure is the same: back off, exponentially, on consecutive failures.


async def _advertise(coord, callbacks) -> None:
    """Fire one 0x1828 advert and let whatever probe it starts run to the end."""
    callbacks[0](PROXY_ADDR)
    await asyncio.sleep(0)
    await _wait_for(lambda: not coord._lock.locked())
    await asyncio.sleep(0.01)


@contextlib.contextmanager
def _fake_clock(start: float = 1000.0):
    """Drive the coordinator's monotonic clock by hand."""
    clock = {"now": start}
    with patch.object(
        coordinator_mod, "monotonic", side_effect=lambda: clock["now"]
    ):
        yield clock


def _register_into(callbacks: list):
    def register(hass_, net_key, on_found):
        callbacks.append(on_found)
        return lambda: None

    return register


async def test_adverts_do_not_reconnect_faster_than_the_backoff(hass) -> None:
    """Adverts arrive several times a second; the backoff must gate them all."""
    entry = _make_entry(hass)
    callbacks: list = []
    base = coordinator_mod.CONNECT_BACKOFF_BASE.total_seconds()
    with (
        _patch_transport(FakeController(), ctor_side_effect=TimeoutError()),
        patch.object(
            coordinator_mod,
            "async_register_proxy_callback",
            side_effect=_register_into(callbacks),
        ),
        _fake_clock() as clock,
    ):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        connects = coordinator_mod.async_connect_bearer
        await _wait_for(lambda: connects.await_count == 1)
        await _wait_for(lambda: not coord._lock.locked())

        # The startup probe failed once. Not one advert may start a connect
        # inside the first window (the old fixed retry interval).
        for _ in range(10):
            await _advertise(coord, callbacks)
        assert connects.await_count == 1

        clock["now"] += base
        await _advertise(coord, callbacks)
        assert connects.await_count == 2

        # That one failed too, so the window doubled: the same delay again
        # buys nothing, twice the delay buys one attempt.
        clock["now"] += base
        await _advertise(coord, callbacks)
        assert connects.await_count == 2
        clock["now"] += base
        await _advertise(coord, callbacks)
        assert connects.await_count == 3
    await coord.async_stop()


async def test_the_periodic_probe_waits_out_the_backoff(hass) -> None:
    """The 15 s retry tick must not undercut a backoff that has outgrown it."""
    entry = _make_entry(hass)
    delays: list[float] = []
    real_call_later = coordinator_mod.async_call_later

    def call_later(hass_, delay, action):
        delays.append(delay)
        return real_call_later(hass_, delay, action)

    with (
        _patch_transport(FakeController(), ctor_side_effect=TimeoutError()),
        patch.object(coordinator_mod, "async_call_later", side_effect=call_later),
        _fake_clock() as clock,
    ):
        coord = MeshCoordinator(hass, entry)
        connects = coordinator_mod.async_connect_bearer
        for _ in range(3):
            clock["now"] += 600  # each wait spent, so each probe attempts
            await coord._async_probe()
        assert connects.await_count == 3

        coord._schedule_probe()
        assert delays[-1] == 60.0  # 15 -> 30 -> 60 after three failures
        coord._cancel_probe()

        # A tick that lands inside the window (armed before the last failure
        # widened it) attempts nothing and re-arms for the remainder.
        clock["now"] += 40
        await coord._probe_callback(None)
        assert connects.await_count == 3
        assert delays[-1] == 20.0
        coord._cancel_probe()

        # Past the window the tick attempts again.
        clock["now"] += 20
        await coord._probe_callback(None)
        assert connects.await_count == 4
    await coord.async_stop()


async def test_the_backoff_is_capped_and_each_step_is_logged(hass, caplog) -> None:
    """The log must tell the climb, and the climb must stop at the cap."""
    entry = _make_entry(hass)
    with (
        _patch_transport(FakeController(), ctor_side_effect=TimeoutError()),
        _fake_clock() as clock,
        caplog.at_level("DEBUG"),
    ):
        coord = MeshCoordinator(hass, entry)
        for _ in range(7):
            await coord._async_probe()
            clock["now"] += 600  # past any window, so every probe attempts
        await coord.async_stop()

    steps = [
        r for r in caplog.records if r.getMessage().startswith("mesh proxy backoff")
    ]
    assert [r.levelname for r in steps] == ["INFO"] * 6 + ["DEBUG"]
    assert [r.args[0] for r in steps] == [15, 30, 60, 120, 240, 300, 300]


async def test_automatic_reconnects_always_use_one_attempt(hass) -> None:
    """Every automatic try spends one GATT attempt, backing off or not.

    bleak-retry-connector's own budget already tries several times inside ONE
    call; for the background recovery loop that is pressure of its own -- see
    ha-bluetooth-mesh#31, where four such attempts landed inside one second and
    were read as a storm. A command keeps the four outside a backoff (see the
    companion test below); the automatic loop never gets them.
    """
    entry = _make_entry(hass)
    callbacks: list = []
    fake = FakeController()
    base = coordinator_mod.CONNECT_BACKOFF_BASE.total_seconds()
    with (
        _patch_transport(
            fake, ctor_side_effect=[TimeoutError(), TimeoutError(), fake, fake]
        ),
        patch.object(
            coordinator_mod,
            "async_register_proxy_callback",
            side_effect=_register_into(callbacks),
        ),
        _fake_clock() as clock,
    ):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        connects = coordinator_mod.async_connect_bearer
        await _wait_for(lambda: connects.await_count == 1)
        await _wait_for(lambda: not coord._lock.locked())

        clock["now"] += base
        await _advertise(coord, callbacks)
        clock["now"] += 2 * base
        await _advertise(coord, callbacks)
        assert coord._controller is fake
        assert coord.available is True

        # The link is lost again; no failure has happened since the success,
        # so the very next advert reconnects at once -- still automatic, so
        # still one attempt.
        async with coord._lock:
            await coord._teardown()
        await _advertise(coord, callbacks)
        assert connects.await_count == 4
        assert coord._controller is fake

        attempts = [c.kwargs.get("max_attempts") for c in connects.await_args_list]
        assert attempts == [1, 1, 1, 1]
    await coord.async_stop()


async def test_a_command_gets_the_full_budget_except_while_backing_off(hass) -> None:
    """Four for a command, one once the node is being left alone.

    The backoff rule is the 2026-09-10 one and covers every caller: a command
    is never gated by ``_may_attempt()``, so while the background loop is
    backing off a burst of them (a scene over six lamps, the lights' own state
    reads) would otherwise be the storm again, four attempts at a time.
    """
    entry = _make_entry(hass)
    fake = FakeController()
    with (
        _patch_transport(fake, ctor_side_effect=[TimeoutError(), TimeoutError(), fake]),
        _fake_clock(),
    ):
        coord = MeshCoordinator(hass, entry)
        connects = coordinator_mod.async_connect_bearer

        assert await coord.async_set_onoff(UNICAST, True) is None  # no backoff yet
        assert coord._backoff > 0
        assert await coord.async_set_onoff(UNICAST, True) is None  # backing off
        assert await coord.async_set_onoff(UNICAST, True) is True

        attempts = [c.kwargs.get("max_attempts") for c in connects.await_args_list]
        assert attempts == [coordinator_mod.CONNECT_ATTEMPTS, 1, 1]
    await coord.async_stop()


async def test_the_reconnect_after_a_drop_is_one_attempt_on_the_old_advert(
    hass,
) -> None:
    """The drop watchdog is automatic, and must not ask for a fresh advert.

    A node is silent while its slot is held, so at the drop the newest advert
    is as old as the link was long. Reading that as silence made this reconnect
    miss whenever the link had lasted over 30 s, and lost the 2026-09-04 fix.
    It is also the path that charged four failures to one proxy on 2026-09-12
    (ha-bluetooth-mesh#31), which no earlier test looked at.
    """
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake) as client, _fake_clock() as clock:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        connects = coordinator_mod.async_connect_bearer
        find = coordinator_mod.find_proxy_address
        await _wait_for(lambda: coord._controller is fake)
        # The very first connect has no link of ours behind it.
        assert find.call_args.kwargs == {
            "max_age": coordinator_mod.PROXY_ADVERT_MAX_AGE
        }

        clock["now"] += 3600  # held for an hour, the node silent all along
        on_drop = client.set_disconnected_callback.call_args.args[0]
        client.is_connected = False
        on_drop(client)
        await _wait_for(lambda: connects.await_count == 2)
        await _wait_for(lambda: not coord._lock.locked())

        assert find.call_args.kwargs == {"max_age": None}
        assert connects.await_args.kwargs["max_attempts"] == 1
    await coord.async_stop()


async def test_silence_means_silence_again_once_the_node_had_time_to_advertise(
    hass,
) -> None:
    """The exemption lasts as long as the rule's own limit, not longer.

    ha-bluetooth-mesh#31: the node was unplugged. One attempt at the drop, one
    more inside the window, and after that a node nobody hears is not dialed.
    """
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake) as client, _fake_clock() as clock:
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        find = coordinator_mod.find_proxy_address
        await _wait_for(lambda: coord._controller is fake)

        async with coord._lock:
            await coord._teardown()  # our link ends now
        client.is_connected = False
        clock["now"] += coordinator_mod.PROXY_ADVERT_MAX_AGE - 1
        await coord._async_probe()
        assert find.call_args.kwargs == {"max_age": None}

        async with coord._lock:
            await coord._teardown()
        clock["now"] += coordinator_mod.PROXY_ADVERT_MAX_AGE + 1
        await coord._async_probe()
        assert find.call_args.kwargs == {
            "max_age": coordinator_mod.PROXY_ADVERT_MAX_AGE
        }
    await coord.async_stop()


async def test_a_probe_queued_behind_a_failing_connect_waits_its_turn(hass) -> None:
    """The gate must be checked once the lock is held, not only before.

    Seen live on 2026-09-12 at 07:03:15, the first run of the backoff on
    hardware: the lamp was unplugged, the drop watchdog's reconnect was still
    in flight, and the probe tick fired. It passed the gate — no failure had
    been recorded yet — then queued on the lock, and connected the second the
    failing reconnect released it: one attempt inside the wait that failure
    had just imposed, exactly what the gate exists to prevent.
    """
    entry = _make_entry(hass)
    release = asyncio.Event()
    connects = 0

    async def slow_failing_connect(hass_, address, **kwargs):
        nonlocal connects
        connects += 1
        await release.wait()
        raise TimeoutError()

    with (
        _patch_transport(FakeController()),
        patch.object(coordinator_mod, "async_connect_bearer", new=slow_failing_connect),
        _fake_clock(),
    ):
        coord = MeshCoordinator(hass, entry)
        first = hass.async_create_task(coord._async_probe())
        await asyncio.sleep(0)
        assert coord._lock.locked()

        # The tick fires while the first attempt is still in flight.
        queued = hass.async_create_task(coord._probe_callback(None))
        await asyncio.sleep(0)

        release.set()
        await first
        await queued
        assert connects == 1
    await coord.async_stop()


async def test_a_missing_proxy_warns_once_not_on_every_probe(hass, caplog) -> None:
    """An unplugged lamp is not news every fifteen seconds.

    Probing carries on for as long as the link is down, and this line warned on
    every miss: 49 WARNING lines in twelve minutes on 2026-09-12, between 07:41
    and 07:53, while v0.7.0 was being validated with the lamp unplugged. Only
    the miss that crosses ``UNREACHABLE_THRESHOLD`` — the one that takes the
    integration unavailable — warns, exactly like the connect failure logged
    beside it; the rest stay at debug, where the advert diagnostic is still
    there for whoever turns the logger up.
    """
    entry = _make_entry(hass)
    with _patch_transport(FakeController(), address=None):
        coord = MeshCoordinator(hass, entry)
        with caplog.at_level("DEBUG"):
            for _ in range(UNREACHABLE_THRESHOLD + 2):
                assert await coord.async_set_onoff(UNICAST, True) is None
        await coord.async_stop()

    assert coord.available is False
    logged = [
        r
        for r in caplog.records
        if r.getMessage().startswith("no connectable mesh proxy")
    ]
    # Every miss is still logged — only the level changes.
    assert len(logged) == UNREACHABLE_THRESHOLD + 2
    warned = [r for r in logged if r.levelname == "WARNING"]
    assert len(warned) == 1


async def test_a_proxy_that_comes_back_says_how_many_misses_it_took(
    hass, caplog
) -> None:
    """The one warning an outage leaves needs an end as well as a beginning.

    With the misses themselves down at debug, nothing in a default log said the
    proxy had returned — the outage read as open forever. Recovery logs one INFO
    line naming the count, and only when the misses had actually cost
    availability: a transient miss on a busy single-slot lamp is not worth a
    line in either direction.
    """
    entry = _make_entry(hass)
    with _patch_transport(FakeController()):
        coord = MeshCoordinator(hass, entry)
        with patch.object(coordinator_mod, "find_proxy_address", return_value=None):
            for _ in range(UNREACHABLE_THRESHOLD):
                assert await coord.async_set_onoff(UNICAST, True) is None
        assert coord.available is False

        with caplog.at_level("INFO"):
            await coord.async_set_onoff(UNICAST, True)
        # Before the stop: `async_stop` clears availability on its way out.
        assert coord.available is True
        await coord.async_stop()

    assert [
        r.getMessage() for r in caplog.records if "reachable again" in r.getMessage()
    ] == [f"mesh proxy reachable again after {UNREACHABLE_THRESHOLD} misses"]


async def test_a_stopped_coordinator_never_connects_again(hass) -> None:
    """A command still queued when the entry unloads must not take the slot.

    It used to: nothing on the connect path looked at ``_stopped``, so the old
    coordinator reconnected, its idle timer refused to arm and its drop handler
    stood down (both on that same flag), and the link was held for good by an
    object nobody would ever stop again, while the entry's next coordinator
    found the node's single slot taken.
    """
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        connects = coordinator_mod.async_connect_bearer
        await _wait_for(lambda: connects.await_count == 1)
        await _wait_for(lambda: not coord._lock.locked())
        await coord.async_stop()

        assert await coord.async_get_onoff(UNICAST) is None

        assert connects.await_count == 1
        assert coord._controller is None
        assert fake.calls == []


class _FilterClaimingController(FakeController):
    """Like the real one: start() spends two SEQ claiming the proxy filter."""

    async def start(self) -> None:
        await super().start()
        self.seq += 2


async def test_the_seq_spent_on_connecting_reaches_the_cursor(hass) -> None:
    """A link that carries no command still used sequence numbers.

    The cursor only came back after a command, so a probe that hands the slot
    back, or a reconnect after a drop, left it where it was and the next
    controller sent its filter setup under the same two numbers.
    """
    entry = _make_entry(hass)
    fake = _FilterClaimingController(seq=0x100)
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await _wait_for(lambda: coord._controller is fake)

        assert coord.seq == 0x102
    await coord.async_stop()


# --------------------------------------------------------------------------
# A proxy wedged on one address (ha-bluetooth-mesh#31, item 3)
#
# Reproduced on 2026-09-08, 2026-09-12 and 2026-09-20: the proxy answers every
# connect with a GATT error in about a second while it hears the node and has a
# slot free, and only restarting that proxy clears it. Nothing here can unwedge
# it, so the repair has to name it.
# --------------------------------------------------------------------------


def _path(source: str = "D0:CF:13:0F:05:5A", *, free_slots: int | None = 2):
    return coordinator_mod.ProxyPath(
        source=source, name=f"proxy-{source[-5:]}", rssi=-72, free_slots=free_slots
    )


@contextlib.contextmanager
def _paths(paths, scanner=None):
    """Patch what the coordinator can learn about the paths to the node."""
    scanners = {p.source: scanner or object() for p in paths}
    with (
        patch.object(coordinator_mod, "connect_paths", return_value=list(paths)),
        patch.object(
            coordinator_mod,
            "scanner_by_source",
            side_effect=lambda hass_, source: scanners.get(source),
        ),
    ):
        yield scanners


async def _refuse(coord, times: int) -> None:
    """Drive `times` instant refusals through the command path."""
    for _ in range(times):
        assert await coord.async_set_onoff(UNICAST, True) is None


async def test_instant_refusals_through_one_proxy_raise_a_repair_naming_it(
    hass,
) -> None:
    entry = _make_entry(hass)
    path = _path()
    with (
        _patch_transport(FakeController(), ctor_side_effect=TimeoutError()),
        _paths([path]),
        _fake_clock(),  # every connect takes 0 s: a refusal, not a timeout
    ):
        coord = MeshCoordinator(hass, entry)
        await _refuse(coord, coordinator_mod.STUCK_PROXY_FAILURES)

        issue = ir.async_get(hass).async_get_issue(
            DOMAIN, f"proxy_stuck_{entry.entry_id}"
        )
        assert issue is not None
        assert issue.translation_key == "proxy_stuck"
        assert issue.translation_placeholders["proxy"] == path.name
        assert issue.translation_placeholders["proxy_address"] == path.source
        # The vaguer repair must not be left on screen beside it.
        assert (
            ir.async_get(hass).async_get_issue(
                DOMAIN, f"proxy_unreachable_{entry.entry_id}"
            )
            is None
        )
    await coord.async_stop()


async def test_a_slow_failure_is_not_a_refusal(hass) -> None:
    """A node that is busy or out of range takes its time; a wedged proxy does not."""
    entry = _make_entry(hass)
    with (
        _patch_transport(FakeController(), ctor_side_effect=TimeoutError()),
        _paths([_path()]),
        _fake_clock() as clock,
    ):
        coord = MeshCoordinator(hass, entry)
        for _ in range(coordinator_mod.STUCK_PROXY_FAILURES):
            # Each connect spends longer than the refusal window.
            coordinator_mod.MeshController.side_effect = lambda *a, **k: (
                clock.__setitem__(
                    "now", clock["now"] + coordinator_mod.STUCK_PROXY_FAST_FAILURE + 1
                ),
                (_ for _ in ()).throw(TimeoutError()),
            )
            assert await coord.async_set_onoff(UNICAST, True) is None

        assert coord._refusals == 0
        assert (
            ir.async_get(hass).async_get_issue(DOMAIN, f"proxy_stuck_{entry.entry_id}")
            is None
        )
    await coord.async_stop()


async def test_a_saturated_proxy_is_not_accused(hass) -> None:
    """No free slot is a reason to refuse, and not the maintainer's to fix."""
    entry = _make_entry(hass)
    with (
        _patch_transport(FakeController(), ctor_side_effect=TimeoutError()),
        _paths([_path(free_slots=0)]),
        _fake_clock(),
    ):
        coord = MeshCoordinator(hass, entry)
        await _refuse(coord, coordinator_mod.STUCK_PROXY_FAILURES)

        assert coord._refusals == 0
        assert (
            ir.async_get(hass).async_get_issue(DOMAIN, f"proxy_stuck_{entry.entry_id}")
            is None
        )
    await coord.async_stop()


async def test_several_paths_means_nobody_is_named(hass) -> None:
    """Home Assistant never says which path it used.

    With two proxies in range the failure cannot be pinned on either, and
    sending someone to restart a healthy proxy is worse than saying nothing.
    """
    entry = _make_entry(hass)
    with (
        _patch_transport(FakeController(), ctor_side_effect=TimeoutError()),
        _paths([_path(), _path("C9:2A:00:00:00:01")]),
        _fake_clock(),
    ):
        coord = MeshCoordinator(hass, entry)
        await _refuse(coord, coordinator_mod.STUCK_PROXY_FAILURES)

        assert coord._refusals == 0
        assert (
            ir.async_get(hass).async_get_issue(DOMAIN, f"proxy_stuck_{entry.entry_id}")
            is None
        )
        # The ordinary outage repair still does its job.
        assert (
            ir.async_get(hass).async_get_issue(
                DOMAIN, f"proxy_unreachable_{entry.entry_id}"
            )
            is not None
        )
    await coord.async_stop()


async def test_restarting_the_proxy_drops_the_wait_its_refusals_imposed(hass) -> None:
    """The lamp was reachable two minutes before the coordinator tried again.

    A restarted proxy registers a NEW scanner object under the same source,
    which is the only signal Home Assistant gives for it.
    """
    entry = _make_entry(hass)
    callbacks: list = []
    path = _path()
    fake = FakeController()
    refusals = coordinator_mod.STUCK_PROXY_FAILURES
    with (
        _patch_transport(
            fake,
            # Every try refuses until the proxy is restarted; then it works.
            ctor_side_effect=[TimeoutError()] * (refusals + 1) + [fake],
        ),
        patch.object(
            coordinator_mod,
            "async_register_proxy_callback",
            side_effect=_register_into(callbacks),
        ),
        _paths([path]) as scanners,
        _fake_clock(),
    ):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()  # the startup probe is the first refusal
        await _wait_for(lambda: not coord._lock.locked())
        await _refuse(coord, refusals)
        assert coord._proxy_is_stuck
        assert coord._backoff > 0
        connects = coordinator_mod.async_connect_bearer
        before = connects.await_count

        # Adverts inside the wait change nothing while the proxy is the same.
        await _advertise(coord, callbacks)
        assert connects.await_count == before

        scanners[path.source] = object()  # the proxy restarted
        await _advertise(coord, callbacks)

        assert connects.await_count == before + 1
        assert coord._controller is fake  # connected, without waiting it out
        assert coord._refusals == 0
        assert coord._backoff == 0.0
    await coord.async_stop()


async def test_a_successful_connect_forgets_the_streak(hass) -> None:
    entry = _make_entry(hass)
    fake = FakeController()
    with (
        _patch_transport(
            fake,
            ctor_side_effect=[TimeoutError()] * coordinator_mod.STUCK_PROXY_FAILURES
            + [fake],
        ),
        _paths([_path()]),
        _fake_clock(),
    ):
        coord = MeshCoordinator(hass, entry)
        await _refuse(coord, coordinator_mod.STUCK_PROXY_FAILURES)
        assert coord._proxy_is_stuck

        assert await coord.async_set_onoff(UNICAST, True) is True

        assert coord._refusals == 0
        assert coord._refused_path is None
        for kind in ("proxy_stuck", "proxy_unreachable"):
            assert (
                ir.async_get(hass).async_get_issue(DOMAIN, f"{kind}_{entry.entry_id}")
                is None
            )
    await coord.async_stop()


async def test_a_group_set_with_no_link_says_it_did_not_leave(hass) -> None:
    entry = _make_entry(hass)
    with _patch_transport(FakeController(), address=None):
        coord = MeshCoordinator(hass, entry)

        assert await coord.async_set_group_onoff(0xC028, True) is False
        assert await coord.async_set_group_lightness(0xC028, 0.5) is False
    await coord.async_stop()


async def test_a_group_set_on_a_dead_pump_says_it_did_not_leave(hass) -> None:
    """A dead TX pump does not raise; only ``failed`` says nothing went out."""
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await _wait_for(lambda: coord._controller is fake)
        fake.failed = True

        assert await coord.async_set_group_onoff(0xC028, True) is False
    await coord.async_stop()


async def test_every_fresh_link_makes_the_lights_re_read(hass) -> None:
    """A new link is when the lamp may have moved without us.

    The slot was free before it (a drop, or a timed keep-alive handing it back
    to the vendor app), so a change made from the app has to be read back. Up
    to 0.10.1 only a return from UNAVAILABLE notified, and with a timed
    keep-alive the app's changes were never shown. A command on the held link
    still notifies nobody: that was the churn the old rule guarded against.
    """
    entry = _make_entry(hass)
    fake = FakeController()
    events: list[bool] = []
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        coord.async_add_listener(lambda: events.append(coord.available))
        await coord.async_start()
        await _wait_for(lambda: coord._controller is fake)
        assert events == [True]  # the first link

        await coord.async_set_onoff(UNICAST, True)  # the held link: no event
        assert events == [True]

        async with coord._lock:
            await coord._teardown()  # the slot is handed back
        await coord.async_set_onoff(UNICAST, True)  # a fresh link

        assert events == [True, True]  # still available, and told so
    await coord.async_stop()


async def test_a_node_that_disappears_takes_the_stuck_repair_with_it(hass) -> None:
    """A wedged proxy HEARS the node; once nothing does, the accusation is over.

    Kept, the streak held proxy_stuck on screen for a lamp that had simply been
    unplugged, and the outage repair, with the advert diagnostic, never came.
    """
    entry = _make_entry(hass)
    with (
        _patch_transport(FakeController(), ctor_side_effect=TimeoutError()),
        _paths([_path()]),
        _fake_clock(),
    ):
        coord = MeshCoordinator(hass, entry)
        await _refuse(coord, coordinator_mod.STUCK_PROXY_FAILURES)
        assert coord._proxy_is_stuck

        with patch.object(coordinator_mod, "find_proxy_address", return_value=None):
            assert await coord.async_set_onoff(UNICAST, True) is None

        assert not coord._proxy_is_stuck
        registry = ir.async_get(hass)
        assert registry.async_get_issue(DOMAIN, f"proxy_stuck_{entry.entry_id}") is None
        assert (
            registry.async_get_issue(DOMAIN, f"proxy_unreachable_{entry.entry_id}")
            is not None
        )
    await coord.async_stop()


async def test_a_proxy_that_vanished_has_not_restarted(hass) -> None:
    """No scanner under the source is a proxy that is gone, not one that is back.

    Read as a restart, a proxy dropping off Wi-Fi wiped the wait and the
    record of its refusals at once, before anything said it would come back
    healthy.
    """
    entry = _make_entry(hass)
    path = _path()
    with (
        _patch_transport(FakeController(), ctor_side_effect=TimeoutError()),
        _paths([path]) as scanners,
        _fake_clock(),
    ):
        coord = MeshCoordinator(hass, entry)
        await _refuse(coord, coordinator_mod.STUCK_PROXY_FAILURES)
        backoff = coord._backoff
        assert backoff > 0

        scanners[path.source] = None  # its API link to Home Assistant dropped
        assert coord._proxy_restarted() is False
        assert coord._proxy_is_stuck
        assert coord._backoff == backoff

        scanners[path.source] = object()  # and it registered again
        assert coord._proxy_restarted() is True
        assert coord._backoff == 0.0
    await coord.async_stop()


async def test_a_failed_move_keeps_the_legacy_cursor(hass) -> None:
    """The old file goes only once the new one is written.

    The other way round, a failed write lost the cursor, and a cursor back at
    0 is every command dropped as a replay until it climbs past the old value.
    """
    entry = _make_entry(hass)
    legacy = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.seq")
    await legacy.async_save({"seq": 700, "iv_index": 3})
    with _patch_transport(FakeController(), address=None):
        coord = MeshCoordinator(hass, entry)
        with patch.object(coord._store, "async_save", side_effect=OSError("full")):
            await coord.async_start()

        assert coord.seq == 700 + SEQ_SAFETY_MARGIN
        assert (await legacy.async_load())["seq"] == 700
    await coord.async_stop()


# ------------------------------------------------- every reachable proxy node


def _client():
    client = MagicMock()
    client.disconnect = AsyncMock()
    return client


@contextlib.contextmanager
def _patch_islands(controller, extra_addresses, *, failing=(), failing_start=()):
    """Two-or-more-island transport: one client per address, some refusing.

    Yields ``{address: client}`` for every address a link was opened to, and the
    MeshController mock so a test can see which bearer it was built on.
    """
    clients: dict[str, MagicMock] = {}

    async def connect(_hass, address, **_kwargs):
        if address in failing:
            raise MeshTransportError(f"refused: {address}")
        clients[address] = _client()
        bearer = MagicMock(name=f"bearer-{address}")
        bearer.start = AsyncMock(
            side_effect=MeshTransportError(f"no subscribe: {address}")
            if address in failing_start
            else None
        )
        bearer.max_frame = 66
        bearer.failure = None
        return clients[address], bearer

    with (
        patch.object(coordinator_mod, "find_proxy_address", return_value=PROXY_ADDR),
        patch.object(
            coordinator_mod, "find_proxy_addresses", return_value=list(extra_addresses)
        ) as find_all,
        patch.object(FakeController, "refresh_proxy_filter", create=True),
        patch.object(coordinator_mod, "async_connect_bearer", new=AsyncMock(side_effect=connect)),
        patch.object(coordinator_mod, "MeshController", return_value=controller) as ctor,
        patch.object(coordinator_mod, "discovered_proxies", return_value=[]),
        patch.object(
            coordinator_mod, "async_register_proxy_callback", return_value=lambda: None
        ),
    ):
        yield clients, ctor, find_all


def _all_proxies_entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CONNECT_JSON: FIXTURE.read_text(encoding="utf-8")},
        options={CONF_ALL_PROXIES: True},
        unique_id="0F0E0D0C-0B0A-0908-0706-050403020100",
    )
    entry.add_to_hass(hass)
    return entry


async def test_one_link_only_while_the_option_is_off(hass) -> None:
    """Off by default: each extra link would lock the vendor app out of a node."""
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, [OTHER_PROXY_ADDR]) as (clients, ctor, find_all):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)

        assert list(clients) == [PROXY_ADDR]
        find_all.assert_not_called()
        assert not isinstance(ctor.call_args.args[1], FanoutBearer)
        assert coord.proxy_addresses == [PROXY_ADDR]
    await coord.async_stop()


async def test_a_link_is_held_to_every_island_and_freed_on_stop(hass) -> None:
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, [OTHER_PROXY_ADDR]) as (clients, ctor, find_all):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)

        assert list(clients) == [PROXY_ADDR, OTHER_PROXY_ADDR]
        # The held node is excluded: its last advert lingers after we take it.
        assert find_all.call_args.kwargs["exclude"] == {PROXY_ADDR}
        bearer = ctor.call_args.args[1]
        assert isinstance(bearer, FanoutBearer)
        assert len(bearer.bearers) == 2
        assert coord.proxy_addresses == [PROXY_ADDR, OTHER_PROXY_ADDR]

    await coord.async_stop()
    for client in clients.values():
        client.disconnect.assert_awaited()
    assert coord.proxy_addresses == []


async def test_an_island_that_refuses_is_left_out_not_fatal(hass) -> None:
    """The main link works; one unreachable island must not cost the others."""
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, [OTHER_PROXY_ADDR], failing={OTHER_PROXY_ADDR}) as (
        clients,
        ctor,
        _,
    ):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        assert await coord.async_set_onoff(UNICAST, True) is True

        assert list(clients) == [PROXY_ADDR]
        # Still a fan-out, of one: the refusing island can join it later.
        bearer = ctor.call_args.args[1]
        assert isinstance(bearer, FanoutBearer)
        assert len(bearer.bearers) == 1
        assert coord.available is True
        assert coord.proxy_addresses == [PROXY_ADDR]
    await coord.async_stop()


async def test_a_dropped_extra_link_reconnects_every_island(hass) -> None:
    """Keep-alive 0 promised every island stays reachable, not just the first."""
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, [OTHER_PROXY_ADDR]) as (clients, _, _):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        connects_before = coordinator_mod.async_connect_bearer.await_count

        extra = clients[OTHER_PROXY_ADDR]
        on_drop = extra.set_disconnected_callback.call_args.args[0]
        extra.is_connected = False
        on_drop(extra)

        await _wait_for(
            lambda: coordinator_mod.async_connect_bearer.await_count
            >= connects_before + 2
        )
        await _wait_for(lambda: coord._controller is not None)
        assert coord.proxy_addresses == [PROXY_ADDR, OTHER_PROXY_ADDR]
    await coord.async_stop()


async def _started_fanout(coord):
    """The real FanoutBearer the coordinator built, started as the controller would."""
    await coord._fanout.start(lambda *_: None)
    return coord._fanout


async def test_a_node_heard_late_joins_without_touching_the_held_link(hass) -> None:
    """After a restart a weak node can take a minute to be heard again.

    With keep-alive 0 nothing reconnects later, so before this the island
    stayed unreachable until the entry was reloaded by hand (2026-10-03).
    """
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, []) as (clients, _, _):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        fanout = await _started_fanout(coord)
        assert coord.proxy_addresses == [PROXY_ADDR]

        coord._on_proxy_seen(OTHER_PROXY_ADDR)
        await _wait_for(lambda: OTHER_PROXY_ADDR in coord.proxy_addresses)

        assert coord.proxy_addresses == [PROXY_ADDR, OTHER_PROXY_ADDR]
        assert len(fanout.bearers) == 2
        assert coord._controller is fake  # the held link was not rebuilt
        clients[PROXY_ADDR].disconnect.assert_not_awaited()
        fake.refresh_proxy_filter.assert_called_once()  # new link's filter
    await coord.async_stop()
    clients[OTHER_PROXY_ADDR].disconnect.assert_awaited()


async def test_a_refusing_late_node_is_not_dialled_on_every_advert(hass) -> None:
    """Adverts arrive several times a second; one try per LATE_LINK_RETRY."""
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, [], failing={OTHER_PROXY_ADDR}):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        await _started_fanout(coord)
        connects = coordinator_mod.async_connect_bearer.await_count

        coord._on_proxy_seen(OTHER_PROXY_ADDR)
        await _wait_for(
            lambda: coordinator_mod.async_connect_bearer.await_count > connects
        )
        await _wait_for(lambda: not coord._lock.locked())
        for _ in range(5):
            coord._on_proxy_seen(OTHER_PROXY_ADDR)
        await asyncio.sleep(0.05)

        assert coordinator_mod.async_connect_bearer.await_count == connects + 1
        assert coord.proxy_addresses == [PROXY_ADDR]
        assert coord._controller is fake
    await coord.async_stop()


async def test_late_joining_stays_off_without_the_option(hass) -> None:
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, []) as (clients, _, _):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        connects = coordinator_mod.async_connect_bearer.await_count

        coord._on_proxy_seen(OTHER_PROXY_ADDR)
        await asyncio.sleep(0.05)

        assert coordinator_mod.async_connect_bearer.await_count == connects
        assert list(clients) == [PROXY_ADDR]
    await coord.async_stop()


async def test_a_node_never_announced_again_is_found_on_the_snapshot(hass) -> None:
    """HA calls advert callbacks only when the content changes.

    A mesh node repeats one Network ID advert, so a node first heard before the
    links went up is never announced again (2026-10-03, after a restart). The
    periodic tick reads the snapshot instead, with no callback involved.
    """
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, []) as (_, _, find_all):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        await _started_fanout(coord)
        assert coord.proxy_addresses == [PROXY_ADDR]
        assert coord._late_look_unsub is not None  # the one-off first look

        find_all.return_value = [OTHER_PROXY_ADDR]
        coord._cancel_probe()  # stand in for the timer firing
        await coord._probe_callback(None)
        await _wait_for(lambda: OTHER_PROXY_ADDR in coord.proxy_addresses)

        assert find_all.call_args.kwargs["exclude"] == {PROXY_ADDR}
        assert coord.proxy_addresses == [PROXY_ADDR, OTHER_PROXY_ADDR]
        assert coord._controller is fake
    await coord.async_stop()
    assert coord._late_look_unsub is None


# ------------------------------------------------- review of #49


async def test_late_join_persists_the_seq_its_filter_claim_spent(hass) -> None:
    """Left in the controller, the next reconnect reused those SEQ numbers for
    its own filter setup and the nodes dropped it as a replay (item 1)."""
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, []):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        await _started_fanout(coord)

        def claim() -> None:
            fake.seq += 2  # set filter type + add address
        fake.refresh_proxy_filter.side_effect = claim
        before = fake.seq

        coord._on_proxy_seen(OTHER_PROXY_ADDR)
        await _wait_for(lambda: OTHER_PROXY_ADDR in coord.proxy_addresses)

        assert fake.seq == before + 2
        assert coord._seq == fake.seq
        await coord._flush_state()
        stored = await coord._store.async_load()
        assert stored["seq"] == fake.seq
    await coord.async_stop()


class _SlowStartController(FakeController):
    def __init__(self, delay: float) -> None:
        super().__init__()
        self._delay = delay

    async def start(self) -> None:
        await asyncio.sleep(self._delay)
        await super().start()


async def test_option_off_keeps_one_budget_for_connect_and_start(hass) -> None:
    """Connect and controller start share one CONNECT_TIMEOUT, as before the
    option existed; two separate budgets doubled the worst case (item 2)."""
    entry = _make_entry(hass)
    fake = _SlowStartController(0.2)

    async def slow_connect(*_args, **_kwargs):
        await asyncio.sleep(0.2)
        client = MagicMock()
        client.disconnect = AsyncMock()
        return client, MagicMock()

    with (
        _patch_transport(fake),
        patch.object(coordinator_mod, "CONNECT_TIMEOUT", 0.3),
        patch.object(
            coordinator_mod, "async_connect_bearer", new=AsyncMock(side_effect=slow_connect)
        ),
    ):
        coord = MeshCoordinator(hass, entry)
        coord._stopped = False
        async with coord._lock:
            controller = await coord._ensure_connected()

        assert controller is None  # 0.2 s + 0.2 s does not fit one 0.3 s budget
    await coord.async_stop()


async def test_extra_links_do_not_eat_the_main_links_budget(hass) -> None:
    """With the option on the main budget is paused while extras connect."""
    entry = _all_proxies_entry(hass)
    fake = _SlowStartController(0.1)

    async def connect(_hass, address, **_kwargs):
        await asyncio.sleep(0.15)
        client = MagicMock()
        client.disconnect = AsyncMock()
        bearer = MagicMock()
        bearer.start = AsyncMock()
        bearer.failure = None
        return client, bearer

    with (
        _patch_islands(fake, [OTHER_PROXY_ADDR]),
        patch.object(coordinator_mod, "CONNECT_TIMEOUT", 0.3),
        patch.object(
            coordinator_mod, "async_connect_bearer", new=AsyncMock(side_effect=connect)
        ),
    ):
        coord = MeshCoordinator(hass, entry)
        coord._stopped = False
        async with coord._lock:
            controller = await coord._ensure_connected()

        # main 0.15 + start 0.1 fits 0.3; the extra's 0.15 is not charged to it
        assert controller is fake
        assert coord.proxy_addresses == [PROXY_ADDR, OTHER_PROXY_ADDR]
    await coord.async_stop()


async def test_a_dropped_link_is_disconnected_and_can_join_again(hass) -> None:
    """A link the fan-out stops using must not keep its node's slot (item 3)."""
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, [OTHER_PROXY_ADDR]) as (clients, _, _):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        fanout = await _started_fanout(coord)
        other_bearer = fanout.bearers[1]

        coord._on_link_dropped(other_bearer)
        await hass.async_block_till_done()

        clients[OTHER_PROXY_ADDR].disconnect.assert_awaited()
        assert coord.proxy_addresses == [PROXY_ADDR]
        assert coord._extra_clients == []
        assert OTHER_PROXY_ADDR in coord._late_link_attempts  # retried later
        assert coord._controller is fake  # the main link carries on
    await coord.async_stop()


async def test_a_dropped_main_link_hands_its_role_to_the_next(hass) -> None:
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, [OTHER_PROXY_ADDR]) as (clients, _, _):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        fanout = await _started_fanout(coord)

        coord._on_link_dropped(fanout.bearers[0])
        await hass.async_block_till_done()

        clients[PROXY_ADDR].disconnect.assert_awaited()
        assert coord._client is clients[OTHER_PROXY_ADDR]
        assert coord.proxy_address == OTHER_PROXY_ADDR
        assert coord.proxy_addresses == [OTHER_PROXY_ADDR]
    await coord.async_stop()


class _BearerStartingController(FakeController):
    """Starts the bearer it was built on, as the real controller does."""

    bearer = None

    async def start(self) -> None:
        await self.bearer.start(lambda *_: None)
        await super().start()


def _built_on(fake):
    def build(_network, bearer, **_kwargs):
        fake.bearer = bearer
        return fake

    return build


@pytest.mark.parametrize("failing", [OTHER_PROXY_ADDR, PROXY_ADDR])
async def test_a_link_that_fails_to_start_is_not_held(hass, failing) -> None:
    """A link dropped inside start() must not be put back afterwards.

    Review of #49: the held links were assigned from what was connected before
    start(), so a child that failed to subscribe stayed listed (holding a slot,
    never retried by late join, counted against the cap), and a failed main
    link left self._client pointing at a client being disconnected.
    """
    entry = _all_proxies_entry(hass)
    fake = _BearerStartingController()
    survivor = PROXY_ADDR if failing == OTHER_PROXY_ADDR else OTHER_PROXY_ADDR
    with (
        _patch_islands(fake, [OTHER_PROXY_ADDR], failing_start={failing}) as (
            clients,
            _,
            _,
        ),
        patch.object(coordinator_mod, "MeshController", side_effect=_built_on(fake)),
    ):
        coord = MeshCoordinator(hass, entry)
        coord._stopped = False
        async with coord._lock:
            controller = await coord._ensure_connected()
        await hass.async_block_till_done()

        assert controller is fake
        assert coord.proxy_addresses == [survivor]
        assert coord.proxy_address == survivor
        assert coord._client is clients[survivor]
        assert coord._extra_clients == []
        clients[failing].disconnect.assert_awaited()
        clients[survivor].disconnect.assert_not_awaited()
        assert failing in coord._late_link_attempts  # late join may retry it
    await coord.async_stop()


async def test_extra_links_are_capped_and_strongest_first(hass) -> None:
    """Every powered lamp is a proxy node (item 4)."""
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    many = [f"C3:EB:49:65:67:{n:02X}" for n in range(6)]
    with _patch_islands(fake, many) as (clients, _, find_all):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)

        assert find_all.call_args.kwargs["strongest_first"] is True
        assert list(clients) == [PROXY_ADDR, *many[: coordinator_mod.MAX_EXTRA_LINKS]]
    await coord.async_stop()


async def test_extra_links_connect_at_the_same_time(hass) -> None:
    """One after the other, many lamps held the lock a timeout each (item 4).

    Every connect waits until all have started: run one at a time, the first
    would wait forever and the budget would expire with no extra link.
    """
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    extras = [f"C3:EB:49:65:67:{n:02X}" for n in range(3)]
    started = asyncio.Event()
    in_flight: set[str] = set()

    async def connect(_hass, address, **_kwargs):
        if address != PROXY_ADDR:
            in_flight.add(address)
            if len(in_flight) == len(extras):
                started.set()
            await asyncio.wait_for(started.wait(), 1)
        client = MagicMock()
        client.disconnect = AsyncMock()
        bearer = MagicMock()
        bearer.start = AsyncMock()
        bearer.failure = None
        return client, bearer

    with (
        _patch_islands(fake, extras),
        patch.object(
            coordinator_mod, "async_connect_bearer", new=AsyncMock(side_effect=connect)
        ),
    ):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)

        assert coord.proxy_addresses == [PROXY_ADDR, *extras]
    await coord.async_stop()


async def test_a_slow_late_join_does_not_hold_up_commands(hass) -> None:
    """The late-join connect runs outside the lock (item 4)."""
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    release = asyncio.Event()
    real_connect = None

    with _patch_islands(fake, []) as (clients, _, _):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        await _started_fanout(coord)
        real_connect = coordinator_mod.async_connect_bearer.side_effect

        async def slow_connect(hass_, address, **kwargs):
            if address == OTHER_PROXY_ADDR:
                await release.wait()
            return await real_connect(hass_, address, **kwargs)

        coordinator_mod.async_connect_bearer.side_effect = slow_connect
        coord._on_proxy_seen(OTHER_PROXY_ADDR)
        await _wait_for(lambda: OTHER_PROXY_ADDR in coord._joining)

        # The join is still connecting; a command must not wait for it.
        result = await asyncio.wait_for(coord.async_set_onoff(UNICAST, False), 1)
        assert result is False

        release.set()
        await _wait_for(lambda: OTHER_PROXY_ADDR in coord.proxy_addresses)
        assert OTHER_PROXY_ADDR in clients
    await coord.async_stop()


async def test_lamps_are_re_read_when_a_node_joins_late(hass) -> None:
    """A late node's lamps were never read; HA then trusted unacknowledged
    group Sets for them and showed lit lamps as off (2026-10-04)."""
    entry = _all_proxies_entry(hass)
    fake = FakeController()
    with _patch_islands(fake, []):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        await _started_fanout(coord)
        notified = []
        coord.async_add_listener(lambda: notified.append(coord.proxy_addresses[:]))

        coord._on_proxy_seen(OTHER_PROXY_ADDR)
        await _wait_for(lambda: notified)

        # Notified once the node is part of the held links, not before.
        assert notified == [[PROXY_ADDR, OTHER_PROXY_ADDR]]
    await coord.async_stop()


# ---------------------------------------------------- nodes that never answer


class SilentController(FakeController):
    """A link that stays up while only ``answering`` nodes reply (#61)."""

    def __init__(self, answering=()) -> None:
        super().__init__()
        self.answering = set(answering)

    async def set_onoff(
        self, unicast, on, *, timeout=5.0, retries=1, transition=None
    ):
        await super().set_onoff(unicast, on)
        return on if unicast in self.answering else None

    async def get_relay(self, unicast, *, timeout=5.0):
        self.calls.append(("get_relay", unicast))
        self.seq += 1
        return "relay-sentinel" if unicast in self.answering else None

    @property
    def probed(self) -> list[int]:
        return [call[1] for call in self.calls if call[0] == "get_relay"]


def _silent_issue(hass, entry):
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"nodes_silent_{entry.entry_id}"
    )


async def _press(hass, coord, times: int, unicast: int = 0x000C) -> None:
    for _ in range(times):
        await coord.async_set_onoff(unicast, True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_mesh_where_no_node_answers_raises_a_repair(hass) -> None:
    entry = _entry_for(hass, _doc([_lamp(0x000C), _lamp(0x0019)]))
    fake = SilentController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()

        await _press(hass, coord, SILENT_THRESHOLD - 1)
        assert fake.probed == []
        assert _silent_issue(hass, entry) is None

        await _press(hass, coord, 1)
        assert fake.probed == [0x000C, 0x0019]
        issue = _silent_issue(hass, entry)
        assert issue is not None
        assert issue.translation_key == "nodes_silent"
        assert issue.translation_placeholders["src_addr"] == "32767"
        assert issue.translation_placeholders["new_addr"] == "32752"

        await coord.async_stop()
    assert _silent_issue(hass, entry) is None


async def test_one_lamp_switched_off_at_the_wall_raises_nothing(hass) -> None:
    """Another node answers: our messages get through, that lamp is just off."""
    entry = _entry_for(hass, _doc([_lamp(0x000C), _lamp(0x0019)]))
    fake = SilentController(answering={0x0019})
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await _press(hass, coord, SILENT_THRESHOLD)
        assert fake.probed == [0x000C, 0x0019]
        assert _silent_issue(hass, entry) is None

        # And the check is not repeated for every further press.
        await _press(hass, coord, SILENT_THRESHOLD * 2)
        assert fake.probed == [0x000C, 0x0019]
        await coord.async_stop()


async def test_the_repair_survives_a_new_link_and_clears_on_an_answer(hass) -> None:
    """A timed keep-alive relinks all the time; only an answer is good news."""
    entry = _entry_for(hass, _doc([_lamp(0x000C)]))
    fake = SilentController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await _press(hass, coord, SILENT_THRESHOLD)
        assert _silent_issue(hass, entry) is not None

        async with coord._lock:
            await coord._teardown()
        await _press(hass, coord, 1)
        assert _silent_issue(hass, entry) is not None

        fake.answering = {0x000C}
        await _press(hass, coord, 1)
        assert _silent_issue(hass, entry) is None
        await coord.async_stop()


async def test_a_link_lost_during_the_check_proves_nothing(hass) -> None:
    entry = _entry_for(hass, _doc([_lamp(0x000C), _lamp(0x0019)]))
    fake = SilentController()

    async def dies(unicast, *, timeout=5.0):
        raise MeshTransportError("link gone")

    fake.get_relay = dies
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await _press(hass, coord, SILENT_THRESHOLD)
        assert _silent_issue(hass, entry) is None
        await coord.async_stop()


async def test_no_link_and_group_sets_do_not_count_as_silence(hass) -> None:
    """Without a link nothing was sent; a group Set has no answer to wait for."""
    entry = _entry_for(hass, _doc([_lamp(0x000C)]))
    fake = SilentController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        for _ in range(SILENT_THRESHOLD):
            assert await coord.async_set_group_onoff(0xC000, True) is True
        assert coord._unanswered == 0
        # Nor does a group Set that left count as an answer.
        await _press(hass, coord, 1)
        await coord.async_set_group_onoff(0xC000, True)
        assert coord._unanswered == 1
        await coord.async_stop()

    with _patch_transport(fake, address=None):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await _press(hass, coord, SILENT_THRESHOLD)
        assert coord._unanswered == 0
        assert _silent_issue(hass, entry) is None
        await coord.async_stop()


@pytest.mark.parametrize(
    ("configured", "suggested"), [(0, "32752"), (32752, "32751"), (5, "32752")]
)
async def test_the_suggested_address_is_a_new_one(
    hass, configured, suggested
) -> None:
    entry = _entry_for(hass, _doc([_lamp(0x000C)]))
    hass.config_entries.async_update_entry(
        entry, options={CONF_SRC_ADDR: configured}
    )
    with _patch_transport(SilentController()):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await _press(hass, coord, SILENT_THRESHOLD)
        issue = _silent_issue(hass, entry)
        assert issue.translation_placeholders["new_addr"] == suggested
        await coord.async_stop()


async def test_every_set_passes_the_transition_to_the_controller(hass) -> None:
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True, transition=1.0)
        await coord.async_set_lightness(UNICAST, 0.5, transition=2.0)
        await coord.async_set_ctl(UNICAST, 0.5, 4000, transition=3.0)
        await coord.async_set_ctl_temperature(UNICAST, 4000, transition=4.0)
        fake.failed = False
        await coord.async_set_group_onoff(0xC028, True, transition=5.0)
        await coord.async_set_group_lightness(0xC028, 0.5, transition=6.0)
        await coord.async_stop()

    assert fake.transitions == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]


async def test_seq_spent_between_two_commands_survives_the_teardown(hass) -> None:
    """A held link spends SEQ numbers on its own, not only inside a command.

    Acknowledging a segmented message a lamp publishes is a network PDU sent
    from the timer, with no command running. The cursor only came back after a
    command, so a link dropped right after such an acknowledgment handed the
    next controller numbers already used, and the nodes are entitled to drop
    them as replays.
    """
    entry = _make_entry(hass)
    built: list[FakeController] = []

    def ctor(network, bearer, *, src_addr, seq, tid, iv_index, app_key):
        built.append(FakeController(seq=seq, tid=tid))
        built[-1].iv_index = iv_index
        return built[-1]

    with _patch_transport(None, ctor_side_effect=ctor):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        held = coord._controller

        held.seq += 3  # acknowledgments sent while the link sat idle
        spent = held.seq
        held.failed = True  # the link dies; the next command rebuilds it
        await coord.async_set_onoff(UNICAST, False)

        assert built[-1] is not held
        assert coord.seq > spent  # the new controller started past them
    await coord.async_stop()

    stored = await coord._store.async_load()
    assert stored["seq"] > spent


async def test_seq_spent_on_an_idle_link_is_stored_when_the_entry_stops(hass) -> None:
    entry = _make_entry(hass)
    fake = FakeController()
    with _patch_transport(fake):
        coord = MeshCoordinator(hass, entry)
        await coord.async_start()
        await coord.async_set_onoff(UNICAST, True)
        fake.seq += 3
        await coord.async_stop()

    stored = await coord._store.async_load()
    assert stored["seq"] == fake.seq


def _entry_with_uuid(hass, uuid: str) -> MockConfigEntry:
    export = json.loads(FIXTURE.read_text(encoding="utf-8"))
    export["meshUUID"] = uuid
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_CONNECT_JSON: json.dumps(export)}, unique_id=uuid
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize(
    "uuid", ["../../secrets", "..\\..\\secrets", "a/b", "x" * 300, "a\x00b"]
)
async def test_the_seq_file_name_cannot_leave_the_storage_folder(hass, uuid) -> None:
    """The export's ``meshUUID`` is free text, and it named the SEQ file as is.

    A value holding a path separator put the file wherever it pointed, and one
    too long for a file name could not be written at all, which silently loses
    the cursor.
    """
    coord = MeshCoordinator(hass, _entry_with_uuid(hass, uuid))

    name = coord._store.key
    assert "/" not in name and "\\" not in name and "\x00" not in name
    assert len(name) < 100
    assert name.startswith(f"{DOMAIN}.") and name.endswith(".seq")


async def test_two_unusable_uuids_do_not_share_a_seq_file(hass) -> None:
    first = MeshCoordinator(hass, _entry_with_uuid(hass, "a/b"))
    second = MeshCoordinator(hass, _entry_with_uuid(hass, "a/c"))
    assert first._store.key != second._store.key


async def test_an_ordinary_uuid_keeps_the_seq_file_it_always_had(hass) -> None:
    """Renaming the file would restart the cursor at 0 for every install."""
    coord = MeshCoordinator(hass, _make_entry(hass))
    assert coord._store.key == (
        f"{DOMAIN}.0f0e0d0c-0b0a-0908-0706-050403020100.seq"
    )
