"""Tests for the MeshNetwork (.connect import) parsing model.

Loads a SANITIZED, FABRICATED ThingOS ``.connect`` export (no real keys) and
asserts the parsed Network / Node / Element / Model structure. See
``tests/fixtures/sample.connect.json``.
"""

import json
import os

import pytest

from btmesh.network_model import (
    Element,
    Model,
    Network,
    NetworkModelError,
    Node,
)

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "sample.connect.json")

NET_KEY = bytes.fromhex("00112233445566778899aabbccddeeff")
APP_KEY = bytes.fromhex("0f0e0d0c0b0a09080706050403020100")
DEVICE_KEY = bytes.fromhex("112233445566778899aabbccddeeff00")


def test_from_connect_file_keys_and_network_metadata():
    net = Network.from_connect_file(FIXTURE)
    assert net.name == "Fabricated Test Mesh"
    assert net.uuid == "0F0E0D0C-0B0A-0908-0706-050403020100"
    assert net.net_key == NET_KEY
    assert net.net_key_index == 0
    assert net.app_key == APP_KEY
    assert net.app_key_index == 0
    assert net.iv_index == 0  # absent in .connect → default 0


def test_from_connect_file_single_node_fields():
    net = Network.from_connect_file(FIXTURE)
    assert len(net.nodes) == 1
    node = net.nodes[0]
    assert isinstance(node, Node)
    assert node.unicast == 0x000C
    assert node.device_key == DEVICE_KEY
    assert node.cid == 0x07E9
    assert node.name == "Test Lamp"
    assert node.uuid == "AABBCCDD-EEFF-0011-2233-445566778899"


def test_node_has_model():
    node = Network.from_connect_file(FIXTURE).nodes[0]
    assert node.has_model(0x1000) is True
    assert node.has_model(0x1300) is True
    assert node.has_model(0x9999) is False


def test_element_for_model_primary():
    node = Network.from_connect_file(FIXTURE).nodes[0]
    elem = node.element_for_model(0x1000)
    assert isinstance(elem, Element)
    assert elem.index == 0
    assert elem.unicast == 0x000C  # primary element == node unicast


def test_element_for_model_secondary():
    node = Network.from_connect_file(FIXTURE).nodes[0]
    elem = node.element_for_model(0x1001)
    assert elem is not None
    # 0x1001 lives on element 1 (first match) → node_unicast + 1
    assert elem.unicast == 0x000D
    assert elem.unicast in (0x000D, 0x000E)


def test_element_for_model_missing_returns_none():
    node = Network.from_connect_file(FIXTURE).nodes[0]
    assert node.element_for_model(0x9999) is None


def test_element_unicast_offsets():
    node = Network.from_connect_file(FIXTURE).nodes[0]
    assert [e.unicast for e in node.elements] == [0x000C, 0x000D, 0x000E]
    assert [e.index for e in node.elements] == [0, 1, 2]


def test_vendor_model_parsed():
    node = Network.from_connect_file(FIXTURE).nodes[0]
    elem0 = node.elements[0]
    vendor = next(m for m in elem0.models if m.model_id == 0x07E91000)
    assert isinstance(vendor, Model)
    assert vendor.is_vendor is True
    assert vendor.bound_appkey_indexes == (0,)
    # A SIG model on the same element is not vendor.
    sig = next(m for m in elem0.models if m.model_id == 0x1000)
    assert sig.is_vendor is False


def test_element_has_model():
    node = Network.from_connect_file(FIXTURE).nodes[0]
    assert node.elements[0].has_model(0x1300) is True
    assert node.elements[0].has_model(0x1001) is False
    assert node.elements[1].has_model(0x1001) is True


def test_from_connect_accepts_dict():
    with open(FIXTURE, encoding="utf-8") as fh:
        data = json.load(fh)
    net = Network.from_connect(data)
    assert net.nodes[0].unicast == 0x000C


def test_malformed_empty_dict_raises():
    with pytest.raises(NetworkModelError):
        Network.from_connect({})


def test_bad_hex_key_raises():
    with open(FIXTURE, encoding="utf-8") as fh:
        data = json.load(fh)
    data["netKeys"][0]["key"] = "not-hex-zz"
    with pytest.raises(NetworkModelError):
        Network.from_connect(data)


def test_missing_nodes_raises():
    with open(FIXTURE, encoding="utf-8") as fh:
        data = json.load(fh)
    del data["nodes"]
    with pytest.raises(NetworkModelError):
        Network.from_connect(data)


