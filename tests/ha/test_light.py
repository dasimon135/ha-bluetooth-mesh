"""Tests for the mesh light platform (Task B4).

A fake coordinator stands in for the real one: it carries a
:class:`btmesh.network_model.Network` parsed from the fabricated sample
``.connect`` fixture and records every ``async_set_*`` call the entity makes, so
no BLE or controller is touched. Run in the daikin_madoka venv (HA + HHCC)::

    PYTHONPATH="tests/ha/_winshims;src" .../daikin_madoka/.venv/Scripts/python.exe \
        -m pytest tests/ha/test_light.py -q
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

# The library venv (uv run pytest) also collects tests/ha but has no HA; this
# skips there and runs for real in the daikin_madoka venv.
pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.components.light import ColorMode, LightEntityFeature

from custom_components.bluetooth_mesh.btmesh.network_model import (
    Element,
    Group,
    Model,
    Network,
    Node,
)
from custom_components.bluetooth_mesh.const import CONF_INVERTED_CTL, DOMAIN
from custom_components.bluetooth_mesh.light import (
    MeshGroupLight,
    MeshLight,
    async_setup_entry,
)

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sample.connect.json"
UNICAST = 0x000C
MESH_UUID = "0F0E0D0C-0B0A-0908-0706-050403020100"


class FakeCoordinator:
    """Minimal coordinator: a real Network + recorded async_set_* calls."""

    def __init__(
        self,
        network: Network,
        *,
        available: bool = True,
        onoff: bool | None = True,
        lightness: int | None = 0x8000,
        ctl_temperature: int | None = 4000,
        ctl_range: tuple[int, int] | None = None,
        lightness_range: tuple[int, int] | None = None,
    ) -> None:
        self.network = network
        self.available = available
        self.calls: list[tuple] = []
        # The transition each Set was given, in the order they were sent.
        self.transitions: list[float | None] = []
        # What the lamp reports when asked (None = it stayed silent).
        self.onoff = onoff
        self.lightness = lightness
        # What the lamp reports for temperature, and the range it claims
        # (None = it stayed silent / has none to give).
        self.ctl_temperature = ctl_temperature
        self.ctl_range = ctl_range
        self.lightness_range = lightness_range
        # Whether the lamp answers a Set at all (False = every Set times out).
        self.acknowledge = True
        # Whether a group Set can leave (False = no link to send it on).
        self.group_link = True
        self.listeners: list = []

    @property
    def sets(self) -> list[tuple]:
        """The commands sent, without what was read from the lamps first."""
        return [call for call in self.calls if not call[0].startswith("get_")]

    def async_add_listener(self, callback_):
        """Mirror the real coordinator: notified on availability changes."""
        self.listeners.append(callback_)
        return lambda: self.listeners.remove(callback_)

    def fire(self) -> None:
        for callback_ in list(self.listeners):
            callback_()

    async def async_set_onoff(self, unicast: int, on: bool, *, transition=None) -> bool:
        self.calls.append(("set_onoff", unicast, on))
        self.transitions.append(transition)
        return on if self.acknowledge else None

    async def async_set_lightness(
        self, unicast: int, level_0_1: float, *, transition=None
    ) -> int:
        self.calls.append(("set_lightness", unicast, level_0_1))
        self.transitions.append(transition)
        return round(level_0_1 * 0xFFFF) if self.acknowledge else None

    async def async_get_lightness(self, unicast: int) -> int:
        self.calls.append(("get_lightness", unicast))
        # Pretend the lamp reports half brightness (0x8000 → ~128/255).
        return self.lightness

    async def async_get_lightness_range(self, unicast: int) -> tuple[int, int] | None:
        self.calls.append(("get_lightness_range", unicast))
        return self.lightness_range

    async def async_get_onoff(self, unicast: int) -> bool | None:
        self.calls.append(("get_onoff", unicast))
        return self.onoff

    async def async_set_ctl(
        self, unicast: int, level_0_1: float, kelvin: int, *, transition=None
    ) -> int:
        self.calls.append(("set_ctl", unicast, level_0_1, kelvin))
        self.transitions.append(transition)
        return kelvin if self.acknowledge else None

    async def async_set_ctl_temperature(
        self, unicast: int, kelvin: int, *, transition=None
    ) -> int:
        self.calls.append(("set_ctl_temperature", unicast, kelvin))
        self.transitions.append(transition)
        return kelvin if self.acknowledge else None

    async def async_get_ctl_temperature(self, unicast: int) -> int | None:
        self.calls.append(("get_ctl_temperature", unicast))
        return self.ctl_temperature

    async def async_get_ctl(self, unicast: int) -> int | None:
        self.calls.append(("get_ctl", unicast))
        return self.ctl_temperature

    async def async_get_ctl_temperature_range(
        self, unicast: int
    ) -> tuple[int, int] | None:
        self.calls.append(("get_ctl_temperature_range", unicast))
        return self.ctl_range

    async def async_set_group_onoff(
        self, group_address: int, on: bool, *, transition=None
    ) -> bool:
        self.calls.append(("set_group_onoff", group_address, on))
        self.transitions.append(transition)
        return self.group_link

    async def async_set_group_lightness(
        self, group_address: int, level_0_1: float, *, transition=None
    ) -> bool:
        self.calls.append(("set_group_lightness", group_address, level_0_1))
        self.transitions.append(transition)
        return self.group_link


def _fixture_network() -> Network:
    """The fabricated sample network (node 0x000C has 0x1000+0x1300+0x1303)."""
    return Network.from_connect_file(str(FIXTURE))


def _onoff_only_network() -> Network:
    """A one-node network whose element 0 hosts ONLY Generic OnOff (0x1000)."""
    element0 = Element(
        index=0,
        unicast=0x0020,
        models=(Model(model_id=0x1000, bound_appkey_indexes=(0,)),),
    )
    node = Node(
        uuid="11112222-3333-4444-5555-666677778888",
        unicast=0x0020,
        device_key=b"\x00" * 16,
        cid=0x07E9,
        name="OnOff Only",
        elements=(element0,),
    )
    base = _fixture_network()
    return replace(base, nodes=(node,))


def _light(
    network: Network | None = None,
    unicast: int = UNICAST,
    *,
    invert_ctl: bool = False,
) -> tuple[MeshLight, FakeCoordinator]:
    """Build a MeshLight for the node at ``unicast`` and its fake coordinator."""
    net = network or _fixture_network()
    coordinator = FakeCoordinator(net)
    node = next(n for n in net.nodes if n.unicast == unicast)
    light = MeshLight(coordinator, node, invert_ctl=invert_ctl)
    # Entities under test are not added to hass, so bypass the HA state-machine
    # write (we assert on the optimistic cache directly).
    light.async_write_ha_state = lambda: None  # type: ignore[method-assign]
    return light, coordinator


def _entry(coordinator: FakeCoordinator, options: dict | None = None):
    """A minimal config-entry stand-in: runtime data plus the stored options."""
    return type(
        "Entry", (), {"runtime_data": coordinator, "options": options or {}}
    )()


async def test_setup_entry_creates_entity_with_ctl(hass) -> None:
    """The CTL-capable node yields one COLOR_TEMP light with the right unique_id."""
    coordinator = FakeCoordinator(_fixture_network())
    entry = _entry(coordinator)

    added: list = []
    await async_setup_entry(hass, entry, lambda ents: added.extend(ents))

    assert len(added) == 1
    light = added[0]
    assert light.unique_id == f"{MESH_UUID}_000c"
    assert ColorMode.COLOR_TEMP in light.supported_color_modes
    assert light.color_mode == ColorMode.COLOR_TEMP
    assert light.min_color_temp_kelvin == 2700
    assert light.max_color_temp_kelvin == 6500
    assert light.available is True


async def test_turn_on_brightness(hass) -> None:
    """brightness=128 → set_lightness(0x000C, ~0.5); cached brightness ≈128, on."""
    light, coordinator = _light()

    await light.async_turn_on(brightness=128)

    call = coordinator.calls[-1]
    assert call[0] == "set_lightness"
    assert call[1] == UNICAST
    assert call[2] == pytest.approx(128 / 255, abs=1e-6)
    assert light.brightness == pytest.approx(128, abs=1)
    assert light.is_on is True


async def test_turn_on_color_temp_while_off_also_turns_on(hass) -> None:
    """color_temp on an OFF lamp → CTL Temperature Set (temp element) + OnOff ON.

    The fixture node 0x000C hosts the Light CTL Temperature server (0x1306) on
    element 1 (unicast 0x000D), so a temperature change is routed there and
    carries NO lightness — brightness is untouched. That message does not switch
    the light on, so a bare temperature turn-on of an off lamp also sends OnOff
    ON. The lamp is unmarked, so the Kelvin goes out as requested; the mirror
    has its own tests.
    """
    light, coordinator = _light()  # a fresh entity is off

    await light.async_turn_on(color_temp_kelvin=4000)

    assert ("set_ctl_temperature", 0x000D, 4000) in coordinator.calls
    assert ("set_onoff", UNICAST, True) in coordinator.calls  # actually lit up
    assert light.color_temp_kelvin == 4000  # display keeps the requested value
    assert light.is_on is True
    # Brightness was not sent (no set_lightness / set_ctl), so it stays unknown.
    assert not any(c[0] in ("set_ctl", "set_lightness") for c in coordinator.calls)


async def test_turn_on_color_temp_while_on_skips_redundant_onoff(hass) -> None:
    """Changing temperature on an already-on lamp sends ONLY the Temperature Set.

    No redundant OnOff, since the lamp is already lit and the temperature message
    leaves brightness alone.
    """
    light, coordinator = _light()
    light._is_on = True  # already on

    await light.async_turn_on(color_temp_kelvin=4000)

    assert coordinator.calls == [("set_ctl_temperature", 0x000D, 4000)]
    assert light.color_temp_kelvin == 4000
    assert light.is_on is True


async def test_turn_on_color_temp_without_temp_element_uses_ctl_set(hass) -> None:
    """A CTL node WITHOUT a 0x1306 element falls back to Light CTL Set.

    Then temperature must carry a lightness (full when none cached). The lamp is
    unmarked, so the Kelvin itself goes out as requested.
    """
    # element 0 has the CTL server (0x1303) but there is NO 0x1306 element.
    element0 = Element(
        index=0,
        unicast=0x0030,
        models=(
            Model(model_id=0x1000, bound_appkey_indexes=(0,)),
            Model(model_id=0x1300, bound_appkey_indexes=(0,)),
            Model(model_id=0x1303, bound_appkey_indexes=(0,)),
        ),
    )
    node = Node(
        uuid="99998888-7777-6666-5555-444433332222",
        unicast=0x0030,
        device_key=b"\x00" * 16,
        cid=0x07E9,
        name="CTL no temp element",
        elements=(element0,),
    )
    net = replace(_fixture_network(), nodes=(node,))
    light, coordinator = _light(network=net, unicast=0x0030)

    await light.async_turn_on(color_temp_kelvin=4000)

    assert coordinator.calls[-1] == ("set_ctl", 0x0030, 1.0, 4000)
    assert light.color_temp_kelvin == 4000


async def test_turn_on_no_args(hass) -> None:
    """A bare turn_on → set_onoff(0x000C, True); is_on True.

    Brightness is NOT read back (that caught mid-fade values); the lamp restores
    its own last level and the cache already tracks it across off/on.
    """
    light, coordinator = _light()

    await light.async_turn_on()

    assert coordinator.calls == [("set_onoff", UNICAST, True)]
    assert light.is_on is True


async def test_turn_off(hass) -> None:
    """turn_off → set_onoff(0x000C, False); is_on False."""
    light, coordinator = _light()
    light._is_on = True

    await light.async_turn_off()

    assert coordinator.calls[-1] == ("set_onoff", UNICAST, False)
    assert light.is_on is False


async def test_onoff_only_node_is_onoff_mode(hass) -> None:
    """A node with only Generic OnOff supports exactly {ColorMode.ONOFF}."""
    light, _ = _light(_onoff_only_network(), unicast=0x0020)

    assert light.supported_color_modes == {ColorMode.ONOFF}
    assert light.color_mode == ColorMode.ONOFF


# --------------------------------------------------- real state at startup


async def test_refresh_state_reads_the_lamp(hass) -> None:
    """Startup state comes from the lamp, not from an empty optimistic cache.

    After a Home Assistant restart the cache starts blank, so a lamp that is
    physically lit showed as off until someone touched it. Now that the proxy
    filter lets Status replies through, the entity can simply ask.
    """
    light, coordinator = _light()
    assert light.is_on is None  # unknown before asking

    await light.async_refresh_state()

    assert ("get_onoff", UNICAST) in coordinator.calls
    assert light.is_on is True
    assert light.brightness == 128  # 0x8000 of 0xFFFF


async def test_refresh_state_keeps_the_cache_when_the_mesh_is_silent(hass) -> None:
    """An unanswered GET must not invent a state."""
    light, coordinator = _light()
    coordinator.onoff = None
    light._is_on = True
    light._brightness = 42

    await light.async_refresh_state()

    assert light.is_on is True  # untouched
    assert light.brightness == 42
    assert ("get_lightness", UNICAST) not in coordinator.calls


async def test_refresh_state_does_not_read_brightness_of_an_off_lamp(hass) -> None:
    """An off lamp reports lightness 0; HA wants no brightness at all then."""
    light, coordinator = _light()
    coordinator.onoff = False

    await light.async_refresh_state()

    assert light.is_on is False
    assert light.brightness is None
    assert ("get_lightness", UNICAST) not in coordinator.calls


async def test_refresh_state_skips_brightness_for_an_onoff_only_node(hass) -> None:
    """A Generic OnOff node has no lightness server to ask."""
    light, coordinator = _light(_onoff_only_network(), unicast=0x0020)

    await light.async_refresh_state()

    assert light.is_on is True
    assert [c[0] for c in coordinator.calls] == ["get_onoff"]


async def test_added_to_hass_refreshes_in_the_background(hass) -> None:
    """Setup must not block on a mesh round trip, but must still refresh."""
    light, coordinator = _light()
    light.hass = hass
    light.entity_id = "light.mesh_test"

    await light.async_added_to_hass()
    await hass.async_block_till_done()

    assert ("get_onoff", UNICAST) in coordinator.calls
    assert light.is_on is True


async def test_no_refresh_while_the_mesh_is_unreachable(hass) -> None:
    """Asking an unreachable mesh is pointless — and the answer would be None."""
    light, coordinator = _light()
    coordinator.available = False
    light.hass = hass
    light.entity_id = "light.mesh_test"

    await light.async_added_to_hass()
    await hass.async_block_till_done()

    assert coordinator.calls == []


async def test_refreshes_when_the_mesh_becomes_reachable(hass) -> None:
    """The startup race is why this exists.

    At Home Assistant startup the entity is added before the ESPHome proxies
    have finished registering their scanners, so the mesh is not yet reachable
    and a one-shot read finds no proxy, returns None and never retries — the
    lamp stayed shown as off (observed live 2026-07-26). Refreshing when the
    coordinator BECOMES available fixes that, and re-reads after every
    reconnection too, catching whatever changed while we were away.
    """
    light, coordinator = _light()
    coordinator.available = False
    light.hass = hass
    light.entity_id = "light.mesh_test"
    await light.async_added_to_hass()
    await hass.async_block_till_done()
    assert coordinator.calls == []  # nothing asked yet

    coordinator.available = True
    coordinator.fire()
    await hass.async_block_till_done()

    assert ("get_onoff", UNICAST) in coordinator.calls
    assert light.is_on is True
    assert light.brightness == 128


async def test_availability_change_is_pushed_not_polled(hass) -> None:
    """The entity must not rely on HA's 30 s poll to notice it went stale."""
    light, coordinator = _light()

    assert light.should_poll is False


