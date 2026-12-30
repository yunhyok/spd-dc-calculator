"""The length beside a resistance is that of the shortest drawn route between its two terminals."""

import itertools
import random
from math import hypot, pi
from pathlib import Path

import pytest
from openpyxl import load_workbook
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication
from test_parallel import here, in_processes

import spd_dc.measure as measure
from spd_dc import large
from spd_dc.app import SIZE, Window, apply_theme
from spd_dc.export import export
from spd_dc.measure import MODES, NO_LENGTH, Port, Result, calculate
from spd_dc.model import Settings, build
from spd_dc.route import Length, mm, shortest
from spd_dc.spd import scan

DEMO = Path(__file__).resolve().parents[1] / "spd_dc" / "Demo.spd"
SRC, DST = Port("DUT"), Port("LGA")
SIGMA = 5.8e7
MM = 1e-3
# Centre to centre of the layers below: half of each layer and the dielectric between them.
TOP_MID, MID_BOTTOM = 126e-6, 243.5e-6


def sample(tmp_path, *changes):
    data = DEMO.read_text(encoding="utf8")
    for old, new in changes:
        assert old in data
        data = data.replace(old, new)
    path = tmp_path / "Length.spd"
    path.write_text(data, encoding="utf8")
    return scan(path)


def drawing(tmp_path, points, traces=(), vias=(), pins=(), netlist=(" SIG",), copper=(), pad=0.0):
    """A NET of three layers: points by name as (x, y, layer) in mm, and what joins them.

    copper lists boxes of the NET on the top layer as (x, y, width, height) in mm. A point with
    a fourth item has a round pad there, of the radius pad in mm. A via with a third item is a
    solid barrel of that radius in mm, where the others are a tube of 0.1 mm.
    """
    lines = [".Package $Route"]
    if copper:
        boxes = [" ".join(f"{value}mm" for value in box) for box in copper]
        lines += [
            ".Shape Pour",
            *(f"Box{k}::SIG+ {box}" for k, box in enumerate(boxes, 1)),
            ".EndShape",
        ]
    lines.append("Signal$TOP Thickness = 35u Material = Copper Width = 0.1mm")
    if copper:
        lines.append("Patch1 Shape = Pour Layer = Signal$TOP")
    lines += [
        "Medium$A Thickness = 0.1mm",
        "Signal$MID Thickness = 17u Material = Copper Width = 0.1mm",
        "Medium$B Thickness = 0.2mm",
        "Signal$BOTTOM Thickness = 70u Material = Copper Width = 0.1mm",
    ]
    names = {}
    for key, (x, y, layer, *padded) in points.items():
        pin = next((pin for _, pin, at in pins if at == key), "")
        names[key] = f"Node{len(names) + 1}" + (f"!!{pin}" if pin else "") + "::SIG"
        stack = " PadStack = PAD" if padded else ""
        lines.append(f"{names[key]} X = {x}mm Y = {y}mm Layer = Signal${layer}{stack}")
    for k, (a, b) in enumerate(traces, 1):
        lines.append(f"Trace{k}::SIG StartingNode = {names[a]} EndingNode = {names[b]}")
    solid = {}
    for k, (a, b, *radius) in enumerate(vias, 1):
        stack = solid.setdefault(radius[0], f"SOLID{len(solid) + 1}") if radius else "BARREL"
        lines.append(f"Via{k}::SIG UpperNode = {names[a]} LowerNode = {names[b]} PadStack = {stack}")
    lines += [".PadStackDef BARREL 0.10mm 0.08mm Material = Copper", ".EndPadStackDef"]
    for radius, stack in solid.items():
        lines += [f".PadStackDef {stack} {radius}mm Material = Copper", ".EndPadStackDef"]
    if pad:
        lines += [
            ".PadStackDef PAD Material = Copper",
            ".PadDef Signal$TOP",
            f"Regular Circle {pad}mm",
            ".EndPadDef",
            ".EndPadStackDef",
        ]
    lines += [
        ".EndPackage",
        ".Material",
        ".MetalModel Copper",
        "25 5.8e7",
        ".EndMetalModel",
        ".EndMaterial",
    ]
    refs = {}
    for ref, pin, at in pins:
        refs.setdefault(ref, []).append(f"{pin} $Route.{names[at]}")
    for ref, rows in refs.items():
        lines += [f".Connect {ref} {'DUT' if ref[0] == 'U' else 'LGA'}", *rows, ".EndC"]
    lines += [".NetList", *netlist, ".EndNetList", ".End"]
    path = tmp_path / "Route.spd"
    path.write_text("\n".join(lines) + "\n", encoding="utf8")
    return scan(path)


def length(board, net="SIG", source=SRC, destination=DST, mode=MODES[0], **more):
    report = calculate(board, source, destination, mode, [net], **more)
    assert len(report.rows) == 1
    return report.rows[0], report.stats[net][1]


@pytest.mark.parametrize("mode", MODES)
def test_signals_of_the_example_have_a_length_and_its_power_net_of_many_pins_has_none(mode):
    board = scan(DEMO)
    report = calculate(board, SRC, DST, mode, board.nets)
    clk, data, *vdd = report.rows
    assert (clk.net, data.net) == ("CLK", "DATA") and {row.net for row in vdd} == {"VDD"}
    # Two traces of 5 mm, and a via between the middles of two layers of 35 um that are 0.4 mm apart.
    assert clk.length == pytest.approx((10 * MM, 0.435 * MM), rel=1e-12)
    assert clk.length.total == pytest.approx(10.435 * MM, rel=1e-12)
    assert data.length == pytest.approx((10 * MM, 0.0), rel=1e-12)
    assert all(row.status == "OK" and row.length is None for row in vdd)
    assert not any(NO_LENGTH in notes for _, notes in report.stats.values())
    # The other way round it is as long.
    back = calculate(board, DST, SRC, mode, ["CLK", "DATA"])
    assert [row.length for row in back.rows] == [clk.length, data.length]


def test_vias_count_from_the_middle_of_a_layer_to_the_middle_of_the_next(tmp_path):
    board = drawing(
        tmp_path,
        {
            "a": (0, 0, "TOP"),
            "b": (3, 4, "TOP"),
            "c": (3, 4, "MID"),
            "d": (3, 10, "MID"),
            "e": (3, 10, "BOTTOM"),
            "f": (11, 4, "BOTTOM"),
        },
        traces=[("a", "b"), ("c", "d"), ("e", "f")],
        vias=[("b", "c"), ("d", "e")],
        pins=[("U1", "1", "a"), ("J1", "A1", "f")],
    )
    assert board.layers["Signal$MID"].z - board.layers["Signal$TOP"].z == pytest.approx(TOP_MID)
    assert board.layers["Signal$BOTTOM"].z - board.layers["Signal$MID"].z == pytest.approx(MID_BOTTOM)
    row, notes = length(board)
    assert row.status == "OK" and not notes
    assert row.length.traces == pytest.approx((5 + 6 + 10) * MM, rel=1e-12)
    assert row.length.vias == pytest.approx(TOP_MID + MID_BOTTOM, rel=1e-12)
    # The resistance is that of the same route: the length is no part of it.
    barrel = 3.141592653589793 * ((0.1 * MM) ** 2 - (0.08 * MM) ** 2)
    expected = (5 * MM / 35e-6 + 6 * MM / 17e-6 + 10 * MM / 70e-6) / (SIGMA * 0.1 * MM) + (
        TOP_MID + MID_BOTTOM
    ) / (SIGMA * barrel)
    assert row.ohm == pytest.approx(expected, rel=1e-12)