def test_name_fallback_to_tos_node_type():
    with open(FIXTURE, encoding="utf-8") as fh:
        data = json.load(fh)
    data["nodes"][0]["tos_devices"] = []
    net = Network.from_connect(data)
    assert net.nodes[0].name == "com.example.fabricated.testlamp.v1"


# ------------------------------------------------- tolerant node parsing


def _connect_doc(nodes):
    return {
        "meshName": "T",
        "meshUUID": "u",
        "netKeys": [{"key": "7dd7364cd842ad18c17c2b820c84c3d6", "index": 0}],
        "appKeys": [{"key": "63964771734fbd76e3b40519d1d94a48", "index": 0}],
        "nodes": nodes,
    }


_GOOD_NODE = {
    "UUID": "n1",
    "unicastAddress": "000C",
    "deviceKey": "9d6dd0e96eb25dc19a40ed9914f8f03f",
    "cid": "07E9",
    "elements": [{"index": 0, "models": [{"modelId": "1000", "bind": [0]}]}],
}


def test_one_unparseable_node_does_not_sink_the_whole_import():
    """A single odd entry used to make the entire network unusable.

    Exports are written by another vendor's app; one node missing a field it
    never promised (a provisioner record, a firmware quirk) would raise, the
    config flow would answer a flat "not a valid export", and there was no way
    to tell which node was at fault. The usable nodes are what matter.
    """
    doc = _connect_doc([_GOOD_NODE, {"UUID": "broken"}])

    network = Network.from_connect(doc)

    assert len(network.nodes) == 1
    assert network.nodes[0].unicast == 0x000C


def test_keys_are_still_a_hard_failure():
    """Without keys there is no network at all — that must still raise."""
    doc = _connect_doc([_GOOD_NODE])
    del doc["netKeys"]
    with pytest.raises(NetworkModelError):
        Network.from_connect(doc)


def test_a_document_whose_every_node_is_broken_still_raises():
    """Silently importing an empty network would look like success."""
    doc = _connect_doc([{"UUID": "broken"}, {"UUID": "also-broken"}])
    with pytest.raises(NetworkModelError):
        Network.from_connect(doc)


def test_an_export_with_no_nodes_at_all_is_accepted():
    """An empty list is a legitimate (if useless) network, not a parse error."""
    assert Network.from_connect(_connect_doc([])).nodes == ()


# ---------------------------------------------- application-key resolution

_APP_KEY_0 = "63964771734fbd76e3b40519d1d94a48"
_APP_KEY_1 = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"


def _doc(nodes, app_keys=None):
    """A connect document with an explicit ``appKeys`` list."""
    doc = _connect_doc(nodes)
    if app_keys is not None:
        doc["appKeys"] = app_keys
    return doc


def _node(unicast, elements):
    return {
        "UUID": f"n{unicast}",
        "unicastAddress": f"{unicast:04X}",
        "deviceKey": "9d6dd0e96eb25dc19a40ed9914f8f03f",
        "cid": "07E9",
        "elements": elements,
    }


def test_app_keys_lists_every_key_in_the_export():
    """Only the first key used to survive parsing; a network can hold several."""
    network = Network.from_connect(
        _doc(
            [_GOOD_NODE],
            [
                {"key": _APP_KEY_0, "index": 0, "name": "First"},
                {"key": _APP_KEY_1, "index": 4, "name": "Second"},
            ],
        )
    )

    assert [(k.index, k.name) for k in network.app_keys] == [
        (0, "First"),
        (4, "Second"),
    ]
    assert network.app_keys[1].key == bytes.fromhex(_APP_KEY_1)


def test_app_key_and_index_still_name_the_first_key():
    """The historical fields keep their meaning: resolution is explicit."""
    network = Network.from_connect(
        _doc(
            [_GOOD_NODE],
            [{"key": _APP_KEY_0, "index": 0}, {"key": _APP_KEY_1, "index": 4}],
        )
    )

    assert network.app_key == bytes.fromhex(_APP_KEY_0)
    assert network.app_key_index == 0