# ------------------------------------------------- never fabricate a state


async def test_a_fresh_entity_reports_unknown_not_off(hass) -> None:
    """Never assert a state that has not been read.

    A blank cache claiming *off* is not merely cosmetic: another integration
    acting on that fabricated value — a light group syncing its members, say —
    can physically switch the lamp off, and the lie becomes true. Until the
    first read answers, the honest answer is "unknown".
    """
    light, _ = _light()

    assert light.is_on is None
    assert light.state is None  # the state machine renders this as "unknown"


async def test_turn_on_from_an_unknown_state_still_switches_the_lamp_on(hass) -> None:
    """Not knowing must never be mistaken for knowing it is already on."""
    light, coordinator = _light()
    assert light.is_on is None

    await light.async_turn_on(color_temp_kelvin=4000)

    assert ("set_onoff", UNICAST, True) in coordinator.calls
    assert light.is_on is True


# ------------------------------------------- vendor colour-temperature quirk


def _standard_ctl_network() -> Network:
    """A spec-conformant CTL node from another vendor (not Häfele)."""
    element0 = Element(
        index=0,
        unicast=0x0040,
        models=(
            Model(model_id=0x1000, bound_appkey_indexes=(0,)),
            Model(model_id=0x1300, bound_appkey_indexes=(0,)),
            Model(model_id=0x1303, bound_appkey_indexes=(0,)),
        ),
    )
    node = Node(
        uuid="99998888-7777-6666-5555-444433332222",
        unicast=0x0040,
        device_key=bytes(16),
        cid=0x0059,  # Nordic Semiconductor, i.e. not the Häfele quirk
        name="Standard CTL",
        elements=(element0,),
    )
    return replace(_fixture_network(), nodes=(node,))