def test_shortest_of_several_routes_counts_and_a_stub_does_not(tmp_path):
    points = {
        "a": (0, 0, "TOP"),
        "j": (5, 0, "TOP"),
        "b": (10, 0, "TOP"),
        "stub": (5, 7, "TOP"),
        "d1": (0, 3, "TOP"),
        "d2": (10, 3, "TOP"),
    }
    detour = [("a", "d1"), ("d1", "d2"), ("d2", "b")]
    pins = [("U1", "1", "a"), ("J1", "A1", "b")]
    both = drawing(tmp_path, points, [("a", "j"), ("j", "b"), ("j", "stub"), *detour], pins=pins)
    row, _ = length(both)
    assert row.length == pytest.approx((10 * MM, 0.0), rel=1e-12)
    # Two routes side by side carry the current together, and the shorter one is the length.
    assert row.ohm == pytest.approx(1 / (1 / 10 + 1 / 16) * MM / (SIGMA * 35e-6 * 0.1 * MM), rel=1e-12)
    # Without the second half of the straight route, the way round is the only one.
    round_about = drawing(tmp_path, points, [("a", "j"), ("j", "stub"), *detour], pins=pins)
    row, _ = length(round_about)
    assert row.length == pytest.approx((16 * MM, 0.0), rel=1e-12)
    assert row.ohm == pytest.approx(16 * MM / (SIGMA * 35e-6 * 0.1 * MM), rel=1e-12)


def test_shorter_route_through_vias_is_taken_and_tells_its_parts(tmp_path):
    # Along the top it is 3 + 20 + 3 mm. Down to the middle layer, straight across and up again
    # it is 20 mm and two vias.
    points = {
        "a": (0, 0, "TOP"),
        "b": (20, 0, "TOP"),
        "u1": (0, 3, "TOP"),
        "u2": (20, 3, "TOP"),
        "a2": (0, 0, "MID"),
        "b2": (20, 0, "MID"),
    }
    board = drawing(
        tmp_path,
        points,
        traces=[("a", "u1"), ("u1", "u2"), ("u2", "b"), ("a2", "b2")],
        vias=[("a", "a2"), ("b", "b2")],
        pins=[("U1", "1", "a"), ("J1", "A1", "b")],
    )
    row, _ = length(board)
    assert row.length == pytest.approx((20 * MM, 2 * TOP_MID), rel=1e-12)


def test_net_with_more_pins_has_the_shortest_way_of_each_row(tmp_path, monkeypatch):
    points = {"a": (0, 0, "TOP"), "j": (4, 0, "TOP"), "b": (10, 0, "TOP"), "c": (4, 3, "TOP")}
    board = drawing(
        tmp_path,
        points,
        traces=[("a", "j"), ("j", "b"), ("j", "c")],
        pins=[("U1", "1", "a"), ("J1", "A1", "b"), ("J1", "A2", "c")],
    )

    def ways(report):
        assert all(row.status == "OK" for row in report.rows)
        assert NO_LENGTH not in report.stats["SIG"][1]
        return [row.length and round(row.length.total / MM, 9) for row in report.rows]

    for mode in MODES:
        # Two pins that are one terminal are as far as the nearer of them, apart each as far as it is.
        assert ways(calculate(board, SRC, DST, mode, ["SIG"])) == (
            [7] if mode.endswith("Lumped") else [10, 7]
        )
        back = calculate(board, Port("LGA", "J1"), SRC, mode, ["SIG"])
        assert ways(back) == ([7] if mode.startswith("Lumped") else [10, 7])
    # With one of the two pins chosen, the NET has one on either side.
    for pin, expected in (("A1", 10), ("A2", 7)):
        row, _ = length(board, destination=Port("LGA", "J1", (pin,)))
        assert row.dst_pin == pin and row.length == pytest.approx((expected * MM, 0.0), rel=1e-12)
    # A NET with more rows and objects than lengths are searched for keeps them for one pin on either side.
    monkeypatch.setattr(measure, "ROUTES", 5)
    assert ways(calculate(board, SRC, DST, MODES[3], ["SIG"])) == [None, None]
    assert length(board, destination=Port("LGA", "J1", ("A2",)))[0].length.total == pytest.approx(
        7 * MM
    )


@pytest.mark.parametrize("group,kind", [("PowerNets", "PWR"), ("GroundNets", "GND")])
def test_group_of_a_net_in_the_net_list_does_not_decide_about_its_length(tmp_path, group, kind):
    # A line with an arrow names the group of the lines after it as well, so it comes last.
    board = sample(tmp_path, (" VDD -> PowerNets\n", f" VDD -> PowerNets\n DATA -> {group}\n"))
    assert board.nets["DATA"] == kind and board.nets["CLK"] == "Signal"
    plain = calculate(scan(DEMO), SRC, DST, MODES[0], ["DATA"]).rows[0]
    for mode in MODES:
        report = calculate(board, SRC, DST, mode, ["CLK", "DATA"])
        clk, data = report.rows
        assert clk.length.total == pytest.approx(10.435 * MM, rel=1e-12)
        assert data.length == pytest.approx((10 * MM, 0.0), rel=1e-12)
        # The NET is what it was among the signals, to the bit.
        assert (data.status, data.ohm, data.length) == ("OK", plain.ohm, plain.length)
        assert not any(NO_LENGTH in notes for _, notes in report.stats.values())


# The NET lists of a drawing that was prepared for a resistance measurement in PowerDC, where the
# measured NETs are members of the power NETs: the first of a group has the arrow, the others
# stand on the lines below it. The length does not ask which of them a NET is.
LISTS = {
    "Signal": (" SIG",),
    "PWR": (" SIG -> PowerNets Voltage = 1 GroundNet = GND", " GND -> GroundNets"),
    "PWR below the first": (" PowerNets Color = RED", " FIRST -> PowerNets Voltage = 1", " SIG"),
    "PWR, not selected": (" FIRST -> PowerNets", " SIG::Unselected||DropShape"),
    "GND": (" SIG -> GroundNets",),
    "GND below the first": (" FIRST -> GroundNets||DropShape", " SIG||DropShape"),
}


@pytest.mark.parametrize("listed", LISTS)
def test_signal_among_the_power_nets_of_a_drawing_has_its_length(tmp_path, listed):
    # One pin on either side, eight traces and four vias, and no copper.
    points = {
        "a": (0, 0, "TOP"),
        "b": (2, 0, "TOP"),
        "c": (2, 0, "MID"),
        "d": (2, 3, "MID"),
        "e": (6, 3, "MID"),
        "f": (6, 3, "BOTTOM"),
        "g": (6, 7, "BOTTOM"),
        "h": (9, 7, "BOTTOM"),
        "i": (9, 7, "MID"),
        "j": (9, 9, "MID"),
        "k": (12, 9, "MID"),
        "l": (12, 9, "TOP"),
        "m": (14, 9, "TOP"),
    }
    drawn = dict(
        traces=["ab", "cd", "de", "fg", "gh", "ij", "jk", "lm"],
        vias=["bc", "ef", "hi", "kl"],
        pins=[("U1", "1", "a"), ("J1", "A1", "m")],
    )
    board = drawing(tmp_path, points, **drawn, netlist=LISTS[listed])
    assert board.nets["SIG"] == listed.split(" ")[0].rstrip(",")
    assert ("SIG" in board.inactive) == ("not selected" in listed)
    (tmp_path / "plain").mkdir()
    plain, _ = length(drawing(tmp_path / "plain", points, **drawn))
    assert plain.length == pytest.approx((23 * MM, 2 * TOP_MID + 2 * MID_BOTTOM), rel=1e-12)
    for mode in MODES:
        row, notes = length(board, mode=mode)
        assert NO_LENGTH not in notes
        # Whatever the list calls the NET, the measurement is that of the signal, to the bit.
        assert (row.status, row.ohm, row.length) == ("OK", plain.ohm, plain.length)


