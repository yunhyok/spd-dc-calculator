"""Only fully understood SPICE models may add conductive paths to the board."""

import pytest

from spd_dc.spice import parse


def model(*elements, header="ExtNode = A B"):
    return parse([f".PartialCkt Part {header}", *elements, ".EndPartialCkt PART"])["part"]


def test_dc_equivalents_preserve_internal_nodes_and_zero_ohm_shorts():
    part = model(
        "R1 A mid 0",
        "R2 MID N R = 4mOhm M=2 scale=1.5",
        "L1 N B R_0 = 3.5e-3 10nH",
        "L2 a b 1u",
        "K12 l1 L2 -0.2",
        "C1 A B 100nF",
    )
    assert not part.error and not part.empty
    assert part.pins == ("a", "b")
    assert part.edges == (
        ("a", "mid", 0, "R1"),
        ("mid", "n", 0.003, "R2"),
        ("n", "b", 0.0035, "L1"),
        ("a", "b", 0.0001, "L2"),
    )
    assert model("L a b 1n", header="TYPE=HSPICE ExtNode=a b").edges == (("a", "b", 0, "L"),)


def test_missing_model_and_ideal_open_are_distinct_from_an_unsupported_model():
    blank = model("* no electrical model")
    cap = model("C a b 1u")
    unknown = model("R1 a b 10", "D01 a b diode")
    assert blank.empty and blank.error and not blank.edges
    assert not cap.empty and not cap.error and not cap.edges
    assert not unknown.empty and "D01" in unknown.error and not unknown.edges


def test_invalid_global_override_only_invalidates_its_users():
    parts = parse(
        [
            ".param rcon=40m",
            ".param rcon='100m + 20m'",
            ".PartialCkt contact",
            "R 1 2 rcon",
            ".EndP",
            ".PartialCkt other",
            "R 1 2 40m",
            ".EndP",
        ]
    )
    assert "rcon" in parts["contact"].error and not parts["contact"].edges
    assert parts["other"].edges[0][2] == 0.04


def test_global_and_local_parameters_subcircuit_calls_and_pin_remapping():
    models = parse(
        [
            ".Param x = 9meg Ref = 0.5m",
            ".SUBCKT Leg IN OUT Rx=250u",
            "R1 IN MID {RX}",
            "R2 mid Out ref",
            ".ENDS leg",
            ".PartialCKT Relay ExtNode = B A 0 x=99 x=10M",
            "Xfirst a 0 Leg PARAMS: RX = 'x'",
            "Xsecond 0 b LEG",
            "R3 B 0 1meg ; shunt",
            ".endp",
            ".PartialCkt bare",
            "R a B x",
            ".EndP",
        ]
    )
    relay = models["relay"]
    assert not relay.error and relay.pins == ("b", "a", "0")
    one, two, three, four, shunt = relay.edges
    assert one[0] == "a" and two[1] == three[0] == "0" and four[1] == "b"
    assert one[1] == two[0] and three[1] == four[0] and one[1] != three[1]
    assert [r for _, _, r, _ in relay.edges] == pytest.approx([0.01, 5e-4, 2.5e-4, 5e-4, 1e6])
    assert one[3] == "Xfirst/R1" and shunt == ("b", "0", 1e6, "R3")
    assert models["bare"].pins == () and models["bare"].edges == (("a", "b", 9e6, "R"),)


def test_nested_subckt_scopes_and_per_model_failure():
    models = parse(
        [
            ".partialckt bad ExtNode=a b",
            "X1 a b Missing",
            ".endp",
            ".partialckt relay ExtNode=a b",
            ".subckt contact p n",
            ".param Ron=20m",
            "R1 p n Ron",
            ".ends",
            "Xfoo a B contact",
            ".endp",
            ".partialckt other",
            "Xfoo a b contact",
            ".endp",
        ]
    )
    assert models["bad"].error and models["other"].error
    assert models["relay"].edges == (("a", "b", 0.02, "Xfoo/R1"),)