async def test_an_unmarked_lamp_is_not_mirrored(hass) -> None:
    """The mirror is a per-lamp quirk, not the spec.

    Some lamps map Light CTL temperature inversely, so the value is mirrored
    around the exposed range before sending. Applying that to a spec-conformant
    lamp inverts warm and cool end to end — and the README advertises standard
    SIG mesh lights.
    """
    light, coordinator = _light(_standard_ctl_network(), unicast=0x0040)

    await light.async_turn_on(color_temp_kelvin=4000)

    assert ("set_ctl", 0x0040, 1.0, 4000) in coordinator.calls
    assert light.color_temp_kelvin == 4000


async def test_a_marked_lamp_is_mirrored(hass) -> None:
    """Mirrored around the exposed range: 2700 + 6500 - 4000 = 5200."""
    light, coordinator = _light(invert_ctl=True)

    await light.async_turn_on(color_temp_kelvin=4000)

    assert ("set_ctl_temperature", 0x000D, 5200) in coordinator.calls


# The two below invert the rule this integration used to apply. Until 0.5.1 the
# mirror was gated on the company identifier alone, and issue #7 produced the
# lamp that disproves it: a Häfele node whose colour temperature came out
# backwards *because we mirrored it*. The quirk varies within a vendor, by model
# or firmware, so the CID must now decide nothing at all — asserted in both
# directions, because a half-removed rule would still pass one of them.


async def test_a_hafele_lamp_left_unmarked_is_not_mirrored(hass) -> None:
    """The fixture node is Häfele (CID 0x07E9) and must still pass through."""
    light, coordinator = _light()

    await light.async_turn_on(color_temp_kelvin=4000)

    assert ("set_ctl_temperature", 0x000D, 4000) in coordinator.calls


async def test_a_non_hafele_lamp_marked_inverted_is_mirrored(hass) -> None:
    """Node 0x0040 is Nordic (CID 0x0059), and marked, so it is mirrored."""
    light, coordinator = _light(
        _standard_ctl_network(), unicast=0x0040, invert_ctl=True
    )

    await light.async_turn_on(color_temp_kelvin=4000)

    assert ("set_ctl", 0x0040, 1.0, 5200) in coordinator.calls
    assert light.color_temp_kelvin == 4000


# --------------------------------- addressing the element that hosts a model


def _split_element_network() -> Network:
    """A node whose lighting servers do NOT all sit on element 0.

    Element 0 hosts Generic OnOff only; Light Lightness / Light CTL live on
    element 1 and the CTL Temperature server on element 2. A real composition
    is free to be laid out this way, and the entity must follow it.
    """
    node = Node(
        uuid="99998888-7777-6666-5555-444433332222",
        unicast=0x0030,
        device_key=b"\x00" * 16,
        cid=0x07E9,
        name="Split Lamp",
        elements=(
            Element(
                index=0,
                unicast=0x0030,
                models=(Model(model_id=0x1000, bound_appkey_indexes=(0,)),),
            ),
            Element(
                index=1,
                unicast=0x0031,
                models=(
                    Model(model_id=0x1300, bound_appkey_indexes=(0,)),
                    Model(model_id=0x1303, bound_appkey_indexes=(0,)),
                ),
            ),
            Element(
                index=2,
                unicast=0x0032,
                models=(Model(model_id=0x1306, bound_appkey_indexes=(0,)),),
            ),
        ),
    )
    return replace(_fixture_network(), nodes=(node,))


def _element0_has_no_lighting_network() -> Network:
    """A node whose element 0 hosts no lighting server at all."""
    node = Node(
        uuid="12345678-1234-1234-1234-123456789abc",
        unicast=0x0040,
        device_key=b"\x00" * 16,
        cid=0x07E9,
        name="Secondary Only",
        elements=(
            Element(
                index=0,
                unicast=0x0040,
                models=(Model(model_id=0x1201, bound_appkey_indexes=()),),
            ),
            Element(
                index=1,
                unicast=0x0041,
                models=(Model(model_id=0x1300, bound_appkey_indexes=(0,)),),
            ),
        ),
    )
    return replace(_fixture_network(), nodes=(node,))


async def test_brightness_is_addressed_to_the_element_hosting_lightness(hass) -> None:
    """A Set aimed at an element that does not host the model is ignored.

    Silently: the element has nothing to handle the opcode, so it neither acts
    nor answers. Sending to the node's primary address regardless of where the
    Light Lightness server actually lives is exactly that mistake.
    """
    light, coordinator = _light(_split_element_network(), unicast=0x0030)

    await light.async_turn_on(brightness=128)

    call = next(c for c in coordinator.calls if c[0] == "set_lightness")
    assert call[1] == 0x0031


async def test_onoff_is_addressed_to_the_element_hosting_generic_onoff(hass) -> None:
    light, coordinator = _light(_split_element_network(), unicast=0x0030)

    await light.async_turn_off()

    assert ("set_onoff", 0x0030, False) in coordinator.calls


async def test_ctl_is_addressed_to_the_element_hosting_light_ctl(hass) -> None:
    """Light CTL Set goes to the CTL server's element, not the node address."""
    network = _split_element_network()
    # Drop the dedicated temperature element so turn_on falls back to CTL Set.
    node = network.nodes[0]
    node = replace(node, elements=node.elements[:2])
    light, coordinator = _light(replace(network, nodes=(node,)), unicast=0x0030)

    await light.async_turn_on(color_temp_kelvin=4000)

    call = next(c for c in coordinator.calls if c[0] == "set_ctl")
    assert call[1] == 0x0031


async def test_refresh_reads_each_model_on_its_own_element(hass) -> None:
    light, coordinator = _light(_split_element_network(), unicast=0x0030)

    await light.async_refresh_state()

    assert ("get_onoff", 0x0030) in coordinator.calls
    assert ("get_lightness", 0x0031) in coordinator.calls


async def test_setup_creates_a_light_for_lighting_on_a_secondary_element(
    hass,
) -> None:
    """Gating entity creation on element 0 hid such a node entirely.

    Capability detection already scans every element (``node.has_model``), so
    refusing to create the entity unless element 0 carried the server was an
    inconsistency, not a policy.
    """
    coordinator = FakeCoordinator(_element0_has_no_lighting_network())
    entry = _entry(coordinator)

    added: list = []
    await async_setup_entry(hass, entry, lambda ents: added.extend(ents))

    assert len(added) == 1
    # The identity stays the NODE address; only the addressing follows elements.
    assert added[0].unique_id == f"{MESH_UUID}_0040"


async def test_a_node_with_no_lighting_server_gets_no_entity(hass) -> None:
    """Widening the gate must not start inventing lights for every node."""
    node = Node(
        uuid="dead0000-0000-0000-0000-000000000000",
        unicast=0x0050,
        device_key=b"\x00" * 16,
        cid=0x07E9,
        name="Remote",
        # 0x1001 is the Generic OnOff *Client* — a remote, not a light.
        elements=(
            Element(
                index=0,
                unicast=0x0050,
                models=(Model(model_id=0x1001, bound_appkey_indexes=(0,)),),
            ),
        ),
    )
    coordinator = FakeCoordinator(replace(_fixture_network(), nodes=(node,)))
    entry = _entry(coordinator)

    added: list = []
    await async_setup_entry(hass, entry, lambda ents: added.extend(ents))

    assert added == []


async def test_setup_entry_marks_only_the_lamps_listed_in_the_option(hass) -> None:
    """The stored option, not the company identifier, decides who is mirrored.

    The fixture node is Häfele, so under the pre-0.5.1 rule it would be
    mirrored either way. Asserting it from the option means listing it and
    seeing the mirror, then not listing it and seeing the value pass through.
    """
    coordinator = FakeCoordinator(_fixture_network())
    added: list = []
    await async_setup_entry(
        hass,
        _entry(coordinator, {CONF_INVERTED_CTL: [UNICAST]}),
        lambda ents: added.extend(ents),
    )
    light = added[0]
    light.async_write_ha_state = lambda: None  # type: ignore[method-assign]

    await light.async_turn_on(color_temp_kelvin=4000)

    assert ("set_ctl_temperature", 0x000D, 5200) in coordinator.calls