def test_trace_over_copper_of_its_net_counts_in_full(tmp_path):
    board = sample(tmp_path, (".Shape Pour", ".Shape Pour\nBox2::DATA+ 4mm 8mm 2mm 2mm"))
    row, notes = length(board, "DATA")
    plain, _ = length(scan(DEMO), "DATA")
    # The copper carries the current of the part of the trace that lies on it, so it is one
    # sheet and less resistance, and the route is as long as it was drawn.
    assert row.status == "OK" and row.ohm < plain.ohm and NO_LENGTH not in notes
    assert row.length == plain.length == pytest.approx((10 * MM, 0.0), rel=1e-12)


def test_trace_that_lies_on_copper_from_end_to_end_counts_in_full(tmp_path):
    # Nothing of this trace is left for the resistance, which the copper carries.
    board = drawing(
        tmp_path,
        {"a": (0, 0, "TOP"), "b": (10, 0, "TOP")},
        traces=[("a", "b")],
        pins=[("U1", "1", "a"), ("J1", "A1", "b")],
        copper=[(-1, -1, 12, 2)],
    )
    report = calculate(board, SRC, DST, MODES[0], ["SIG"])
    counts, notes = report.stats["SIG"]
    assert counts["sheets"] == 1 and report.rows[0].status == "OK" and NO_LENGTH not in notes
    assert report.rows[0].length == pytest.approx((10 * MM, 0.0), rel=1e-12)


def test_point_where_a_trace_leaves_copper_is_no_end_that_a_pad_bridges(tmp_path):
    # Two pins 0.5 mm apart with pads of 0.3 mm, one of them on copper. A trace from that one
    # to elsewhere leaves the copper within reach of both pads, which makes one electrode of
    # the two pins. Neither a trace nor a via runs from one pin to the other.
    board = drawing(
        tmp_path,
        {"a": (2.5, 1, "TOP", "pad"), "b": (2, 1, "TOP", "pad"), "c": (0.3, 0.7, "TOP")},
        traces=[("a", "c")],
        pins=[("U1", "1", "a"), ("J1", "A1", "b")],
        copper=[(2.25, -0.25, 4, 2.5)],
        pad=0.3,
    )
    report = calculate(board, SRC, DST, MODES[0], ["SIG"])
    counts, notes = report.stats["SIG"]
    (row,) = report.rows
    assert counts["pad_contacts"] == 2 and row.status == "OK" and row.ohm == pytest.approx(0, abs=1e-12)
    assert row.length is None and NO_LENGTH in notes


def test_pins_that_only_copper_joins_have_no_length_and_say_why(tmp_path):
    # The trace ends on either side of a gap, which a rectangle of copper covers.
    board = sample(
        tmp_path,
        (".Shape Pour", ".Shape Pour\nBox2::DATA+ 4mm 8mm 2mm 2mm"),
        (
            "Node3!!2::CLK X = 0mm",
            "Node20::DATA X = 4.5mm Y = 9mm Layer = Signal$TOP\n"
            "Node21::DATA X = 5.5mm Y = 9mm Layer = Signal$TOP\nNode3!!2::CLK X = 0mm",
        ),
        (
            "Trace1::DATA StartingNode = Node1!!1::DATA EndingNode = Node2!!A1::DATA\n+ Width = 0.2mm",
            "Trace1::DATA StartingNode = Node1!!1::DATA EndingNode = Node20::DATA Width = 0.2mm\n"
            "Trace9::DATA StartingNode = Node21::DATA EndingNode = Node2!!A1::DATA Width = 0.2mm",
        ),
    )
    row, notes = length(board, "DATA")
    assert row.status == "OK" and row.ohm > 0 and row.length is None and NO_LENGTH in notes
    # The power NET of the example with one pin chosen on either side: the two lie on one piece
    # of copper, with no trace. It says so whether it is listed as a power NET or as a signal.
    one = Port("DUT", "U1", ("3",)), Port("LGA", "J1", ("B2",))
    for board in (scan(DEMO), sample(tmp_path, (" VDD -> PowerNets", " VDD"))):
        row, notes = length(board, "VDD", *one)
        assert row.status == "OK" and row.length is None and NO_LENGTH in notes
    assert scan(DEMO).nets["VDD"] == "PWR" and board.nets["VDD"] == "Signal"
    # A trace between the two is a route of its own, however much copper lies under it.
    wired = sample(
        tmp_path,
        (
            "Trace2::CLK",
            "Trace9::VDD StartingNode = Node7!!3::VDD EndingNode = Node10!!B2::VDD Width = 0.1mm\n"
            "Trace2::CLK",
        ),
    )
    row, notes = length(wired, "VDD", *one)
    assert row.status == "OK" and NO_LENGTH not in notes
    assert row.length == pytest.approx((hypot(10, 2) * MM, 0.0), rel=1e-12)


def test_large_conductor_route_tells_its_length_or_why_not(tmp_path, monkeypatch):
    one = Port("DUT", "U1", ("3",)), Port("LGA", "J1", ("B2",))
    monkeypatch.setattr(large, "DIRECT_LIMIT", 1)
    board = scan(DEMO)
    assert board.nets["VDD"] == "PWR"
    row, notes = length(board, "VDD", *one, performance=here(monkeypatch))
    assert "다중격자" in notes and row.status == "OK" and row.length is None and NO_LENGTH in notes
    wired = sample(
        tmp_path,
        (
            "Trace2::CLK",
            "Trace9::VDD StartingNode = Node7!!3::VDD EndingNode = Node10!!B2::VDD Width = 0.1mm\n"
            "Trace2::CLK",
        ),
    )
    row, notes = length(wired, "VDD", *one, performance=here(monkeypatch))
    assert "다중격자" in notes and row.status == "OK" and NO_LENGTH not in notes
    assert row.length == pytest.approx((hypot(10, 2) * MM, 0.0), rel=1e-12)


def test_open_and_failed_nets_have_no_length_and_no_remark_about_it(tmp_path):
    cut = sample(
        tmp_path, ("Via1::CLK UpperNode = Node4::CLK LowerNode = Node5::CLK PadStack = BARREL\n", "")
    )
    row, notes = length(cut, "CLK")
    assert row.status == "OPEN" and row.ohm is None and row.length is None and NO_LENGTH not in notes
    broken = sample(tmp_path, ("EndingNode = Node2!!A1", "EndingNode = Node99!!A1"))
    row, notes = length(broken, "DATA")
    assert row.status == "ERROR" and row.length is None and "Node99" in notes
    assert Result("N", "", "", "", "", None, "ERROR").length is None