def test_app_key_for_models_follows_what_the_models_bind():
    """The key we encrypt with must be the one the target models are bound to.

    Taking ``appKeys[0]`` blindly encrypts under an AppKey the lamp's lighting
    models never bound: the AID does not match, the node discards the message
    at the upper transport layer, and nothing is heard back.
    """
    node = _node(0x000C, [{"index": 0, "models": [{"modelId": "1300", "bind": [4]}]}])
    network = Network.from_connect(
        _doc(
            [node],
            [{"key": _APP_KEY_0, "index": 0}, {"key": _APP_KEY_1, "index": 4}],
        )
    )

    resolved = network.app_key_for_models([0x1300])

    assert resolved.index == 4
    assert resolved.key == bytes.fromhex(_APP_KEY_1)


def test_app_key_for_models_ignores_models_we_do_not_drive():
    """A remote's client models may bind another key; they must not sway it."""
    lamp = _node(0x000C, [{"index": 0, "models": [{"modelId": "1300", "bind": [0]}]}])
    remote = _node(
        0x0020,
        [
            {"index": 0, "models": [{"modelId": "1001", "bind": [4]}]},
            {"index": 1, "models": [{"modelId": "1001", "bind": [4]}]},
            {"index": 2, "models": [{"modelId": "1001", "bind": [4]}]},
        ],
    )
    network = Network.from_connect(
        _doc(
            [lamp, remote],
            [{"key": _APP_KEY_0, "index": 0}, {"key": _APP_KEY_1, "index": 4}],
        )
    )

    assert network.app_key_for_models([0x1300]).index == 0


def test_app_key_for_models_falls_back_to_the_first_key():
    """No binding at all (or an index the export has no key for) → the first."""
    node = _node(0x000C, [{"index": 0, "models": [{"modelId": "1300", "bind": []}]}])
    network = Network.from_connect(
        _doc(
            [node],
            [{"key": _APP_KEY_0, "index": 0}, {"key": _APP_KEY_1, "index": 4}],
        )
    )

    assert network.app_key_for_models([0x1300]).index == 0


def test_bound_app_key_indexes_reports_what_the_export_asks_for():
    """So a caller can say *why* it could not honour the binding."""
    node = _node(0x000C, [{"index": 0, "models": [{"modelId": "1300", "bind": [7]}]}])
    network = Network.from_connect(_doc([node]))

    assert network.bound_app_key_indexes([0x1300]) == (7,)
    # ...and with no key for index 7 the resolution still yields a usable key.
    assert network.app_key_for_models([0x1300]).index == 0


# ------------------------------------------------------ source addressing


def test_unicast_addresses_covers_every_element_not_just_the_node():
    node = _node(
        0x000C,
        [
            {"index": 0, "models": []},
            {"index": 1, "models": []},
            {"index": 2, "models": []},
        ],
    )
    network = Network.from_connect(_doc([node]))

    assert network.unicast_addresses() == frozenset({0x000C, 0x000D, 0x000E})


def test_free_unicast_keeps_the_preferred_address_when_it_is_free():
    network = Network.from_connect(_doc([_GOOD_NODE]))

    assert network.free_unicast(0x7FFF) == 0x7FFF


def test_free_unicast_steps_past_an_address_the_export_already_owns():
    """Transmitting from an address another node owns is silently fatal.

    The node's replay protection holds a sequence number for that address; ours
    starts far below it, so every message we send is discarded and no Status
    ever comes back — with nothing in any log to say so.
    """
    node = _node(0x7FFE, [{"index": 0, "models": []}, {"index": 1, "models": []}])
    network = Network.from_connect(_doc([node]))

    # 0x7FFF is element 1 of that node, 0x7FFE is element 0 → first free below.
    assert network.free_unicast(0x7FFF) == 0x7FFD


def test_free_unicast_rejects_an_address_outside_the_unicast_range():
    network = Network.from_connect(_doc([]))

    with pytest.raises(NetworkModelError):
        network.free_unicast(0xC000)  # a group address, not a unicast


# ---------------------------------------------------------------------------
# A controller with several outputs drives one element per output, and the
# export names them: each `tos_devices` entry that owns physical ports carries
# the `meshAddress` of the element it drives and the name the user gave it.
# Reported 2026-09-12 (ha-bluetooth-mesh#30): a box driving two LED strips.


def _doc_with_devices(tos_devices, extra_element_models=("1300", "1000")):
    """The fixture, with a second lighting element and the given tos_devices."""
    with open(FIXTURE, encoding="utf-8") as handle:
        doc = json.load(handle)
    node = doc["nodes"][0]
    node["tos_devices"] = tos_devices
    node["elements"].insert(
        1,
        {
            "index": 1,
            "models": [
                {"modelId": mid, "bind": [0]} for mid in extra_element_models
            ],
        },
    )
    for index, element in enumerate(node["elements"]):
        element["index"] = index
    return doc