async def test_setup_entry_leaves_a_lamp_absent_from_the_option_alone(hass) -> None:
    """Same node, same vendor, not listed: the Kelvin goes out untouched."""
    coordinator = FakeCoordinator(_fixture_network())
    added: list = []
    await async_setup_entry(
        hass,
        _entry(coordinator, {CONF_INVERTED_CTL: []}),
        lambda ents: added.extend(ents),
    )
    light = added[0]
    light.async_write_ha_state = lambda: None  # type: ignore[method-assign]

    await light.async_turn_on(color_temp_kelvin=4000)

    assert ("set_ctl_temperature", 0x000D, 4000) in coordinator.calls


# ------------------------------ reading the temperature, and the lamp's range


async def test_refresh_reads_the_colour_temperature(hass) -> None:
    """The last attribute that only ever reflected the last command.

    On/off and brightness have been read from the lamp since 0.2/0.3; colour
    temperature was still whatever Home Assistant last sent, so a change made
    from the vendor app or a wall remote never showed up.
    """
    light, coordinator = _light()
    coordinator.ctl_temperature = 3200

    await light.async_refresh_state()

    assert ("get_ctl_temperature", 0x000D) in coordinator.calls
    assert light.color_temp_kelvin == 3200


async def test_a_read_temperature_is_un_mirrored_for_display(hass) -> None:
    """A marked lamp reports the value it was SENT, which is the mirrored one.

    Showing it raw would display a wrong Kelvin on exactly the lamps the option
    exists for: ask for 2700, we send 6500, the lamp says 6500, and the UI would
    jump to 6500. The mirror is its own inverse, so the same reflection undoes it.
    """
    light, coordinator = _light(invert_ctl=True)
    coordinator.ctl_temperature = 6500  # what the lamp holds after a 2700 request

    await light.async_refresh_state()

    assert light.color_temp_kelvin == 2700


async def test_refresh_reads_the_range_and_exposes_it(hass) -> None:
    """The exposed limits stop being a guess once the lamp has answered."""
    light, coordinator = _light()
    coordinator.ctl_range = (2000, 7000)

    await light.async_refresh_state()

    assert ("get_ctl_temperature_range", UNICAST) in coordinator.calls
    assert light.min_color_temp_kelvin == 2000
    assert light.max_color_temp_kelvin == 7000


async def test_the_range_is_read_once_not_on_every_refresh(hass) -> None:
    """It is a property of the device, not a state.

    Asking again on every refresh would spend a mesh round trip per reconnect
    for an answer that cannot have changed.
    """
    light, coordinator = _light()
    coordinator.ctl_range = (2000, 7000)

    await light.async_refresh_state()
    await light.async_refresh_state()

    assert [c[0] for c in coordinator.calls].count("get_ctl_temperature_range") == 1


async def test_a_silent_range_leaves_the_default_standing(hass) -> None:
    """No answer must not collapse the exposed range to nothing."""
    light, coordinator = _light()
    coordinator.ctl_range = None

    await light.async_refresh_state()

    assert light.min_color_temp_kelvin == 2700
    assert light.max_color_temp_kelvin == 6500


async def test_the_full_model_span_is_no_answer(hass) -> None:
    """800..20000 K is the model's own limits, not what the lamp can do (#59).

    A Telink node answers exactly that while its lamp does 1800..10000 K.
    Exposing it lets an automation ask for 1000 K and get nothing sensible.
    """
    light, coordinator = _light()
    coordinator.ctl_range = (800, 20000)

    await light.async_refresh_state()

    assert light.min_color_temp_kelvin == 2700
    assert light.max_color_temp_kelvin == 6500


@pytest.mark.parametrize("ctl_range", [(800, 10000), (1800, 20000)])
async def test_one_model_limit_alone_is_still_an_answer(hass, ctl_range) -> None:
    """Only the exact pair says "I don't know"; anything narrower is believed."""
    light, coordinator = _light()
    coordinator.ctl_range = ctl_range

    await light.async_refresh_state()

    assert light.min_color_temp_kelvin == ctl_range[0]
    assert light.max_color_temp_kelvin == ctl_range[1]


async def test_the_mirror_pivots_on_the_range_that_was_read(hass) -> None:
    """The inversion is around the lamp's OWN midpoint, not an assumed one.

    2000 + 7000 - 3000 = 6000. Under the hard-coded 2700..6500 it would have
    been 6200 — the error the constants were quietly introducing on any lamp
    whose real range is not the typical tunable-white band.
    """
    light, coordinator = _light(invert_ctl=True)
    coordinator.ctl_range = (2000, 7000)
    await light.async_refresh_state()
    coordinator.calls.clear()

    await light.async_turn_on(color_temp_kelvin=3000)

    assert ("set_ctl_temperature", 0x000D, 6000) in coordinator.calls


async def test_a_lamp_whose_real_range_is_the_default_sends_what_it_always_sent(
    hass,
) -> None:
    """The "nothing changes on upgrade" guarantee, asserted rather than hoped.

    Reading the range only moves the mirror for lamps the constants were wrong
    about. A lamp that really is 2700..6500 — the typical tunable white — must
    put exactly the same bytes on the wire as it did in 0.5.1.
    """
    light, coordinator = _light(invert_ctl=True)
    coordinator.ctl_range = (2700, 6500)
    await light.async_refresh_state()
    coordinator.calls.clear()

    await light.async_turn_on(color_temp_kelvin=4000)

    assert ("set_ctl_temperature", 0x000D, 5200) in coordinator.calls


async def test_a_node_without_a_temperature_element_reads_through_light_ctl(
    hass,
) -> None:
    """Sending already falls back to Light CTL Set; reading has to match.

    Otherwise such a node would be written and never read — an asymmetry with
    no defensible explanation.
    """
    element0 = Element(
        index=0,
        unicast=0x0030,
        models=(
            Model(model_id=0x1000, bound_appkey_indexes=(0,)),
            Model(model_id=0x1300, bound_appkey_indexes=(0,)),
            Model(model_id=0x1303, bound_appkey_indexes=(0,)),
        ),
    )
    node = Node(
        uuid="99998888-7777-6666-5555-444433332222",
        unicast=0x0030,
        device_key=bytes(16),
        cid=0x07E9,
        name="CTL no temp element",
        elements=(element0,),
    )
    light, coordinator = _light(
        replace(_fixture_network(), nodes=(node,)), unicast=0x0030
    )
    coordinator.ctl_temperature = 3200

    await light.async_refresh_state()

    assert ("get_ctl", 0x0030) in coordinator.calls
    assert not any(c[0] == "get_ctl_temperature" for c in coordinator.calls)
    assert light.color_temp_kelvin == 3200


# ---------------------------------------------------------------------------
# A Set the node does not acknowledge must not become the state shown.
#
# 2026-09-10, David's network: the node had stopped applying commands while
# still answering reads. Google Assistant switched the lamp "on" at 20:26, the
# dashboard said on, the lamp stayed dark; a brightness of 40 % showed as 82 %
# because that is what the last Set had asked for. Not one line above debug
# said the node had answered nothing. The README promises "state is read, not
# assumed" — true of reads, false of every write that timed out. Same symptom
# on 2026-09-08. The cause in the node is not established; what the entity
# shows, and what the log says, are.


async def test_an_unacknowledged_turn_on_keeps_the_previous_state(hass, caplog) -> None:
    light, coordinator = _light()
    light._is_on = False
    coordinator.acknowledge = False

    with caplog.at_level("DEBUG"):
        await light.async_turn_on()

    assert ("set_onoff", UNICAST, True) in coordinator.calls
    assert light.is_on is False
    warned = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warned) == 1
    message = warned[0].getMessage()
    assert "did not acknowledge" in message
    # Nothing here has checked that the node still answers reads: a lamp
    # without power, or one dropping our messages (#61), gets this line too.
    assert "reads" not in message
    assert "has power" in message


async def test_an_unacknowledged_turn_off_keeps_the_lamp_on(hass) -> None:
    light, coordinator = _light()
    light._is_on = True
    coordinator.acknowledge = False

    await light.async_turn_off()

    assert light.is_on is True


async def test_an_unacknowledged_brightness_keeps_the_previous_one(hass) -> None:
    light, coordinator = _light()
    light._is_on = True
    light._brightness = 100
    coordinator.acknowledge = False

    await light.async_turn_on(brightness=200)

    assert light.brightness == 100
    assert light.is_on is True


async def test_an_unacknowledged_temperature_keeps_the_previous_one(hass) -> None:
    light, coordinator = _light()
    light._is_on = True
    light._color_temp_kelvin = 3000
    coordinator.acknowledge = False

    await light.async_turn_on(color_temp_kelvin=5000)

    assert light.color_temp_kelvin == 3000


async def test_an_unknown_state_stays_unknown_when_the_node_is_silent(hass) -> None:
    light, coordinator = _light()
    assert light.is_on is None
    coordinator.acknowledge = False

    await light.async_turn_on()

    assert light.is_on is None