def test_row_that_is_open_carries_no_length_whatever_the_route(monkeypatch):
    # A length belongs to a resistance. A route without one, should the two ever disagree, is
    # not shown beside OPEN.
    board = scan(DEMO)
    real = measure._measure

    def cut(*args):
        counts, notes, blocks, found = real(*args)
        assert found[0][0][0][0] == pytest.approx((10 * MM, 0.435 * MM), rel=1e-12)
        return counts, notes, [(*block[:4], block[4] * float("inf")) for block in blocks], found

    monkeypatch.setattr(measure, "_measure", cut)
    report = calculate(board, SRC, DST, MODES[0], ["CLK"], performance=here(monkeypatch))
    assert [(row.status, row.ohm, row.length) for row in report.rows] == [("OPEN", None, None)]


@pytest.mark.parametrize("angle,status", [(0, "OK"), (90, "OPEN")])
def test_way_across_a_pad_is_straight(tmp_path, angle, status):
    # The trace starts 0.15 mm from the middle of the pin, inside its pad if that lies along it.
    board = sample(
        tmp_path,
        ("Regular Circle 0.2mm", "Regular Box .4mm .2mm"),
        (
            "X = 0mm Y = 9mm Layer = Signal$TOP",
            f"X = 0mm Y = 9mm Layer = Signal$TOP PadStack = PAD AbsoluteRotation = {angle}\n"
            "Node12::DATA X = .15mm Y = 9mm Layer = Signal$TOP",
        ),
        ("StartingNode = Node1!!1::DATA", "StartingNode = Node12::DATA"),
    )
    row, notes = length(board, "DATA")
    assert row.status == status and NO_LENGTH not in notes
    if status == "OK":
        assert row.length == pytest.approx((10 * MM, 0.0), rel=1e-12)
        assert row.ohm == pytest.approx(9.85 * MM / (SIGMA * 35e-6 * 0.2 * MM), rel=1e-12)
    else:
        assert row.length is None


def test_way_across_a_pad_is_straight_in_any_direction(tmp_path):
    # The trace starts 0.3 mm beside and 0.4 mm above the middle of the pin, inside its pad.
    board = drawing(
        tmp_path,
        {"a": (0, 0, "TOP", "pad"), "s": (0.3, 0.4, "TOP"), "b": (10.3, 0.4, "TOP")},
        traces=[("s", "b")],
        pins=[("U1", "1", "a"), ("J1", "A1", "b")],
        pad=0.6,
    )
    row, notes = length(board)
    assert row.status == "OK" and NO_LENGTH not in notes
    assert row.length == pytest.approx((10.5 * MM, 0.0), rel=1e-12)


@pytest.mark.parametrize("copper", [(), [(3, -1, 2, 2)], [(-1, -1, 2, 2)], [(8, -1, 2, 2)]])
def test_trace_that_ends_inside_a_barrel_goes_on_whatever_copper_covers_of_it(tmp_path, copper):
    # The trace ends 0.06 mm from the middle of a barrel of 0.1 mm. Copper of the NET over its
    # middle, over the pin or over the barrel leaves the trace joined to the via.
    board = drawing(
        tmp_path,
        {"a": (0, 0, "TOP"), "e": (8.94, 0, "TOP"), "v": (9, 0, "TOP"), "w": (9, 0, "BOTTOM")},
        traces=[("a", "e")],
        vias=[("v", "w")],
        pins=[("U1", "1", "a"), ("J1", "A1", "w")],
        copper=copper,
    )
    report = calculate(board, SRC, DST, MODES[0], ["SIG"])
    counts, notes = report.stats["SIG"]
    (row,) = report.rows
    assert row.status == "OK" and counts["via_contacts"] == 1 and NO_LENGTH not in notes
    assert row.length == pytest.approx((9 * MM, TOP_MID + MID_BOTTOM), rel=1e-12)


def test_trace_that_ends_inside_a_barrel_goes_on_from_its_middle(tmp_path):
    board = sample(
        tmp_path,
        (
            "Node4::CLK X = 5mm",
            "Node12::CLK X = 4.9999mm Y = 11mm Layer = Signal$TOP\nNode4::CLK X = 5mm",
        ),
        ("EndingNode = Node4::CLK", "EndingNode = Node12::CLK"),
    )
    report = calculate(board, SRC, DST, MODES[0], ["CLK"])
    assert report.stats["CLK"][0]["via_contacts"] == 1
    assert report.rows[0].length == pytest.approx((10 * MM, 0.435 * MM), rel=1e-12)


# Ohms of a metre of the traces that drawing() draws on the top layer, and of its vias from the top
# layer to the bottom one: the tube of 0.1 mm and a solid barrel of 0.5 mm.
TRACE = 1 / (SIGMA * 35e-6 * 0.1 * MM)
TUBE = (TOP_MID + MID_BOTTOM) / (SIGMA * pi * (0.1**2 - 0.08**2) * MM**2)
SOLID = (TOP_MID + MID_BOTTOM) / (SIGMA * pi * 0.5**2 * MM**2)
# A via at 9 mm with a point 0.06 mm from its middle, and a way round of 19 mm to its Node.
BARREL = {
    "a": (0, 0, "TOP"),
    "b": (0, 2, "TOP"),
    "c": (0, 5, "TOP"),
    "d": (9, 5, "TOP"),
    "e": (8.94, 0, "TOP"),
    "v": (9, 0, "TOP"),
    "w": (9, 0, "BOTTOM"),
}
ROUND = [("a", "c"), ("c", "d"), ("d", "v")]
ENDS = [("U1", "1", "a"), ("J1", "A1", "w")]


def beside(*lengths):
    """Ohms of traces of these lengths in mm that run from one point to another."""
    return TRACE * MM / sum(1 / length for length in lengths)


def test_traces_that_meet_inside_a_barrel_are_joined_to_its_via(tmp_path):
    # Two traces meet at a point of their own inside the barrel. Left apart from the via, the NET
    # would not be open: it would have the resistance and the length of the way round, 4.7 times
    # and 2.1 times what they are, with nothing to show for it.
    meet = [("a", "e"), ("a", "b"), ("b", "e")]
    board = drawing(tmp_path, BARREL, traces=[*meet, *ROUND], vias=[("v", "w")], pins=ENDS)
    report = calculate(board, SRC, DST, MODES[0], ["SIG"])
    counts, notes = report.stats["SIG"]
    (row,) = report.rows
    assert row.status == "OK" and counts["via_contacts"] == 1 and NO_LENGTH not in notes
    assert row.ohm == pytest.approx(beside(8.94, 2 + hypot(8.94, 2), 19) + TUBE, rel=1e-9)
    assert row.ohm < (beside(19) + TUBE) / 4.7
    # The way goes straight on from the end of the trace to the Node of the via.
    assert row.length == pytest.approx((9 * MM, TOP_MID + MID_BOTTOM), rel=1e-12)
    # Drawn to the Node of the via, the two traces are 0.06 mm longer and the way is as long.
    drawn = [(a, "v" if b == "e" else b) for a, b in meet]
    board = drawing(tmp_path, BARREL, traces=[*drawn, *ROUND], vias=[("v", "w")], pins=ENDS)
    whole, notes = length(board)
    assert whole.ohm == pytest.approx(beside(9, 2 + hypot(9, 2), 19) + TUBE, rel=1e-9)
    assert whole.length == pytest.approx(row.length, rel=1e-12) and row.ohm < whole.ohm