def test_an_element_is_named_after_the_output_that_drives_it():
    doc = _doc_with_devices(
        [
            {"name": "Controller", "meshAddress": 12, "boxConfigurationSettings": []},
            {"name": "Top", "meshAddress": 12, "ports": [0]},
            {"name": "Bottom", "meshAddress": 13, "ports": [1]},
        ]
    )
    node = Network.from_connect(doc).nodes[0]

    assert node.elements[0].name == "Top"
    assert node.elements[1].name == "Bottom"


def test_the_controller_entry_does_not_name_an_element():
    """It shares element 0's address but drives no port of its own.

    Matching on ``meshAddress`` alone would let the box's own entry name the
    first output, which is how a two-strip box ends up called MyHomeIsCool.
    """
    doc = _doc_with_devices(
        [
            {"name": "Controller", "meshAddress": 12, "boxConfigurationSettings": []},
            {"name": "Bottom", "meshAddress": 13, "ports": [1]},
        ]
    )
    node = Network.from_connect(doc).nodes[0]

    assert node.elements[0].name == ""
    assert node.elements[1].name == "Bottom"


def test_an_element_nobody_claims_has_no_name():
    node = Network.from_connect_file(FIXTURE).nodes[0]

    assert [element.name for element in node.elements] == ["", "", ""]


def test_elements_for_model_returns_every_host_in_order():
    doc = _doc_with_devices([])
    node = Network.from_connect(doc).nodes[0]

    assert [e.unicast for e in node.elements_for_model(0x1300)] == [0x000C, 0x000D]
    assert [e.unicast for e in node.elements_for_model(0x1306)] == [0x000E]
    assert node.elements_for_model(0x1234) == ()


# ---------------------------------------------------------------------------
# Mesh groups (ha-bluetooth-mesh#33): the vendor app already subscribes a
# model to a group address when the user builds a room/group in it — the
# `.connect` export just needs reading, no Config Model Subscription of our
# own. `tos_groups` (ThingOS) names the group; each model's own `subscribe`
# list says which elements the app already wired to it.


def test_model_subscribe_parses_hex_group_addresses():
    node = _node(
        0x000C,
        [
            {
                "index": 0,
                "models": [
                    {"modelId": "1300", "bind": [0], "subscribe": ["C002", "C028"]}
                ],
            }
        ],
    )
    network = Network.from_connect(_doc([node]))

    assert network.nodes[0].elements[0].models[0].subscribe == (0xC002, 0xC028)


def test_model_subscribe_defaults_to_empty_when_absent():
    node = _node(0x000C, [{"index": 0, "models": [{"modelId": "1000", "bind": [0]}]}])
    network = Network.from_connect(_doc([node]))

    assert network.nodes[0].elements[0].models[0].subscribe == ()


def test_groups_parsed_from_tos_groups_skips_the_internal_all_group():
    doc = _doc([_GOOD_NODE])
    doc["tos_groups"] = [
        {
            "id": "AAA",
            "type": "all",
            "name": "TOS_Internal_All",
            "multicastAddress": 49154,
        },
        {"id": "BBB", "type": "room", "name": "Diele", "multicastAddress": 49183},
        {
            "id": "CCC",
            "type": "group",
            "name": "Garderobe",
            "multicastAddress": 49192,
        },
    ]

    network = Network.from_connect(doc)

    assert [(g.name, g.kind, g.address) for g in network.groups] == [
        ("Diele", "room", 0xC01F),
        ("Garderobe", "group", 0xC028),
    ]


def test_groups_defaults_to_empty_without_tos_groups():
    network = Network.from_connect(_doc([_GOOD_NODE]))

    assert network.groups == ()


def test_iv_index_accepts_hex_string():
    """Telink's SIG Mesh app writes ivIndex as "00000000", not as a number.

    ThingOS writes a JSON number and the Mesh Configuration Database schema
    agrees, so the integer path must keep working too — hence both assertions.
    """
    with open(FIXTURE, encoding="utf-8") as fh:
        data = json.load(fh)

    data["ivIndex"] = "0000000c"
    assert Network.from_connect(data).iv_index == 12

    data["ivIndex"] = 12
    assert Network.from_connect(data).iv_index == 12


