"""Only fully understood SPICE models may add conductive paths to the board."""

import pytest

from spd_dc.spice import convert, headers, parse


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


def test_ground_is_not_a_private_control_node_in_nested_switch_instances():
    text = """.model Choose SW(Ron=10m Roff=1meg Vt=1)
    .subckt selector p n
    V1 p 0 5
    S1 p n p 0 Choose
    .ends
    .subckt Relay a b
    X1 a b selector
    X2 b a selector
    .ends"""
    with pytest.raises(ValueError, match="절연된 SW"):
        convert(text, ("A", "B"), "Relay")
    isolated = convert(text.replace(" p 0 ", " ctl 0 "), ("A", "B"), "Relay")
    assert isolated.edges == (("a", "b", 0.01, "X1/S1"), ("b", "a", 0.01, "X2/S1"))


def test_subcircuit_name_matching_a_control_node_is_not_an_electrical_connection():
    text = """.model Choose SW(Ron=10m Roff=1meg Vt=1)
    .subckt ctl p n
    R1 p n 1meg
    .ends
    .subckt Relay a b
    V1 ctl 0 5
    S1 a b ctl 0 Choose
    X1 a b ctl
    .ends"""
    relay = convert(text, ("a", "b"), "Relay")
    assert relay.edges == (("a", "b", 0.01, "S1"), ("a", "b", 1e6, "X1/R1"))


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


LIBRARY = """\
* Two selectable top-level models and one nested helper.
.param Rbase=20m
.SUBCKT Leg Sig Ret Params:Rcon=25m
R1 Sig mid {Rcon}
R2 mid Ret Rbase
.ENDS leg
.SUBCKT Relay COM ; more pins on the next line
+ NO NC
+ PARAMS: Rset=10m
.SUBCKT OFF a b
C1 a b 1pF
.ENDS
X1 COM NO Leg
+ Rcon=Rset
X2 COM NC off
.ENDS Relay
.PartialCkt Blank ExtNode = A B
+ C
.EndPartialCkt
.End
"""


def test_library_names_and_order_preserve_display_spelling_and_dependencies():
    assert headers("\ufeff" + LIBRARY.replace("\n", "\r\n")) == [
        ("Leg", ("Sig", "Ret")),
        ("Relay", ("COM", "NO", "NC")),
        ("Blank", ("A", "B", "C")),
    ]
    with pytest.raises(ValueError, match="여러 개"):
        convert(LIBRARY, ("A", "B", "C"))
    with pytest.raises(ValueError, match="내용 없음"):
        convert(LIBRARY, ("A", "B", "C"), "blank")
    relay = convert(LIBRARY, ("2", "4", "1"), "rELAy")
    assert relay.pins == ("2", "4", "1")
    first, second = relay.edges
    assert first[0] == "2" and first[1] == second[0] and second[1] == "4"
    assert (first[2], second[2]) == pytest.approx((0.01, 0.02))
    assert relay.nodes == {"2", "4", "1"}


def test_manual_body_keeps_board_pin_names_while_wrappers_map_in_order():
    text = ".param val=50m\nR1 NC Com {val}\nC1 COM NO 1pF ; open\n"
    assert headers(text) == []
    manual = convert(text, ("Com", "NC", "NO"))
    assert manual.edges == (("nc", "com", 0.05, "R1"),)
    wrapped = ".PartialCkt K ExtNode = NC COM NO\n" + text + ".EndP"
    assert convert(wrapped, ("X", "Y", "Z")).edges == (("x", "y", 0.05, "R1"),)
    wrapped = ".PartialCkt K\n" + text + ".EndP"
    assert convert(wrapped, ("Com", "NC", "NO")) == manual


def test_board_pin_collisions_cannot_short_library_internal_nodes():
    model = convert(".subckt leg p n\nR1 p 1 4m\nR2 1 n 3m\n.ends", ("1", "2"))
    first, second = model.edges
    assert first[0] == "1" and second[1] == "2"
    assert first[1] == second[0] and first[1] not in model.pins
    assert model.nodes == {"1", "2", first[1]}


def test_spice_library_inductor_and_ground_rules_are_explicit():
    text = ".subckt link 0 IN\nL1 0 IN 1n\n.ends"
    assert convert(text, ("G", "S")).edges == (("g", "s", 0, "L1"),)
    assert convert("L1 G S 1n", ("G", "S")).edges == (("g", "s", 0.0001, "L1"),)
    assert convert(text.replace("1n", "1n R_0=2m"), ("G", "S")).edges[0][2] == 0.002
    with pytest.raises(ValueError, match="접지"):
        convert(".subckt link p n\nR1 p 0 1m\nR2 n 0 1m\n.ends", ("A", "B"))


def test_selected_model_uses_global_switch_model_and_local_control():
    text = """.model SW1 SW(Ron=15m Roff=1meg Vt=1)
    .subckt relay p n
    .param state=5
    Vc ctl 0 DC state
    S1 p n ctl 0 SW1
    .ends
    """
    assert convert(text, ("1", "2")).edges == (("1", "2", 0.015, "S1"),)


def test_library_rejects_silent_x_scaling_and_misspelled_parameter_overrides():
    text = """.subckt contact p n Rcontact=50m
    R1 p n Rcontact
    .ends
    .subckt Relay a b
    X1 a b contact {}
    .ends"""
    for modifier in ("M=2", "rcontac=60m"):
        with pytest.raises(ValueError, match="X1"):
            convert(text.format(modifier), ("A", "B"), "Relay")
    relay = convert(text.format("Rcontact=60m"), ("A", "B"), "Relay")
    assert relay.edges == (("a", "b", 0.06, "X1/R1"),)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "* comments only",
        "R1 1 x 10m",
        "R1 p n 10m",
        "R1 1 2",
        "R1 1 2 1\nV1 1 2 5",
        ".include vendor.lib\nR1 1 2 10m",
        "+ 1 2\nR1 1 2 1",
        ".subckt k a b\nR1 a b 1m",
        ".subckt k\nR1 1 2 1m\n.ends",
        ".subckt k a a\nR1 a a 1m\n.ends",
        ".subckt k a b c\nR1 a b 1m\n.ends",
        ".subckt k a b\nR1 a b 1m\n.ends wrong",
        ".subckt k a b\nR1 a b 1m\n.ends\nR2 a b 2m",
        ".subckt k a b\nR1 a b 1m\n.ends\n.PartialCkt K ExtNode=1 2\n.EndP",
        ".PartialCkt K ExtNode=1 2 ExtNode=1\nR1 1 2 1m\n.EndP",
        ".PartialCkt K ExtNode=1 2\nR1 1 2 1m\n.EndP\n.EndP",
        ".PartialCkt K ExtNode=1 2\nR1 1 2 1m\n.EndP\n.End\nR2 1 2 2m",
    ],
)
def test_invalid_manual_or_library_input_cannot_silently_change_connectivity(text):
    with pytest.raises(ValueError):
        convert(text, ("1", "2"))


def test_invalid_board_pins_or_model_selection():
    for pins in [(), ("A", "a"), ("", "B"), ("A 1", "B")]:
        with pytest.raises(ValueError, match="핀"):
            convert("R1 A B 1m", pins)
    with pytest.raises(ValueError, match="찾을 수"):
        convert(LIBRARY, ("a", "b"), "missing")