@pytest.mark.parametrize(
    "traces,lengths",
    [
        ([("a", "e")], (8.94,)),
        ([("a", "e"), ("a", "b"), ("b", "e")], (8.94, 2 + hypot(8.94, 2))),
        ([("a", "e"), ("a", "b"), ("b", "e"), ("a", "c"), ("c", "e")], None),
        # The same trace drawn twice ends there twice.
        ([("a", "e"), ("a", "e")], None),
    ],
)
def test_any_number_of_traces_that_end_at_a_point_inside_a_barrel_reach_its_via(
    tmp_path, traces, lengths
):
    # No other way leads to the via: apart from it, the NET is open.
    board = drawing(tmp_path, BARREL, traces=traces, vias=[("v", "w")], pins=ENDS)
    report = calculate(board, SRC, DST, MODES[0], ["SIG"])
    counts, notes = report.stats["SIG"]
    (row,) = report.rows
    assert row.status == "OK" and counts["via_contacts"] == 1 and NO_LENGTH not in notes
    assert row.length == pytest.approx((9 * MM, TOP_MID + MID_BOTTOM), rel=1e-12)
    if lengths:
        assert row.ohm == pytest.approx(beside(*lengths) + TUBE, rel=1e-9)


@pytest.mark.parametrize("copper", [[(3, -1, 2, 2)], [(-1, -1, 2, 2)], [(8, -1, 2, 2)]])
def test_traces_that_meet_inside_a_barrel_go_on_whatever_copper_covers_of_them(tmp_path, copper):
    # Copper of the NET over the middle of the traces, over the pin or over the barrel.
    meet = [("a", "e"), ("a", "b"), ("b", "e")]
    board = drawing(tmp_path, BARREL, traces=meet, vias=[("v", "w")], pins=ENDS, copper=copper)
    report = calculate(board, SRC, DST, MODES[0], ["SIG"])
    counts, notes = report.stats["SIG"]
    (row,) = report.rows
    assert row.status == "OK" and counts["via_contacts"] == 1 and NO_LENGTH not in notes
    assert row.length == pytest.approx((9 * MM, TOP_MID + MID_BOTTOM), rel=1e-12)


def test_end_on_copper_inside_a_barrel_ties_the_copper_to_the_via_whatever_ends_there(tmp_path):
    # The Node of the via lies 0.25 mm off the copper and its barrel of 0.5 mm reaches over the
    # edge, to where traces from elsewhere end on the copper. The pins are joined through that
    # end alone, as they are where one trace ends there.
    points = {
        "v": (2.75, 0, "TOP"),
        "w": (2.75, 0, "BOTTOM"),
        "e": (3.1, -0.28, "TOP"),
        "f": (2.75, -1.5, "TOP"),
        "p": (8, 0, "TOP", "pad"),
    }
    values = []
    for meet in (1, 2, 3):
        board = drawing(
            tmp_path,
            points,
            traces=[("f", "e")] * meet,
            vias=[("v", "w", 0.5)],
            pins=[("U1", "1", "w"), ("J1", "A1", "p")],
            copper=[(3, -1, 6, 2)],
            pad=0.2,
        )
        report = calculate(board, SRC, DST, MODES[0], ["SIG"])
        counts, notes = report.stats["SIG"]
        (row,) = report.rows
        assert row.status == "OK" and counts["via_contacts"] == 1 and counts["sheets"] == 1
        assert row.length is None and NO_LENGTH in notes
        values.append(row.ohm)
    assert values[1:] == pytest.approx(values[:1] * 2, rel=1e-9)


def test_way_past_a_barrel_does_not_turn_in_to_the_node_of_its_via(tmp_path):
    # The route from pin to pin stays on the top layer and bends inside the barrel. The via is
    # joined to it there and carries nothing, and the way is as long as the two traces.
    points = dict(BARREL, f=(8.94, 6, "TOP"))
    board = drawing(
        tmp_path,
        points,
        traces=[("a", "e"), ("e", "f")],
        vias=[("v", "w")],
        pins=[("U1", "1", "a"), ("J1", "A1", "f")],
    )
    report = calculate(board, SRC, DST, MODES[0], ["SIG"])
    (row,) = report.rows
    assert row.status == "OK" and report.stats["SIG"][0]["via_contacts"] == 1
    assert row.ohm == pytest.approx(TRACE * 14.94 * MM, rel=1e-9)
    assert row.length == pytest.approx((14.94 * MM, 0.0), rel=1e-12)


@pytest.mark.parametrize("pad,by", [(0.03, "via_contacts"), (0.07, "pad_contacts")])
@pytest.mark.parametrize("meet", [(), [("a", "b"), ("b", "e")]])
def test_trace_end_with_a_pad_inside_a_barrel_is_joined_to_its_via(tmp_path, pad, by, meet):
    # The pad of the Node where the trace ends, 0.06 mm from the middle of the barrel, falls short
    # of the Node of the via or reaches it. What the pad has joined, the barrel does not join again.
    points = dict(BARREL, e=(8.94, 0, "TOP", "pad"))
    board = drawing(tmp_path, points, traces=[("a", "e"), *meet], vias=[("v", "w")], pins=ENDS, pad=pad)
    report = calculate(board, SRC, DST, MODES[0], ["SIG"])
    counts, notes = report.stats["SIG"]
    (row,) = report.rows
    assert row.status == "OK" and NO_LENGTH not in notes
    assert counts["via_contacts"] + counts["pad_contacts"] == counts[by] == 1
    lengths = (8.94, 2 + hypot(8.94, 2)) if meet else (8.94,)
    assert row.ohm == pytest.approx(beside(*lengths) + TUBE, rel=1e-9)
    assert row.length == pytest.approx((9 * MM, TOP_MID + MID_BOTTOM), rel=1e-12)


@pytest.mark.parametrize("meet,by", [(1, "via_contacts"), (2, "pad_contacts")])
def test_end_inside_a_barrel_that_a_pad_has_joined_to_its_via_is_counted_as_before(tmp_path, meet, by):
    # The Node of the via has a pad of 0.07 mm, which reaches the end 0.06 mm from it. The rules
    # that were there have joined the two: the barrel where one trace ends, and the pad where two
    # of them meet. The barrel does not take the place of the pad, and the drawing is counted and
    # calculated as it was.
    points = dict(BARREL, v=(9, 0, "TOP", "pad"))
    traces = [("a", "e"), ("a", "b"), ("b", "e")][: 2 * meet - 1]
    board = drawing(tmp_path, points, traces=traces, vias=[("v", "w")], pins=ENDS, pad=0.07)
    report = calculate(board, SRC, DST, MODES[0], ["SIG"])
    counts, notes = report.stats["SIG"]
    (row,) = report.rows
    assert row.status == "OK" and NO_LENGTH not in notes
    assert counts["via_contacts"] + counts["pad_contacts"] == counts[by] == 1
    lengths = (8.94, 2 + hypot(8.94, 2))[:meet]
    assert row.ohm == pytest.approx(beside(*lengths) + TUBE, rel=1e-9)
    assert row.length == pytest.approx((9 * MM, TOP_MID + MID_BOTTOM), rel=1e-12)