def test_iv_index_rejects_nonsense():
    with open(FIXTURE, encoding="utf-8") as fh:
        data = json.load(fh)
    data["ivIndex"] = "not-hex-zz"
    with pytest.raises(NetworkModelError):
        Network.from_connect(data)


# ------------------------------------------------- keys never reach a message

# Synthetic, like every key in this file.
_SECRET = "7dd7364cd842ad18c17c2b820c84c3d6"


@pytest.mark.parametrize(
    "damage",
    [
        lambda key: key[:-1],  # one character lost in the paste
        lambda key: key[:10] + "z" + key[11:],  # one character mangled
    ],
)
def test_a_damaged_net_key_is_not_echoed_in_the_error(damage):
    """The parser's message is shown in the form, on the card and in the log.

    It used to quote the value it could not decode. For a key one character
    short that is the whole key but one character, in a log file people attach
    to issues.
    """
    doc = _connect_doc([_GOOD_NODE])
    doc["netKeys"][0]["key"] = damage(_SECRET)

    with pytest.raises(NetworkModelError) as raised:
        Network.from_connect(doc)

    message = str(raised.value)
    assert _SECRET[:8] not in message
    assert _SECRET[-8:] not in message
    assert "netKeys[0].key" in message


def test_a_damaged_app_key_is_not_echoed_in_the_error():
    doc = _connect_doc([_GOOD_NODE])
    doc["appKeys"][0]["key"] = _SECRET[:-1]

    with pytest.raises(NetworkModelError) as raised:
        Network.from_connect(doc)

    assert _SECRET[:8] not in str(raised.value)


def test_a_damaged_device_key_is_not_echoed_in_the_log(caplog):
    """A node with a bad deviceKey is skipped, and the reason is logged."""
    broken = dict(_GOOD_NODE, UUID="n2", deviceKey=_SECRET[:-1])

    with caplog.at_level("WARNING"):
        network = Network.from_connect(_connect_doc([_GOOD_NODE, broken]))

    assert len(network.nodes) == 1
    assert "n2" in caplog.text
    assert _SECRET[:8] not in caplog.text


# ------------------------------------------------------ lengths and ranges


@pytest.mark.parametrize("length", [8, 15, 17, 32])
def test_a_net_key_of_the_wrong_length_is_refused(length):
    """k2 and k3 take any length, so a short key used to import "fine".

    The Network ID derived from it matched nothing on air, and the only sign
    was a proxy that never became reachable.
    """
    doc = _connect_doc([_GOOD_NODE])
    doc["netKeys"][0]["key"] = "ab" * length

    with pytest.raises(NetworkModelError, match="16 bytes"):
        Network.from_connect(doc)


def test_an_app_key_of_the_wrong_length_is_refused():
    """It used to import, then raise ValueError on every command."""
    doc = _connect_doc([_GOOD_NODE])
    doc["appKeys"].append({"key": "ab" * 8, "index": 1})

    with pytest.raises(NetworkModelError, match=r"appKeys\[1\]\.key"):
        Network.from_connect(doc)


@pytest.mark.parametrize("iv_index", [-1, 0x1_0000_0000, "1ffffffff"])
def test_an_iv_index_outside_32_bits_is_refused(iv_index):
    """A negative one used to import, then overflow when the nonce was built."""
    doc = _connect_doc([_GOOD_NODE])
    doc["ivIndex"] = iv_index

    with pytest.raises(NetworkModelError, match="ivIndex"):
        Network.from_connect(doc)


def test_the_largest_iv_index_is_accepted():
    doc = _connect_doc([_GOOD_NODE])
    doc["ivIndex"] = 0xFFFF_FFFF

    assert Network.from_connect(doc).iv_index == 0xFFFF_FFFF


@pytest.mark.parametrize(
    ("base", "index"),
    [("0000", 0), ("7FFF", 1), ("8000", 0), ("12345", 0), ("000C", -13)],
)
def test_a_node_with_an_element_outside_the_unicast_range_is_skipped(base, index):
    """Element address = base + index, and must itself be a unicast address."""
    odd = dict(
        _GOOD_NODE,
        UUID="odd",
        unicastAddress=base,
        elements=[{"index": index, "models": [{"modelId": "1000", "bind": [0]}]}],
    )

    network = Network.from_connect(_connect_doc([_GOOD_NODE, odd]))

    assert [node.uuid for node in network.nodes] == ["n1"]