async def test_the_lamp_answer_wins_over_the_command(hass, caplog) -> None:
    """A node that acknowledges with the opposite state is shown as it answered."""
    light, coordinator = _light()
    light._is_on = False
    coordinator.async_set_onoff = AsyncMock(return_value=False)

    with caplog.at_level("WARNING"):
        await light.async_turn_on()

    assert light.is_on is False
    assert any("answered off" in r.getMessage() for r in caplog.records)


async def test_an_acknowledged_temperature_is_shown_as_answered(hass) -> None:
    light, coordinator = _light()
    light._is_on = True
    coordinator.async_set_ctl_temperature = AsyncMock(return_value=4500)

    await light.async_turn_on(color_temp_kelvin=5000)

    assert light.color_temp_kelvin == 4500


async def test_unacknowledged_commands_warn_once_per_outage(hass, caplog) -> None:
    """One warning when the node goes silent, one info line when it answers again."""
    light, coordinator = _light()
    light._is_on = False
    coordinator.acknowledge = False

    with caplog.at_level("DEBUG"):
        for _ in range(3):
            await light.async_turn_on()
        coordinator.acknowledge = True
        await light.async_turn_on()
        coordinator.acknowledge = False
        await light.async_turn_off()

    records = [r for r in caplog.records if r.name.endswith(".light")]
    warnings = [r.getMessage() for r in records if r.levelname == "WARNING"]
    assert len(warnings) == 2  # the outage ended in between, so a second one
    infos = [r.getMessage() for r in records if r.levelname == "INFO"]
    assert len(infos) == 1
    assert "3 unacknowledged" in infos[0]


async def test_no_warning_while_the_mesh_is_unreachable(hass, caplog) -> None:
    """Unreachable is the coordinator's news; the entity must not repeat it."""
    light, coordinator = _light()
    coordinator.available = False
    coordinator.acknowledge = False
    light._is_on = False

    with caplog.at_level("DEBUG"):
        await light.async_turn_on()

    assert light.is_on is False
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


# ---------------------------------------------------------------------------
# One entity per node capped a multi-channel controller at its first output.
#
# ha-bluetooth-mesh#30, 2026-09-12: a Häfele 24 V box drives two LED strips,
# top and bottom of a mirror. Its export is ONE node with ten elements, two of
# which host a full lighting stack — the strips are its element 0 and element
# 1, addressed at the node's unicast and unicast+1. Only the first ever
# appeared in Home Assistant: nothing asked for the second.
#
# The rule is not "one entity per element": a single lamp is free to spread
# its models over several elements (see _split_element_network above, whose
# OnOff sits on element 0 and whose Lightness sits on element 1), and that is
# one light. What marks a separate output is its OWN Light Lightness server.


def _two_output_network(*, names=("Top", "Bottom")) -> Network:
    """One node, two outputs, each with its own full lighting stack."""
    node = Node(
        uuid="aaaabbbb-cccc-dddd-eeee-ffff00001111",
        unicast=0x0045,
        device_key=b"\x00" * 16,
        cid=0x07E9,
        name="Two Strip Box",
        elements=(
            Element(
                index=0,
                unicast=0x0045,
                name=names[0],
                models=(
                    Model(model_id=0x1000, bound_appkey_indexes=(0,)),
                    Model(model_id=0x1300, bound_appkey_indexes=(0,)),
                ),
            ),
            Element(
                index=1,
                unicast=0x0046,
                name=names[1],
                models=(
                    Model(model_id=0x1000, bound_appkey_indexes=(0,)),
                    Model(model_id=0x1300, bound_appkey_indexes=(0,)),
                ),
            ),
        ),
    )
    return replace(_fixture_network(), nodes=(node,))


async def _setup(hass, network):
    coordinator = FakeCoordinator(network)
    added: list = []
    await async_setup_entry(hass, _entry(coordinator), lambda e: added.extend(e))
    for light in added:
        light.async_write_ha_state = lambda: None  # type: ignore[method-assign]
    return added, coordinator


async def test_a_two_output_controller_gets_one_light_per_output(hass) -> None:
    added, _ = await _setup(hass, _two_output_network())

    assert [light.unique_id for light in added] == [
        f"{MESH_UUID}_0045",
        f"{MESH_UUID}_0046",
    ]


async def test_an_nrf_mesh_network_gives_its_lamp_and_not_the_phone(hass) -> None:
    """The exporting phone hosts a Generic OnOff Server of its own."""
    network = Network.from_connect_file(
        str(FIXTURE.with_name("sample.nrfmesh.json"))
    )

    added, _ = await _setup(hass, network)

    assert [light.unique_id for light in added] == [f"{network.identifier}_0003"]
    assert added[0].device_info["name"] == "Desk Lamp"
    assert added[0].supported_color_modes == {ColorMode.COLOR_TEMP}


async def test_the_first_output_keeps_the_identity_it_already_had(hass) -> None:
    """Element 0's address IS the node's, so nobody's entity is renamed."""
    added, _ = await _setup(hass, _two_output_network())

    assert added[0].unique_id == f"{MESH_UUID}_0045"


async def test_each_output_is_commanded_at_its_own_element(hass) -> None:
    added, coordinator = await _setup(hass, _two_output_network())

    await added[1].async_turn_on(brightness=128)

    assert [c for c in coordinator.calls if c[0] == "set_lightness"] == [
        ("set_lightness", 0x0046, pytest.approx(128 / 255, abs=1e-6))
    ]


async def test_the_outputs_of_one_controller_share_its_device(hass) -> None:
    """Two strips in one box are two entities on one device, not two boxes."""
    added, _ = await _setup(hass, _two_output_network())

    first, second = (light.device_info["identifiers"] for light in added)
    assert first == second == {(DOMAIN, f"{MESH_UUID}_0045")}


async def test_each_output_carries_the_name_it_was_given(hass) -> None:
    added, _ = await _setup(hass, _two_output_network())

    assert [light.name for light in added] == ["Top", "Bottom"]


async def test_an_unnamed_output_is_told_apart_by_its_address(hass) -> None:
    added, _ = await _setup(hass, _two_output_network(names=("", "")))

    assert [light.name for light in added] == ["Output 0045", "Output 0046"]


async def test_a_lamp_spread_over_several_elements_is_still_one_light(hass) -> None:
    """The regression this rule has to avoid.

    Element 0 hosts Generic OnOff, element 1 Light Lightness and Light CTL:
    one lamp, laid out across elements. Counting every element that answers an
    on/off opcode would split it into two half-lights, one of which could not
    dim and the other could not be switched on.
    """
    added, coordinator = await _setup(hass, _split_element_network())

    assert len(added) == 1
    await added[0].async_turn_off()
    assert ("set_onoff", 0x0030, False) in coordinator.calls


async def test_a_single_output_node_is_named_by_its_device_as_before(hass) -> None:
    """One lighting element: the entity takes the device's name, as it did."""
    added, _ = await _setup(hass, _fixture_network())

    assert added[0].name is None


# ---------------------------------------------------------------------------
# Mesh groups (ha-bluetooth-mesh#33): a room/group the vendor app already
# built. Sending one unacknowledged Set to the group address reaches every
# member at once instead of one unicast Set per entity in sequence, which is
# the "loop" marq24 saw toggling an HA light group over Oben/Unten.

GROUP_ADDR = 0xC028


def _two_output_network_with_group(*, names=("Top", "Bottom")) -> Network:
    """The #30 two-strip box, both outputs already subscribed to a group."""
    node = Node(
        uuid="aaaabbbb-cccc-dddd-eeee-ffff00001111",
        unicast=0x0045,
        device_key=b"\x00" * 16,
        cid=0x07E9,
        name="Two Strip Box",
        elements=(
            Element(
                index=0,
                unicast=0x0045,
                name=names[0],
                models=(
                    Model(
                        model_id=0x1000,
                        bound_appkey_indexes=(0,),
                        subscribe=(GROUP_ADDR,),
                    ),
                    Model(
                        model_id=0x1300,
                        bound_appkey_indexes=(0,),
                        subscribe=(GROUP_ADDR,),
                    ),
                ),
            ),
            Element(
                index=1,
                unicast=0x0046,
                name=names[1],
                models=(
                    Model(
                        model_id=0x1000,
                        bound_appkey_indexes=(0,),
                        subscribe=(GROUP_ADDR,),
                    ),
                    Model(
                        model_id=0x1300,
                        bound_appkey_indexes=(0,),
                        subscribe=(GROUP_ADDR,),
                    ),
                ),
            ),
        ),
    )
    base = replace(_fixture_network(), nodes=(node,))
    return replace(
        base,
        groups=(Group(id="g1", name="Garderobe", kind="group", address=GROUP_ADDR),),
    )