@pytest.mark.parametrize("x,holders", [(8.85, 1), (8.95, 2), (8.2, 1)])
@pytest.mark.parametrize("meet", [1, 2])
def test_trace_end_is_joined_to_every_barrel_that_holds_it(tmp_path, x, holders, meet):
    # A tube of 0.1 mm at 9 mm and a solid barrel of 0.5 mm at 8.5 mm, which is where the pin is.
    # The end lies in the wide barrel. At 8.85 mm and at 8.95 mm the middle of the tube is nearer
    # to it, which it lies outside of and inside of.
    points = {
        "a": (0, 0, "TOP"),
        "e": (x, 0, "TOP"),
        "s": (9, 0, "TOP"),
        "t": (9, 0, "BOTTOM"),
        "v": (8.5, 0, "TOP"),
        "w": (8.5, 0, "BOTTOM"),
    }
    vias = [("s", "t"), ("v", "w", 0.5)]
    board = drawing(tmp_path, points, traces=[("a", "e")] * meet, vias=vias, pins=ENDS)
    report = calculate(board, SRC, DST, MODES[0], ["SIG"])
    counts, notes = report.stats["SIG"]
    (row,) = report.rows
    assert row.status == "OK" and counts["via_contacts"] == holders and NO_LENGTH not in notes
    assert row.ohm == pytest.approx(beside(*[x] * meet) + SOLID, rel=1e-9)
    # Straight on from the end to the Node of the via that the way takes.
    assert row.length == pytest.approx(((x + abs(x - 8.5)) * MM, TOP_MID + MID_BOTTOM), rel=1e-12)
    # The other pin at the bottom of the tube: only an end inside the tube reaches it.
    board = drawing(
        tmp_path,
        points,
        traces=[("a", "e")] * meet,
        vias=vias,
        pins=[("U1", "1", "a"), ("J1", "A1", "t")],
    )
    row, notes = length(board)
    assert row.status == ("OK" if x == 8.95 else "OPEN")
    if x == 8.95:
        assert row.ohm == pytest.approx(beside(*[x] * meet) + TUBE, rel=1e-9)
        assert row.length == pytest.approx((9 * MM, TOP_MID + MID_BOTTOM), rel=1e-12)


@pytest.mark.parametrize("nearer", [2, 5])
@pytest.mark.parametrize("meet", [1, 2])
def test_trace_end_is_joined_to_the_barrel_that_holds_it_past_nearer_vias(tmp_path, nearer, meet):
    # A solid barrel of 0.5 mm at 8.5 mm holds the end at 8.2 mm, 0.3 mm from its middle. Tubes of
    # 0.1 mm stand nearer to the end than that, each of them further from it than its own radius:
    # of the vias around the end, the one whose barrel holds it is the third or the sixth.
    tubes = [(8.2, 0.15), (8.2, -0.15), (8.29, 0.12), (8.11, -0.12), (8.2, 0.25)][:nearer]
    points = {
        "a": (0, 0, "TOP"),
        "e": (8.2, 0, "TOP"),
        "v": (8.5, 0, "TOP"),
        "w": (8.5, 0, "BOTTOM"),
    }
    vias = [("v", "w", 0.5)]
    for k, (x, y) in enumerate(tubes):
        points[f"s{k}"], points[f"t{k}"] = (x, y, "TOP"), (x, y, "BOTTOM")
        vias.append((f"s{k}", f"t{k}"))
    board = drawing(tmp_path, points, traces=[("a", "e")] * meet, vias=vias, pins=ENDS)
    report = calculate(board, SRC, DST, MODES[0], ["SIG"])
    counts, notes = report.stats["SIG"]
    (row,) = report.rows
    assert row.status == "OK" and counts["via_contacts"] == 1 and NO_LENGTH not in notes
    assert row.ohm == pytest.approx(beside(*[8.2] * meet) + SOLID, rel=1e-9)
    assert row.length == pytest.approx((8.5 * MM, TOP_MID + MID_BOTTOM), rel=1e-12)


@pytest.mark.parametrize("x", [8.94, 9])
def test_trace_end_on_a_layer_that_a_via_only_passes_is_left_apart(tmp_path, x):
    # The via has a Node on the top layer and one on the bottom layer, and none on the layer
    # between them, where the trace ends inside its barrel or on its axis. Joining the two takes
    # a point on the via that the drawing does not have. It is not done: README 03 says so.
    points = {"a": (0, 0, "MID"), "e": (x, 0, "MID"), "v": (9, 0, "TOP"), "w": (9, 0, "BOTTOM")}
    board = drawing(tmp_path, points, traces=[("a", "e")], vias=[("v", "w")], pins=ENDS)
    row, notes = length(board)
    assert row.status == "OPEN" and row.length is None


def test_resistances_do_not_depend_on_whether_a_length_is_asked_for(tmp_path):
    board = scan(DEMO)
    with board.path.open("rb") as stream:
        data = stream.read()
    for net, ends in (("CLK", ("Node3!!2", "Node6!!A2")), ("VDD", ("Node7!!3", "Node10!!B2"))):
        plain = build(board, data, net, Settings())
        routed = build(board, data, net, Settings(), route=([ends[:1]], [ends[1:]]))
        assert plain.length is None and (routed.length == [[None]]) == (net == "VDD")
        assert routed.nodes == plain.nodes and routed.size == plain.size
        assert routed.counts == plain.counts and routed.notes == plain.notes
        assert (routed.edges == plain.edges).all()
    # A pin that the NET does not have leaves the circuit as it is, for the measurement to report.
    assert build(board, data, "CLK", Settings(), route=([("Node3!!2",)], [("Node99",)])).length is None


def test_worker_processes_give_the_same_lengths(tmp_path, monkeypatch):
    board = scan(DEMO)
    plain = calculate(board, SRC, DST, MODES[3], board.nets, performance=here(monkeypatch))
    log = []
    pooled = calculate(
        board, SRC, DST, MODES[3], board.nets, performance=in_processes(monkeypatch), log=log.append
    )
    assert pooled.workers == 2 and plain.workers == 1
    assert [row.length for row in pooled.rows] == [row.length for row in plain.rows]
    assert [type(row.length) for row in pooled.rows[:2]] == [Length, Length]
    assert pooled.rows == plain.rows
    assert any("[CLK] 행렬 풀이 시작" in line and "길이 10.435 mm" in line for line in log)
    assert not any("[VDD]" in line and "길이" in line for line in log)


def test_stop_request_during_a_route_is_not_taken_for_an_error():
    board = scan(DEMO)
    reference = calculate(board, SRC, DST, MODES[0], ["CLK"]).rows

    class Stop(Exception):
        pass

    for turn in itertools.count(1):
        calls = itertools.count(1)

        def check(turn=turn, calls=calls):
            if next(calls) == turn:
                raise Stop

        try:
            rows = calculate(board, SRC, DST, MODES[0], ["CLK"], check=check).rows
        except Stop:
            continue
        # Every request to stop came out as one. With none, the result is the plain one.
        assert turn > 5 and rows == reference
        break
    with pytest.raises(Stop):
        shortest([(0, 1, 1.0, False)], 0, 1, check=lambda: (_ for _ in ()).throw(Stop()))
    # The search asks once before it lays out the links, and again after every 4,096 points
    # that it reaches, so that a long way does not hold up a request to stop.
    chain = [(k, k + 1, 1e-3, False) for k in range(10_000)]
    asked = []
    assert shortest(chain, 0, 10_000, lambda: asked.append(len(asked))).total == pytest.approx(10)
    assert asked == [0, 1, 2]

    def third():
        asked.append(len(asked))
        if len(asked) == 3:
            raise Stop

    asked.clear()
    with pytest.raises(Stop):
        shortest(chain, 0, 10_000, third)