@pytest.mark.parametrize("address", [0, 0x000C, 0x7FFF, 0x1_C000, -1])
def test_a_group_whose_address_is_not_a_group_address_is_skipped(address):
    doc = _connect_doc([_GOOD_NODE])
    doc["tos_groups"] = [
        {"id": "A", "type": "room", "name": "Odd", "multicastAddress": address},
        {"id": "B", "type": "room", "name": "Diele", "multicastAddress": 0xC01F},
    ]

    assert [g.name for g in Network.from_connect(doc).groups] == ["Diele"]


# ------------------------------------------------------------ nRF Mesh exports
#
# The fixture is FABRICATED from the serializers in Nordic's Android and iOS
# mesh libraries (field names, hex widths, which fields are optional). It is
# not a file the app wrote.

NRF_FIXTURE = os.path.join(
    os.path.dirname(__file__), "fixtures", "sample.nrfmesh.json"
)


def _nrf_doc():
    with open(NRF_FIXTURE, encoding="utf-8") as handle:
        return json.load(handle)


def test_an_nrf_mesh_export_imports_its_lamp():
    network = Network.from_connect(_nrf_doc())

    assert network.net_key == NET_KEY
    assert network.app_key_for_models([0x1000, 0x1300]).key == APP_KEY
    [lamp] = network.nodes
    assert lamp.name == "Desk Lamp"
    assert lamp.unicast == 0x0003
    assert lamp.element_for_model(0x1306).unicast == 0x0004


def test_the_vendor_app_names_win_over_the_standard_name():
    doc = _nrf_doc()
    doc["nodes"][1]["tos_devices"] = [{"name": "Kitchen"}]

    assert Network.from_connect(doc).nodes[0].name == "Kitchen"


@pytest.mark.parametrize("name", [None, 7, "", {}])
def test_a_standard_name_that_is_not_text_is_ignored(name):
    doc = _nrf_doc()
    doc["nodes"][1]["name"] = name

    assert Network.from_connect(doc).nodes[0].name == ""


@pytest.mark.parametrize("cid", ["0059", None])
def test_the_phone_is_not_a_device_but_keeps_its_addresses(cid, caplog):
    """The phone is listed in ``nodes`` too, with or without a ``cid``.

    It is not something to control, and sending from its address would have
    every lamp drop our messages as replays.
    """
    doc = _nrf_doc()
    if cid is None:
        del doc["nodes"][0]["cid"]

    network = Network.from_connect(doc)

    assert [node.name for node in network.nodes] == ["Desk Lamp"]
    assert network.unicast_addresses() == {0x0001, 0x0002, 0x0003, 0x0004}
    assert "skipped" not in caplog.text


def test_a_provisioner_uuid_matches_whatever_its_spelling():
    """Older nRF Mesh versions wrote UUIDs as 32 bare hex characters."""
    doc = _nrf_doc()
    doc["provisioners"][0]["UUID"] = "a0a1a2a3a4a546a7a8a9aaabacadaeaf"

    assert [node.name for node in Network.from_connect(doc).nodes] == ["Desk Lamp"]


@pytest.mark.parametrize(
    "provisioners", [None, {}, "x", [None], [{}], [{"UUID": 3}], [{"UUID": ""}]]
)
def test_a_malformed_provisioner_list_sets_nothing_aside(provisioners):
    doc = _connect_doc([dict(_GOOD_NODE, UUID="")])
    doc["provisioners"] = provisioners

    assert len(Network.from_connect(doc).nodes) == 1


def test_a_provisioner_with_an_unreadable_address_does_not_sink_the_import():
    doc = _nrf_doc()
    doc["nodes"][0]["unicastAddress"] = "zz"

    network = Network.from_connect(doc)

    assert network.unicast_addresses() == {0x0003, 0x0004}


def test_an_unreadable_node_keeps_its_addresses_reserved():
    """Skipped or not, the node is on the mesh and owns its addresses."""
    broken = {k: v for k, v in _GOOD_NODE.items() if k != "cid"}
    broken.update(UUID="broken", unicastAddress="7FFF", elements=[])

    network = Network.from_connect(_connect_doc([_GOOD_NODE, broken]))

    assert [node.uuid for node in network.nodes] == ["n1"]
    assert network.free_unicast() == 0x7FFE