@pytest.mark.parametrize("v, expected", [(5, 0.025), (0, 1e6)])
def test_constant_isolated_switch_control_includes_off_resistance(v, expected):
    part = model(
        ".model SEL SW(Ron = 25m, Roff=1meg VT=1 VH=.25)",
        f"Vctl 0 ctl DC {-v}V",
        "S1 a b ctl 0 SEL",
    )
    assert part.edges == (("a", "b", expected, "S1"),)


@pytest.mark.parametrize(
    "elements",
    [
        ["R a b -1m"],
        ["R a b 1e9999"],
        ["R a b 1e-9999"],
        ["R a b 1m TC1=.002"],
        ["R a b 5 x=3"],
        ["R a b 1+2"],
        ["R a b {missing}"],
        [".param x=y y=x", "R a b x"],
        ["R1 a b 1", "r1 a b 2"],
        ["X1 a b missing"],
        [".subckt leg a b", "X1 a b leg", ".ends", "X2 a b leg"],
        [".subckt leg a b", "R a b 1", ".ends", "X1 a leg"],
        [".include missing.lib", "R a b 1"],
        ["V1 A B 5"],
        [".model SW1 SW(Ron=10m Roff=1meg VT=1 VH=0.5)", "S1 a b p n SW1 ON"],
        [".model SW1 SW(Ron=10m VT=1 VH=0.5)", "V1 p n 1", "S1 a b p n SW1"],
        [".model SW1 SW(Ron=10m VT=1)", "V1 a b 5", "S1 a b a b SW1"],
        ["S1 a b n MNAME=Sparam"],
    ],
)
def test_no_partial_models_or_implicit_relay_states(elements):
    part = model("Rok a b 1", *elements)
    assert part.error and not part.empty and not part.edges


def test_unfinished_section_is_scoped_to_its_own_definition():
    parts = parse([".PartialCkt lost", "R a b 1", ".PartialCkt ok", "R a b 2", ".EndP"])
    assert parts["lost"].error and not parts["lost"].edges
    assert parts["ok"].edges == (("a", "b", 2, "R"),)


def test_nested_definitions_use_their_own_scope_and_global_definitions_do_not_inherit_callers():
    models = parse(
        [
            ".param Rx=100m",
            ".subckt branch i o",
            ".param Rx=40m",
            ".subckt contact p n",
            "R1 p n Rx",
            ".ends",
            "X1 i o contact",
            ".ends",
            ".subckt common i o",
            "R1 i o Rx",
            ".ends",
            ".partialckt K ExtNode=A B Rx=1m",
            "X1 a b branch",
            "X2 a b common",
            ".endp",
        ]
    )
    assert models["k"].edges == (("a", "b", 0.04, "X1/X1/R1"), ("a", "b", 0.1, "X2/R1"))


def test_control_voltage_sources_cannot_drive_a_path_via_a_shared_internal_node():
    part = model(
        ".model SEL SW(Ron=1m Roff=10meg VT=.5)",
        "V1 a ctl 1",
        "V2 b ctl 1",
        "S1 a b a ctl SEL",
        "S2 a b b ctl SEL",
    )
    assert part.error and not part.edges


def test_top_level_nodes_for_implicit_extnode_and_partial_relay_connections():
    part = model(
        ".subckt contact p n",
        "R1 p mid 1m",
        "R2 mid n 1m",
        ".ends",
        "X1 A b contact",
        "C1 c d 1u",
        header="",
    )
    assert not part.pins and part.nodes == {"a", "b", "c", "d"}
    relay = model("R1 1 2 50m", header="ExtNode=1 2 3 4")
    assert not relay.error and relay.nodes == {"1", "2"}
    wrong = model("R1 3 4 50m", header="ExtNode=1 2")
    assert "ExtNode" in wrong.error and not wrong.edges