def test_shortest_way_by_hand():
    links = [
        (0, 1, 3.0, False),
        (1, 2, 4.0, True),
        (0, 2, 9.0, False),
        (2, 3, 0.0, False),
        (7, 8, 1.0, True),
    ]
    assert shortest(links, 0, 2) == Length(3.0, 4.0) and shortest(links, 2, 0) == Length(3.0, 4.0)
    assert shortest(links, 0, 3) == Length(3.0, 4.0) and shortest(links, 0, 3).total == 7.0
    assert shortest(links, 5, 5) == Length(0.0, 0.0) and shortest([], 0, 0) == Length(0.0, 0.0)
    assert (
        shortest(links, 0, 7) is None and shortest(links, 0, 99) is None and shortest([], 0, 1) is None
    )
    # Of two ways of 7, the one with less of it in vias, whichever is listed first.
    tie = [(0, 1, 3.0, False), (1, 2, 4.0, True), (0, 2, 7.0, False)]
    assert shortest(tie, 0, 2) == shortest(tie[::-1], 0, 2) == Length(7.0, 0.0)
    tie = [(0, 1, 3.0, True), (1, 2, 4.0, False), (0, 3, 4.0, True), (3, 2, 3.0, False)]
    assert shortest(tie, 0, 2) == shortest(tie[::-1], 0, 2) == Length(4.0, 3.0)
    # Two ways of 0.3 whose sums of metres differ in the last bit are as long as each other.
    tie = [(0, 1, 0.1, False), (1, 2, 0.2, False), (0, 3, 0.25, False), (3, 2, 0.05, True)]
    assert 0.1 + 0.2 != 0.25 + 0.05
    assert shortest(tie, 0, 2) == shortest(tie[::-1], 0, 2) == Length(0.1 + 0.2, 0.0)
    # Several links between the same two vertices are each a way.
    assert shortest([(0, 1, 5.0, False), (1, 0, 2.0, True), (0, 1, 2.5, False)], 0, 1) == Length(
        0.0, 2.0
    )


@pytest.mark.parametrize("across", [1, 5, 7, 12.5, 20, 33.3])
@pytest.mark.parametrize("first", ["top", "lower"])
def test_ways_as_long_as_each_other_tell_the_one_without_vias_at_any_length(tmp_path, across, first):
    # Along the top: 0.126 mm aside, across, and 0.126 mm back. Through the layer below: a via
    # of 0.126 mm, across, and a via back. In metres the two sums are the same for some of these
    # lengths and differ in the last bit for others. Which of the two ways the search reaches the
    # far pin by first follows the order of the Nodes, so either order is drawn: the answer is the
    # rule's, not that of the order.
    ends = {"a": (0, 0, "TOP"), "b": (across, 0, "TOP")}
    top = {"c": (0, 0.126, "TOP"), "d": (across, 0.126, "TOP")}
    lower = {"e": (0, 0, "MID"), "f": (across, 0, "MID")}
    board = drawing(
        tmp_path,
        ends | (top | lower if first == "top" else lower | top),
        traces=[("a", "c"), ("c", "d"), ("d", "b"), ("e", "f")],
        vias=[("a", "e"), ("b", "f")],
        pins=[("U1", "1", "a"), ("J1", "A1", "b")],
    )
    row, _ = length(board)
    assert row.length == pytest.approx(((across + 0.252) * MM, 0.0), rel=1e-12, abs=1e-18)


def test_shortest_way_against_every_way():
    generator = random.Random(20261227)

    def every(links, start, end):
        """The least (total, in vias) over all ways that visit no vertex twice."""
        near = {}
        for a, b, metres, via in links:
            near.setdefault(a, []).append((b, metres, via))
            near.setdefault(b, []).append((a, metres, via))
        best = None
        stack = [(start, 0, 0, {start})]
        while stack:
            vertex, along, up, seen = stack.pop()
            if vertex == end:
                if best is None or (along + up, up) < best:
                    best = along + up, up
                continue
            for other, metres, via in near.get(vertex, ()):
                if other not in seen:
                    step = (along, up + metres) if via else (along + metres, up)
                    stack.append((other, *step, seen | {other}))
        return best

    found = 0
    for _ in range(400):
        size = generator.randint(2, 7)
        # Whole numbers, so that sums are exact and ways of the same length do occur.
        links = [
            (
                generator.randrange(size),
                generator.randrange(size),
                generator.randint(0, 6),
                generator.random() < 0.4,
            )
            for _ in range(generator.randint(0, 14))
        ]
        start, end = generator.randrange(size), generator.randrange(size)
        expected = every(links, start, end)
        result = shortest(links, start, end)
        shuffled = links[:]
        generator.shuffle(shuffled)
        assert shortest(shuffled, start, end) == result == shortest(links, end, start)
        if expected is None:
            assert result is None
        else:
            found += 1
            assert (result.total, result.vias) == expected and result.traces == expected[0] - expected[
                1
            ]
    assert found > 200


@pytest.fixture
def window():
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    shown = Window()
    yield shown
    shown.close()
    app.processEvents()


def test_window_shows_the_length_beside_the_resistance(window):
    board = scan(DEMO)
    window.loaded(board)
    window.finished(calculate(board, SRC, DST, MODES[3], board.nets))
    model = window.values
    assert model.headers[:5] == ["NET", "DCR (mOhm)", "길이 (mm)", "Z0 (Ω)", "상태"]
    assert model.columnCount() == 9 and len(model.rows) == 8
    assert [row[2] for row in model.rows] == [10.435, 10.0, *["–"] * 6]
    # No copper of another NET lies over or under these traces: they have no impedance.
    assert {row[3] for row in model.rows} == {"–"}
    shown = [model.data(model.index(k, 2), Qt.ItemDataRole.DisplayRole) for k in range(3)]
    assert shown == ["10.435", "10", "–"]
    # The row of a signal tells the parts of its length, and that of the power NET tells none.
    window.result_table.setCurrentIndex(model.index(0, 0))
    first = window.note.text().splitlines()[0]
    assert first == "길이 10.435 mm   ·   배선 10 mm   ·   비아 0.435 mm"
    assert "Trace 2" in window.note.text() and "길이 10.435 mm" in window.note.toolTip()
    window.result_table.setCurrentIndex(model.index(2, 0))
    assert "길이" not in window.note.text() and window.note.text().startswith("Trace 0")
    # A change of the unit of resistance leaves the length as it is.
    window.unit.setCurrentText("Ohm")
    assert model.headers[1:3] == ["DCR (Ohm)", "길이 (mm)"] and model.rows[0][2] == 10.435
    window.result_filter.setCurrentText("OK")
    assert len(model.rows) == 8 and model.rows[1][2] == 10.0
    # The resistance, the length, the impedance and the status have their widths, and the
    # terminals of single components keep theirs behind them.
    widths = [window.result_table.columnWidth(column) for column in range(9)]
    assert widths[1:6] == [126, 80, 64, 62, 86] and widths[7] == 86
    assert min(widths[6], widths[8]) >= 74