async def test_a_group_with_two_subscribed_outputs_gets_one_group_light(
    hass,
) -> None:
    added, _ = await _setup(hass, _two_output_network_with_group())

    groups = [light for light in added if isinstance(light, MeshGroupLight)]
    assert len(groups) == 1
    assert groups[0].name == "Garderobe"


async def test_group_light_unique_id_is_keyed_on_the_group_address(hass) -> None:
    added, _ = await _setup(hass, _two_output_network_with_group())

    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    assert group_light.unique_id == f"{MESH_UUID}_group_c028"


async def test_a_network_with_no_groups_creates_no_group_light(hass) -> None:
    added, _ = await _setup(hass, _two_output_network())

    assert not any(isinstance(light, MeshGroupLight) for light in added)


async def test_group_turn_on_sends_one_unacknowledged_set_to_the_group_address(
    hass,
) -> None:
    added, coordinator = await _setup(hass, _two_output_network_with_group())
    group_light = next(light for light in added if isinstance(light, MeshGroupLight))

    await group_light.async_turn_on(brightness=128)

    assert coordinator.sets == [
        ("set_group_lightness", GROUP_ADDR, pytest.approx(128 / 255, abs=1e-6))
    ]
    assert group_light.is_on is True
    assert group_light.brightness == pytest.approx(128, abs=1)


async def test_group_turn_on_updates_every_member_optimistically(hass) -> None:
    """The point of the group Set: both outputs show the change at once,

    without each entity sending its own unicast command (that sequential
    round trip is the "loop" ha-bluetooth-mesh#33 is about).
    """
    added, coordinator = await _setup(hass, _two_output_network_with_group())
    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    members = [light for light in added if isinstance(light, MeshLight)]

    await group_light.async_turn_on(brightness=255)

    for member in members:
        assert member.is_on is True
        assert member.brightness == 255
    # Only the ONE group Set went out — no per-member unicast Set.
    assert coordinator.sets == [
        ("set_group_lightness", GROUP_ADDR, pytest.approx(1.0, abs=1e-6))
    ]


async def test_group_turn_off_sends_one_unacknowledged_set(hass) -> None:
    added, coordinator = await _setup(hass, _two_output_network_with_group())
    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    members = [light for light in added if isinstance(light, MeshLight)]

    await group_light.async_turn_off()

    assert coordinator.calls == [("set_group_onoff", GROUP_ADDR, False)]
    assert group_light.is_on is False
    for member in members:
        assert member.is_on is False


async def test_group_light_mode_is_brightness_when_a_member_supports_it(
    hass,
) -> None:
    added, _ = await _setup(hass, _two_output_network_with_group())

    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    assert group_light.color_mode == ColorMode.BRIGHTNESS


# A group whose members all sit on one node belongs to that node's device;
# marq24's Garderobe is both strips of one box. A group spanning several nodes
# has no single device to claim it and stays device-less.

ROOM_ADDR = 0xC01F


def _two_nodes_network_with_group() -> Network:
    """Two single-output lamps on separate nodes, both subscribed to a group."""

    def lamp(unicast: int, name: str) -> Node:
        return Node(
            uuid=f"aaaabbbb-cccc-dddd-eeee-ffff0000{unicast:04x}",
            unicast=unicast,
            device_key=b"\x00" * 16,
            cid=0x07E9,
            name=name,
            elements=(
                Element(
                    index=0,
                    unicast=unicast,
                    name="",
                    models=(
                        Model(
                            model_id=0x1000,
                            bound_appkey_indexes=(0,),
                            subscribe=(GROUP_ADDR,),
                        ),
                        Model(
                            model_id=0x1300,
                            bound_appkey_indexes=(0,),
                            subscribe=(GROUP_ADDR,),
                        ),
                    ),
                ),
            ),
        )

    base = replace(_fixture_network(), nodes=(lamp(0x0010, "Hall"), lamp(0x0020, "Stairs")))
    return replace(
        base,
        groups=(Group(id="g1", name="Landing", kind="group", address=GROUP_ADDR),),
    )


def _two_groups_over_the_same_outputs() -> Network:
    """marq24's box: the Diele room and the Garderobe group, same two strips."""
    network = _two_output_network_with_group()
    node = network.nodes[0]
    elements = tuple(
        replace(
            element,
            models=tuple(
                replace(model, subscribe=(ROOM_ADDR, GROUP_ADDR))
                for model in element.models
            ),
        )
        for element in node.elements
    )
    return replace(
        network,
        nodes=(replace(node, elements=elements),),
        groups=(
            Group(id="r1", name="Diele", kind="room", address=ROOM_ADDR),
            Group(id="g1", name="Garderobe", kind="group", address=GROUP_ADDR),
        ),
    )


async def test_a_group_on_one_node_belongs_to_that_nodes_device(hass) -> None:
    added, _ = await _setup(hass, _two_output_network_with_group())

    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    assert group_light.device_info["identifiers"] == {(DOMAIN, f"{MESH_UUID}_0045")}


async def test_a_group_spanning_several_nodes_has_no_device(hass) -> None:
    added, _ = await _setup(hass, _two_nodes_network_with_group())

    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    assert group_light.device_info is None


async def test_a_group_shows_a_member_turned_on_directly(hass) -> None:
    """The group's state is its members', not the last thing it was told."""
    added, _ = await _setup(hass, _two_output_network_with_group())
    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    top = next(light for light in added if isinstance(light, MeshLight))

    await top.async_turn_on(brightness=200)

    assert group_light.is_on is True


async def test_a_room_follows_a_group_over_the_same_outputs(hass) -> None:
    """Diele showed off over two lit strips after Garderobe switched them on."""
    added, _ = await _setup(hass, _two_groups_over_the_same_outputs())
    room, group = (light for light in added if isinstance(light, MeshGroupLight))

    await group.async_turn_on(brightness=255)
    assert room.is_on is True
    assert room.brightness == 255

    await group.async_turn_off()
    assert room.is_on is False


async def test_a_group_is_off_only_when_every_member_is_off(hass) -> None:
    added, _ = await _setup(hass, _two_output_network_with_group())
    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    top, bottom = (light for light in added if isinstance(light, MeshLight))

    await top.async_turn_on()
    await bottom.async_turn_off()
    assert group_light.is_on is True

    await top.async_turn_off()
    assert group_light.is_on is False


async def test_a_group_with_no_member_known_yet_is_unknown(hass) -> None:
    added, _ = await _setup(hass, _two_output_network_with_group())

    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    assert group_light.is_on is None


async def test_a_member_changing_rewrites_the_group(hass) -> None:
    """Without this the dashboard keeps the group's stale state until touched."""
    added, _ = await _setup(hass, _two_output_network_with_group())
    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    top = next(light for light in added if isinstance(light, MeshLight))
    writes: list[None] = []
    group_light.async_write_ha_state = lambda: writes.append(None)
    group_light.hass = hass
    await group_light.async_added_to_hass()

    await top.async_turn_off()

    assert writes


async def test_a_removed_group_stops_listening(hass) -> None:
    added, _ = await _setup(hass, _two_output_network_with_group())
    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    top = next(light for light in added if isinstance(light, MeshLight))
    writes: list[None] = []
    group_light.async_write_ha_state = lambda: writes.append(None)
    group_light.hass = hass
    await group_light.async_added_to_hass()

    group_light._call_on_remove_callbacks()
    await top.async_turn_off()

    assert writes == []


async def test_a_disabled_member_does_not_stop_the_group_command(hass) -> None:
    """A member the user disabled was never added to Home Assistant.

    Every other test here stubs ``async_write_ha_state``, which is how this got
    through: on such a member the real one raises ("Attribute hass is None"),
    the group pushes its members' state BEFORE it sends, and so the group Set
    never left. Disabling a lamp to drive only its room is an ordinary thing to
    do, and it killed the room.
    """
    added, coordinator = await _setup(hass, _two_output_network_with_group())
    group_light = next(light for light in added if isinstance(light, MeshGroupLight))
    disabled, enabled = (light for light in added if isinstance(light, MeshLight))
    del disabled.async_write_ha_state  # back to Home Assistant's own
    assert disabled.hass is None

    await group_light.async_turn_on()

    assert coordinator.calls == [("set_group_onoff", GROUP_ADDR, True)]
    # The group renders its members, so the disabled one still has to count.
    assert disabled.is_on is True
    assert enabled.is_on is True
    assert group_light.is_on is True


def _hold_the_first_get(coordinator: FakeCoordinator) -> asyncio.Event:
    """Make ``async_get_onoff`` wait, as a real round trip over the slot does."""
    release = asyncio.Event()
    answer = coordinator.async_get_onoff

    async def slow_get_onoff(unicast: int) -> bool | None:
        await release.wait()
        return await answer(unicast)

    coordinator.async_get_onoff = slow_get_onoff  # type: ignore[method-assign]
    return release