def test_window_and_workbook_show_the_length_of_a_signal_listed_among_the_power_nets(window, tmp_path):
    member, first = " DATA::Unselected||DropShape\n", " VDD -> PowerNets\n"
    board = sample(tmp_path, (member, ""), (first, first + member))
    assert board.nets == {"CLK": "Signal", "DATA": "PWR", "VDD": "PWR"}
    window.loaded(board)
    report = calculate(board, SRC, DST, MODES[0], board.nets)
    window.finished(report)
    model = window.values
    assert {row[0]: row[2] for row in model.rows} == {"CLK": 10.435, "DATA": 10.0, "VDD": "–"}
    window.result_table.setCurrentIndex(model.index([row[0] for row in model.rows].index("DATA"), 0))
    assert window.note.text().splitlines()[0] == "길이 10 mm   ·   배선 10 mm   ·   비아 0 mm"
    book = load_workbook(export(report, tmp_path / "listed.xlsx", "mOhm"))
    rows = {row[0]: row for row in book["DCR"].iter_rows(min_row=5, values_only=True)}
    assert rows["DATA"][1:8:6] == ("PWR", "OK")
    assert rows["DATA"][8:11] == pytest.approx((10.0, 10.0, 0.0)) and rows["DATA"][11:] == (None,) * 4
    assert rows["VDD"][1:8:6] == ("PWR", "OK") and rows["VDD"][8:] == (None,) * 7
    book.close()


def test_length_is_shown_to_the_tenth_of_a_micrometre(window):
    assert mm(1.23456e-3) == 1.2346 and mm(0.98765432e-3) == 0.9877 and mm(10.43504e-3) == 10.435
    board = scan(DEMO)
    report = calculate(board, SRC, DST, MODES[0], ["CLK"])
    report.rows[0].length = Length(1.23456e-3, 0.07e-6)
    window.loaded(board)
    window.finished(report)
    model = window.values
    assert model.rows[0][2] == 1.2346
    assert model.data(model.index(0, 2), Qt.ItemDataRole.DisplayRole) == "1.2346"
    window.result_table.setCurrentIndex(model.index(0, 0))
    assert window.note.text().splitlines()[0] == (
        "길이 1.2346 mm   ·   배선 1.2346 mm   ·   비아 0.0001 mm"
    )


def test_window_names_the_terminals_and_the_length_of_grouped_components(tmp_path):
    from test_component_groups import grouped_layout

    app = QApplication.instance() or QApplication([])
    board = grouped_layout(tmp_path / "star.spd")
    source, destination = Port(("LGA_A", "LGA_B")), Port(("PROBE_A", "PROBE_B", "SPARE"))
    shown = Window()
    shown.loaded(board)
    report = calculate(board, source, destination, MODES[0], ["S1", "S2", "S3", "VDD"])
    shown.finished(report)
    for row in report.rows[:3]:
        assert row.length == pytest.approx((10 * MM, 0.0), rel=1e-12)
    # The star of VDD: from the nearest pin of the one side to the nearest of the other.
    assert report.rows[3].length == pytest.approx((4 * MM, 0.0), rel=1e-12)
    shown.result_table.setCurrentIndex(shown.values.index(1, 0))
    lines = shown.note.text().splitlines()
    assert lines[0] == "LGA_A / J1 · A2  →  PROBE_B / P2 · B2"
    assert lines[1] == "길이 10 mm   ·   배선 10 mm   ·   비아 0 mm"
    shown.result_table.setCurrentIndex(shown.values.index(3, 0))
    assert "길이 4 mm   ·   배선 4 mm   ·   비아 0 mm" in shown.note.text() and "→" in shown.note.text()
    shown.close()
    app.processEvents()


def test_window_has_room_for_the_length_between_the_terminals_of_grouped_components(tmp_path):
    from test_component_groups import grouped_layout

    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    board = grouped_layout(tmp_path / "star.spd")
    source, destination = Port(("LGA_A", "LGA_B")), Port(("PROBE_A", "PROBE_B", "SPARE"))
    shown = Window()
    shown.resize(*SIZE)
    shown.show()
    shown.loaded(board)
    shown.finished(calculate(board, source, destination, MODES[0], ["S1", "S2", "S3", "VDD"]))
    app.processEvents()
    table = shown.result_table
    widths = [table.columnWidth(column) for column in range(9)]
    assert widths[1:5] == [126, 80, 64, 62] and min(widths[5], widths[7]) >= 150
    # The names of the NETs can give the length its room and no more than that, so a table
    # that had every column in view before there was a length still has. The table of the
    # NETs to choose from keeps the width of its names.
    assert table.least + widths[2] == shown.net_table.least == 176
    # On a screen that has the room, the window is wider by the two columns.
    assert SIZE[0] == 1230 + widths[2] + widths[3]
    # The widths of the terminals follow the font, which differs from one system to the next:
    # whatever they are, the names take what the others leave down to their least width, and
    # only below that is anything out of view.
    rest = sum(widths[1:])
    for change in (0, -widths[2], -300, 300):
        shown.resize(SIZE[0] + change, SIZE[1])
        app.processEvents()
        room = table.viewport().width()
        assert table.columnWidth(0) == max(96, room - rest)
        assert bool(table.horizontalScrollBar().maximum()) == (room < rest + 96)
    shown.close()
    app.processEvents()


def test_workbook_lists_the_length_and_its_parts_after_the_status(tmp_path):
    board = scan(DEMO)
    report = calculate(board, SRC, DST, MODES[3], board.nets)
    book = load_workbook(export(report, tmp_path / "length.xlsx", "mOhm"))
    sheet = book["DCR"]
    assert [cell.value for cell in sheet[4]] == [
        "NET",
        "분류",
        "입력 RefDes",
        "입력 핀",
        "출력 RefDes",
        "출력 핀",
        "DCR (mOhm)",
        "상태",
        "길이 (mm)",
        "배선 (mm)",
        "비아 (mm)",
        "Z0 (Ω)",
        "Z0 최소 (Ω)",
        "Z0 최대 (Ω)",
        "Z0 구간 (mm)",
    ]
    assert sheet.auto_filter.ref == "A4:O12"
    rows = list(sheet.iter_rows(min_row=5, values_only=True))
    assert rows[0][:2] == ("CLK", "Signal") and rows[0][8:11] == pytest.approx((10.435, 10.0, 0.435))
    assert rows[1][:2] == ("DATA", "Signal") and rows[1][8:11] == pytest.approx((10.0, 10.0, 0.0))
    assert rows[0][11:] == rows[1][11:] == (None,) * 4
    assert all(row[0] == "VDD" and row[7] == "OK" and row[8:] == (None,) * 7 for row in rows[2:])
    assert [sheet.cell(5, column).data_type for column in (9, 10, 11)] == ["n", "n", "n"]
    assert sheet.cell(5, 9).number_format == "0.000###"
    # A row without a length is ruled like the rows that have one.
    assert [sheet.cell(7, column).border.bottom.style for column in (8, 9, 11, 15)] == ["thin"] * 4
    assert sheet.cell(5, 15).border.bottom.style == "thin"
    book.close()
    # A result with no length at all has the headings and nothing under them, which keeps
    # a large table of power NETs as fast to write and as small as it was.
    power = calculate(board, SRC, DST, MODES[3], ["VDD"])
    book = load_workbook(export(power, tmp_path / "power.xlsx", "mOhm"))
    sheet = book["DCR"]
    assert [sheet.cell(4, column).value for column in (9, 10, 11)] == [
        "길이 (mm)",
        "배선 (mm)",
        "비아 (mm)",
    ]
    assert sheet.max_row == 10 and sheet.cell(5, 8).border.bottom.style == "thin"
    for line in range(5, 11):
        for column in (9, 10, 11):
            assert sheet.cell(line, column).value is None
            assert sheet.cell(line, column).border.bottom.style is None
    book.close()