async def test_a_second_notification_does_not_queue_a_second_read(hass) -> None:
    light, coordinator = _light()
    release = _hold_the_first_get(coordinator)
    light.hass = hass
    light.entity_id = "light.mesh_test"
    await light.async_added_to_hass()  # available: one read is now in flight

    light._handle_availability()
    release.set()
    await hass.async_block_till_done()

    assert coordinator.calls.count(("get_onoff", UNICAST)) == 1


async def test_removing_the_entity_cancels_the_read_in_flight(hass) -> None:
    """A background task outlives the config entry unless somebody cancels it.

    Left alone, a read still queued when the entry reloaded carried on against
    the coordinator that had just been stopped.
    """
    light, coordinator = _light()
    _hold_the_first_get(coordinator)
    light.hass = hass
    light.entity_id = "light.mesh_test"
    await light.async_added_to_hass()
    task = light._refresh_task
    assert task is not None and not task.done()

    await light.async_will_remove_from_hass()
    await hass.async_block_till_done()

    assert task.cancelled()
    assert coordinator.calls == []


def _mixed_group_network() -> Network:
    """A room over one dimmer and one on/off-only relay, both subscribed."""

    def node(unicast, uuid, name, model_ids):
        return Node(
            uuid=uuid,
            unicast=unicast,
            device_key=b"\x00" * 16,
            cid=0x07E9,
            name=name,
            elements=(
                Element(
                    index=0,
                    unicast=unicast,
                    name=name,
                    models=tuple(
                        Model(
                            model_id=model_id,
                            bound_appkey_indexes=(0,),
                            subscribe=(GROUP_ADDR,),
                        )
                        for model_id in model_ids
                    ),
                ),
            ),
        )

    dimmer = node(0x0045, "aaaabbbb-cccc-dddd-eeee-ffff00001111", "Dimmer", (0x1000, 0x1300))
    relay = node(0x0050, "aaaabbbb-cccc-dddd-eeee-ffff00002222", "Relay", (0x1000,))
    return replace(
        _fixture_network(),
        nodes=(dimmer, relay),
        groups=(Group(id="g1", name="Room", kind="group", address=GROUP_ADDR),),
    )


def _group_and_members(added):
    group = next(light for light in added if isinstance(light, MeshGroupLight))
    members = [light for light in added if isinstance(light, MeshLight)]
    return group, members


async def test_a_group_set_that_never_left_puts_the_members_back(hass) -> None:
    """No link, no lamp changed: the room must not show a change it never made.

    The members are pushed the new state before the Set goes out, so that the
    whole room moves at once. When there was no link to send it on, that
    push was the only thing that happened, and it stayed on screen over dark
    lamps. It is now undone, down to an ``unknown`` that stays unknown.
    """
    added, coordinator = await _setup(hass, _two_output_network_with_group())
    group, members = _group_and_members(added)
    members[0]._is_on, members[0]._brightness = False, 40
    before = [(m.is_on, m.brightness) for m in members]
    coordinator.group_link = False

    await group.async_turn_on(brightness=200)
    assert [(m.is_on, m.brightness) for m in members] == before

    await group.async_turn_off()
    assert [(m.is_on, m.brightness) for m in members] == before


async def test_a_mixed_group_switches_its_relays_on_before_dimming(hass) -> None:
    """A relay has no lightness server: a Lightness Set alone never reaches it.

    It was shown on all the same. The group now also sends Generic OnOff, and
    sends it first: the other way round, a dimmer already lit by the lightness
    would jump to its default level when OnOff arrived.
    """
    added, coordinator = await _setup(hass, _mixed_group_network())
    group, members = _group_and_members(added)
    dimmer = next(m for m in members if m.color_mode is not ColorMode.ONOFF)
    relay = next(m for m in members if m.color_mode is ColorMode.ONOFF)

    await group.async_turn_on(brightness=128)

    assert coordinator.sets == [
        ("set_group_onoff", GROUP_ADDR, True),
        ("set_group_lightness", GROUP_ADDR, pytest.approx(128 / 255, abs=1e-6)),
    ]
    assert dimmer.is_on is True and dimmer.brightness == 128
    assert relay.is_on is True and relay.brightness is None


async def test_a_group_of_dimmers_still_takes_a_single_set(hass) -> None:
    """The extra OnOff is for relays only; #33 was about ONE message."""
    added, coordinator = await _setup(hass, _two_output_network_with_group())
    group, _ = _group_and_members(added)

    await group.async_turn_on(brightness=128)

    assert [call[0] for call in coordinator.sets] == ["set_group_lightness"]


async def test_a_mixed_group_whose_dimming_did_not_leave_stays_lit(hass) -> None:
    """The OnOff that did leave lit every member; only the brightness is undone."""
    added, coordinator = await _setup(hass, _mixed_group_network())
    group, members = _group_and_members(added)
    dimmer = next(m for m in members if m.color_mode is not ColorMode.ONOFF)
    dimmer._is_on, dimmer._brightness = False, 40
    answers = iter([True, False])  # OnOff leaves, then the link is gone

    async def lightness_fails(group_address, level_0_1, **_):
        coordinator.calls.append(("set_group_lightness", group_address, level_0_1))
        return next(answers)

    async def onoff_leaves(group_address, on, **_):
        coordinator.calls.append(("set_group_onoff", group_address, on))
        return next(answers)

    coordinator.async_set_group_onoff = onoff_leaves  # type: ignore[method-assign]
    coordinator.async_set_group_lightness = lightness_fails  # type: ignore[method-assign]

    await group.async_turn_on(brightness=200)

    assert all(m.is_on is True for m in members)
    assert dimmer.brightness == 40


# Some lamps do not count lightness to 65535. LEDVANCE filament lamps stop at
# 50, and say so when asked for their range.


async def test_brightness_is_scaled_to_the_range_the_lamp_reports(hass) -> None:
    """Sent and read back on the lamp's scale, so the slider stays put."""
    light, coordinator = _light()
    coordinator.lightness_range = (1, 50)
    coordinator.lightness = 25

    await light.async_refresh_state()
    assert light.brightness == 128

    for brightness, lightness in ((255, 50), (128, 25), (13, 3), (1, 1)):
        coordinator.calls.clear()
        await light.async_turn_on(brightness=brightness)
        [(_, _, level)] = coordinator.calls
        assert round(level * 0xFFFF) == lightness
        assert light.brightness == round(lightness / 50 * 255)


async def test_an_off_lamp_is_asked_for_its_lightness_range_once(hass) -> None:
    """The first command may be the brightness that switches it on."""
    light, coordinator = _light()
    coordinator.onoff = False
    coordinator.lightness_range = (1, 50)

    await light.async_refresh_state()
    await light.async_refresh_state()

    assert light.lightness_max == 50
    assert [c[0] for c in coordinator.calls].count("get_lightness_range") == 1


async def test_a_lamp_without_a_lightness_range_keeps_the_full_scale(hass) -> None:
    """Silence is retried, in case it was a lost message, but not forever."""
    light, coordinator = _light()

    for _ in range(5):
        await light.async_refresh_state()
    assert [c[0] for c in coordinator.calls].count("get_lightness_range") == 3

    for brightness in range(256):
        assert round(light.brightness_to_level(brightness) * 0xFFFF) == brightness * 257


async def test_a_lamp_powered_after_startup_is_asked_before_its_first_brightness(
    hass,
) -> None:
    """However often it was commanded while it had no power."""
    light, coordinator = _light()
    coordinator.onoff = None
    coordinator.acknowledge = False
    await light.async_refresh_state()
    for _ in range(5):
        await light.async_turn_on(brightness=128)

    coordinator.onoff = False
    coordinator.acknowledge = True
    coordinator.lightness_range = (1, 50)
    coordinator.calls.clear()
    await light.async_turn_on(brightness=128)

    [(_, _, level)] = coordinator.sets
    assert round(level * 0xFFFF) == 25
    assert light.brightness == 128


async def test_light_ctl_set_carries_a_lightness_on_the_lamps_scale(hass) -> None:
    """A temperature alone carries one too, on a node without its own element."""
    light, coordinator = _light(_standard_ctl_network(), unicast=0x0040)
    coordinator.lightness_range = (1, 50)

    await light.async_turn_on(color_temp_kelvin=4000)

    [(name, _, level, _)] = coordinator.sets
    assert name == "set_ctl"
    assert round(level * 0xFFFF) == 50


async def test_a_powered_lamp_that_gives_no_range_is_not_asked_forever(hass) -> None:
    light, coordinator = _light()

    for _ in range(5):
        await light.async_turn_on(brightness=128)

    assert [c[0] for c in coordinator.calls].count("get_lightness_range") == 3


async def test_a_group_asks_its_members_before_their_first_brightness(hass) -> None:
    added, coordinator = await _setup(hass, _two_output_network_with_group())
    group, _ = _group_and_members(added)
    coordinator.lightness_range = (1, 50)

    await group.async_turn_on(brightness=128)
    await group.async_turn_on(brightness=128)

    assert [(c[0], round(c[2] * 0xFFFF)) for c in coordinator.sets] == [
        ("set_group_lightness", 25)
    ] * 2
    assert [c[0] for c in coordinator.calls].count("get_lightness_range") == 2


async def test_a_group_sharing_a_short_scale_takes_a_single_set(hass) -> None:
    added, coordinator = await _setup(hass, _two_output_network_with_group())
    group, members = _group_and_members(added)
    for member in members:
        member.lightness_max = 50

    await group.async_turn_on(brightness=128)

    [(name, address, level)] = coordinator.sets
    assert (name, address) == ("set_group_lightness", GROUP_ADDR)
    assert round(level * 0xFFFF) == 25


async def test_a_group_of_different_scales_asks_each_member_in_its_own(hass) -> None:
    """One lightness on the wire would be dim for one lamp and full for the other."""
    added, coordinator = await _setup(hass, _two_output_network_with_group())
    group, members = _group_and_members(added)
    members[0].lightness_max = 50

    await group.async_turn_on(brightness=128, transition=2)

    assert [(c[0], c[1], round(c[2] * 0xFFFF)) for c in coordinator.sets] == [
        ("set_lightness", 0x0045, 25),
        ("set_lightness", 0x0046, 128 * 257),
    ]
    assert coordinator.transitions == [2, 2]
    assert group.is_on is True


# A group of colour-temperature lamps offers colour temperature too. There is
# no group Set for it: each member is sent its own, so that a lamp marked as
# inverted still gets the mirrored value it needs.


def _ctl_group_network(*, second_has_ctl: bool = True) -> Network:
    """Two lamps on separate nodes, subscribed to one group; both CTL unless told."""

    def lamp(unicast: int, model_ids: tuple[int, ...]) -> Node:
        return Node(
            uuid=f"aaaabbbb-cccc-dddd-eeee-ffff0000{unicast:04x}",
            unicast=unicast,
            device_key=b"\x00" * 16,
            cid=0x07E9,
            name=f"Lamp {unicast:04x}",
            elements=(
                Element(
                    index=0,
                    unicast=unicast,
                    name="",
                    models=tuple(
                        Model(
                            model_id=model_id,
                            bound_appkey_indexes=(0,),
                            subscribe=(GROUP_ADDR,),
                        )
                        for model_id in model_ids
                    ),
                ),
            ),
        )

    second = (0x1000, 0x1300, 0x1303) if second_has_ctl else (0x1000, 0x1300)
    return replace(
        _fixture_network(),
        nodes=(lamp(0x0010, (0x1000, 0x1300, 0x1303)), lamp(0x0020, second)),
        groups=(Group(id="g1", name="Kitchen", kind="group", address=GROUP_ADDR),),
    )


async def test_a_group_of_colour_temperature_lamps_offers_colour_temperature(
    hass,
) -> None:
    added, _ = await _setup(hass, _ctl_group_network())
    group, _ = _group_and_members(added)

    assert group.supported_color_modes == {ColorMode.COLOR_TEMP}


async def test_a_group_with_one_lamp_without_temperature_offers_brightness(
    hass,
) -> None:
    """A temperature the group shows would be one that lamp never took."""
    added, _ = await _setup(hass, _ctl_group_network(second_has_ctl=False))
    group, _ = _group_and_members(added)

    assert group.supported_color_modes == {ColorMode.BRIGHTNESS}


async def test_a_colour_temperature_group_still_dims_with_one_group_set(
    hass,
) -> None:
    added, coordinator = await _setup(hass, _ctl_group_network())
    group, _ = _group_and_members(added)

    await group.async_turn_on(brightness=128)

    assert coordinator.sets == [
        ("set_group_lightness", GROUP_ADDR, pytest.approx(128 / 255, abs=1e-6))
    ]


async def test_a_group_temperature_reaches_each_member_mirrored_where_marked(
    hass,
) -> None:
    coordinator = FakeCoordinator(_ctl_group_network())
    added: list = []
    await async_setup_entry(
        hass,
        _entry(coordinator, {CONF_INVERTED_CTL: [0x0020]}),
        lambda ents: added.extend(ents),
    )
    for light in added:
        light.async_write_ha_state = lambda: None  # type: ignore[method-assign]
    group, members = _group_and_members(added)

    await group.async_turn_on(color_temp_kelvin=4000)

    # One group OnOff lights them together; no member sends an OnOff of its own.
    assert [(call[0], call[1], call[-1]) for call in coordinator.sets] == [
        ("set_group_onoff", GROUP_ADDR, True),
        ("set_ctl", 0x0010, 4000),
        ("set_ctl", 0x0020, 5200),
    ]
    assert group.color_temp_kelvin == 4000
    assert [m.color_temp_kelvin for m in members] == [4000, 4000]


@pytest.mark.parametrize(
    "command",
    [{"color_temp_kelvin": 3000}, {"color_temp_kelvin": 3000, "brightness": 128}],
)
async def test_a_group_set_that_never_left_sends_no_member_a_temperature(
    hass, command
) -> None:
    """No lamp moved, so none is sent a temperature either.

    Each member, rolled back to off, would send its own OnOff and then its
    temperature, one lamp after the other: the sequential round trip #33 removed.
    """
    added, coordinator = await _setup(hass, _ctl_group_network())
    group, _ = _group_and_members(added)
    coordinator.group_link = False

    await group.async_turn_on(**command)

    assert len(coordinator.sets) == 1
    assert coordinator.sets[0][0] in ("set_group_onoff", "set_group_lightness")


async def test_a_group_offers_only_the_range_every_member_reaches(hass) -> None:
    added, _ = await _setup(hass, _ctl_group_network())
    group, (first, second) = _group_and_members(added)
    first._attr_min_color_temp_kelvin, first._attr_max_color_temp_kelvin = 2200, 6500
    second._attr_min_color_temp_kelvin, second._attr_max_color_temp_kelvin = 2700, 5000

    assert (group.min_color_temp_kelvin, group.max_color_temp_kelvin) == (2700, 5000)


async def test_a_group_shows_the_average_temperature_of_its_lit_members(
    hass,
) -> None:
    added, _ = await _setup(hass, _ctl_group_network())
    group, (first, second) = _group_and_members(added)
    first._is_on, first._color_temp_kelvin = True, 3000
    second._is_on, second._color_temp_kelvin = True, 4000
    assert group.color_temp_kelvin == 3500

    second._is_on = False
    assert group.color_temp_kelvin == 3000


# ---------------------------------------------------------------------------
# Transitions


def test_only_a_light_that_dims_offers_a_transition() -> None:
    """A relay has nothing to fade; Home Assistant then drops the parameter."""
    dimmable, _ = _light()
    relay, _ = _light(_onoff_only_network(), 0x0020)

    assert dimmable.supported_features == LightEntityFeature.TRANSITION
    assert relay.supported_features == LightEntityFeature(0)


async def test_a_transition_goes_with_every_set_of_a_turn_on() -> None:
    light, coordinator = _light()

    await light.async_turn_on(brightness=128, color_temp_kelvin=4000, transition=5.0)

    assert [c[0] for c in coordinator.sets] == ["set_lightness", "set_ctl_temperature"]
    assert coordinator.transitions == [5.0, 5.0]


async def test_a_bare_turn_on_and_a_turn_off_carry_the_transition() -> None:
    light, coordinator = _light()

    await light.async_turn_on(transition=3.0)
    await light.async_turn_off(transition=4.0)

    assert [c[0] for c in coordinator.calls] == ["set_onoff", "set_onoff"]
    assert coordinator.transitions == [3.0, 4.0]


async def test_without_a_transition_the_lamp_keeps_its_own_default() -> None:
    light, coordinator = _light()

    await light.async_turn_on(brightness=128)
    await light.async_turn_off()

    assert coordinator.transitions == [None, None]


async def test_a_group_fades_all_its_members(hass) -> None:
    added, coordinator = await _setup(hass, _two_output_network_with_group())
    group = next(light for light in added if isinstance(light, MeshGroupLight))
    for light in added:
        light.async_write_ha_state = lambda: None
    coordinator.transitions.clear()

    await group.async_turn_on(brightness=128, transition=2.0)
    await group.async_turn_off(transition=6.0)

    assert group.supported_features == LightEntityFeature.TRANSITION
    assert coordinator.transitions == [2.0, 6.0]
