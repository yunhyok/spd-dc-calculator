import random
import time
from collections import defaultdict
from math import log, pi, sqrt
from pathlib import Path

import numpy as np
import pytest
from openpyxl import load_workbook
from shapely import box

from spd_dc import model
from spd_dc.export import export
from spd_dc.measure import MODES, Port, calculate, plan
from spd_dc.model import Settings, _covered_diagonals, _step
from spd_dc.network import solve
from spd_dc.sheet import sheet
from spd_dc.spd import number, scan

DEMO = Path(__file__).resolve().parents[1] / "spd_dc" / "Demo.spd"
SRC, DST = Port("DUT"), Port("LGA")
SIGMA = 5.8e7


def sample(tmp_path, *changes):
    data = DEMO.read_text(encoding="utf8")
    for old, new in changes:
        assert old in data
        data = data.replace(old, new)
    path = tmp_path / "Test Layout.spd"
    path.write_text(data, encoding="utf8")
    return scan(path)


def test_real_units_and_selection():
    b = scan(DEMO)
    assert b.inactive == {"DATA"}
    assert b.nets == {"CLK": "Signal", "DATA": "Signal", "VDD": "PWR"}
    assert b.layers["Signal$BOTTOM"].z - b.layers["Signal$TOP"].z == pytest.approx(0.000435)
    assert b.pads["BARREL"].inner == pytest.approx(80e-6)
    assert number("5mil") == pytest.approx(127e-6)
    assert number("2.5E1u") == pytest.approx(25e-6)
    assert number("5m") == pytest.approx(0.005)
    with pytest.raises(ValueError):
        number("42parsecs")


def test_series_trace_via_and_unselected_signal():
    b = scan(DEMO)
    r = calculate(b, SRC, DST, MODES[0], ["CLK", "DATA"])
    clk, data = r.rows
    assert data.ohm == pytest.approx(0.010 / (SIGMA * 35e-6 * 0.2e-3))
    barrel = pi * ((0.1e-3) ** 2 - (0.08e-3) ** 2)
    assert clk.ohm == pytest.approx(
        0.005 / (SIGMA * 35e-6) * (1 / 0.12e-3 + 1 / 0.2e-3) + 0.435e-3 / (SIGMA * barrel)
    )
    assert data.status == clk.status == "OK"


@pytest.mark.parametrize(
    "layer,trace,width",
    [("", "", 100), (" Width = 60u", "", 60), (" Width = 60u", "+ Width = 0.1mm", 100)],
)
def test_trace_width_for_resistance_and_anonymous_copper(tmp_path, layer, trace, width):
    changes = ((" Width = 0.20mm", layer), ("+ Width = 0.2mm", trace))
    b = sample(tmp_path, *changes)
    result = calculate(b, SRC, DST, MODES[0], ["DATA"], Settings(analysis="precision"))
    assert result.rows[0].ohm == pytest.approx(0.010 / (SIGMA * 35e-6 * width * 1e-6))
    assert result.stats["DATA"][0]["default_width"] == int(not layer and not trace)

    # The copper begins 40 µm from the centre line. Only the 100 µm trace reaches it.
    probe = (".EndShape", "Box2+ 4mm 9.04mm 1mm 0.5mm\n.EndShape")
    assert ("DATA" in sample(tmp_path, *changes, probe).islands) == (width == 100)


def test_finish_uses_actual_trace_widths_and_taper_before_angle(tmp_path):
    b = sample(
        tmp_path,
        angle(45),
        ("Signal$TOP Thickness = 35u Material = Copper Width = 0.20mm", "Signal$TOP Thickness = 35u"),
        ("+ Width = 0.2mm", "+ EndingWidth = 120u"),
    )
    # The omitted start uses 100 µm. CLK inherits 200 µm on BOTTOM and uses 0.12 mm on TOP.
    assert b.trace_widths_um() == [100, 120, 200]
    pairs = ((100, 80), (120, 100))
    opts = Settings(analysis="precision", finish_um=pairs)
    events = []
    result = calculate(b, SRC, DST, MODES[0], ["DATA"], opts, log=events.append)
    # Substitutions are simultaneous, so 120 becomes 100 once. The angle costs 35 µm.
    assert result.rows[0].ohm == pytest.approx(0.01 * log(65 / 45) / (SIGMA * 35e-6 * 20e-6))
    assert result.stats["DATA"][0]["default_width"] == 1
    assert any("120 → 100 µm" in event for event in events)
    plain = calculate(b, SRC, DST, MODES[0], ["DATA"], Settings(finish_um=pairs))
    assert plain.rows[0].ohm == pytest.approx(0.01 * log(85 / 65) / (SIGMA * 35e-6 * 20e-6))
    path = tmp_path / "finish.xlsx"
    export(result, path, "mOhm")
    book = load_workbook(path)
    assert list(book["Finish"].values)[4:] == list(pairs)
    assert "Finish" in book["DCR"]["A1"].value
    book.close()


def test_finish_angle_replaces_spd_per_layer_and_can_be_cleared(tmp_path):
    board = sample(tmp_path, angle(75))
    pairs = (("Signal$TOP", 45),)
    args = board, SRC, DST, MODES[0], ["DATA"]
    settings = Settings(analysis="precision", finish_um=((200, 160),), angles_deg=pairs)
    report = calculate(*args, settings)
    assert report.rows[0].ohm == pytest.approx(0.010 / (SIGMA * 35e-6 * 125e-6))
    assert board.layers["Signal$TOP"].trace_angle == 75
    book = load_workbook(export(report, tmp_path / "angles.xlsx", "Ohm"))
    try:
        top, bottom = list(book["Stackup"].iter_rows(min_row=5, values_only=True))
        assert top[2:4] == (45, "사용자 지정") and top[4:] == pytest.approx((35, 70, 75))
        assert bottom[2:] == (90, "기본값", 0, 0, 90)
    finally:
        book.close()
    default = calculate(*args, Settings(analysis="precision"))
    assert calculate(*args, Settings(angles_deg=pairs)).rows == default.rows
    too_thin = Settings(analysis="precision", finish_um=((200, 70),), angles_deg=pairs)
    result = calculate(*args, too_thin)
    assert result.rows[0].status == "ERROR" and "좁은 면" in result.stats["DATA"][1]


def test_finish_rechecks_unselected_trace_without_changing_original_copper(tmp_path):
    # The island touches only CLK until DATA's edge reaches it, 80 µm away.
    b = sample(
        tmp_path,
        ("+ Width = 0.2mm", "+ Width = 100u"),
        (".EndShape", "Box2+ 4mm 9.08mm 1mm 2mm\n.EndShape"),
    )
    assert set(b.islands) == {"CLK"} and not b.conflicts
    options = Settings(analysis="precision", finish_um=((100, 200),))
    wide = calculate(b, SRC, DST, MODES[0], ["CLK"], options)
    assert wide.rows[0].status == "ERROR"
    assert set(wide.board.conflicts) == {"CLK", "DATA"} and not wide.board.islands
    assert set(b.islands) == {"CLK"} and not b.conflicts
    restored = calculate(wide.board, SRC, DST, MODES[0], ["CLK"], Settings(analysis="precision"))
    assert restored.rows[0].status == "OK" and not restored.board.conflicts
    assert restored.board.notes == b.notes


def test_reused_via_span_keeps_individual_conductivity(tmp_path):
    via = "UpperNode = Node4::CLK LowerNode = Node5::CLK PadStack = BARREL"
    board = sample(tmp_path, (via, f"{via} Conductivity = 2.9e7\nVia2::CLK {via}"))
    clk = calculate(board, SRC, DST, MODES[0], ["CLK"]).rows[0]
    barrel = pi * ((0.1e-3) ** 2 - (0.08e-3) ** 2)
    trace = 0.005 / (SIGMA * 35e-6) * (1 / 0.12e-3 + 1 / 0.2e-3)
    assert clk.ohm == pytest.approx(trace + 0.435e-3 / ((2.9e7 + SIGMA) * barrel))


def angle(value, layer="TOP"):
    return (
        ".Package $Demo",
        f".Package $Demo\n.TrapezoidalTraceAngle Layer = Signal${layer} Angle = {value}",
    )


@pytest.mark.parametrize("analysis", ["standard", "precision"])
@pytest.mark.parametrize("degrees", ["7.5e+01", "105deg"])
def test_mirrored_cross_sections_use_same_area_and_leave_vias_alone(tmp_path, analysis, degrees):
    b = sample(tmp_path, angle(degrees))
    records = []
    report = calculate(
        b, SRC, DST, MODES[0], ["DATA", "CLK"], Settings(analysis=analysis), log=records.append
    )
    # For 75 degrees the top is narrower by 2*t*(2-sqrt(3)). At 105 the two faces swap.
    loss = 35e-6 * (2 - sqrt(3))
    barrel = pi * ((0.1e-3) ** 2 - (0.08e-3) ** 2)
    clk, data = report.rows
    expected = 0.005 / (SIGMA * 35e-6) * (1 / (0.12e-3 - loss) + 1 / 0.2e-3)
    assert clk.ohm == pytest.approx(expected + 0.435e-3 / (SIGMA * barrel), rel=1e-11)
    assert data.ohm == pytest.approx(0.01 / (SIGMA * 35e-6 * (0.2e-3 - loss)), rel=1e-11)
    assert report.stats["CLK"][0]["angled_traces"] == 1
    assert any("배선 단면 · Signal$TOP" in text for text in records)
    assert any("경사층 Trace 1개" in text for text in records)


def test_explicit_90_is_identical_to_absent_and_pours_are_unchanged(tmp_path):
    def solve(board):
        return calculate(board, SRC, DST, MODES[0], ["DATA", "VDD"]).rows

    flat = solve(scan(DEMO))
    assert solve(sample(tmp_path, angle(90))) == flat
    tilted = solve(sample(tmp_path, angle(60)))
    assert tilted[0].ohm > flat[0].ohm and tilted[1] == flat[1]


def test_etched_taper_with_individual_thickness_and_continuation(tmp_path):
    b = sample(
        tmp_path,
        ("Patch1 ", '.tRaPeZoiDalTraceAngle Layer="Signal$TOP"\n+ Angle = 45°\nPatch1 '),
        ("+ Width = 0.2mm", "+ Width = 0.2mm EndingWidth = 0.4mm Thickness = 20u"),
    )
    value = calculate(b, SRC, DST, MODES[0], ["DATA"]).rows[0].ohm
    # The inverse of a linearly varying area integrates to a logarithmic mean.
    assert value == pytest.approx(0.01 * log(380 / 180) / (SIGMA * 20e-6 * 200e-6), rel=1e-11)


def test_taper_clipped_at_a_plane_reduces_each_exposed_segment_once(tmp_path):
    copper = (".Shape Pour", ".Shape Pour\nBox2::DATA+ 4mm 8mm 2mm 2mm")

    def solve(w, *changes):
        taper = ("+ Width = 0.2mm", f"+ Width = {w}u EndingWidth = {w + 100}u")
        board = sample(tmp_path, copper, taper, *changes)
        result = calculate(board, SRC, DST, MODES[0], ["DATA"])
        assert result.rows[0].status == "OK" and result.stats["DATA"][0]["sheets"] == 1
        return result.rows[0].ohm

    assert solve(235, angle(45)) == pytest.approx(solve(200), rel=1e-8)


@pytest.mark.parametrize("degrees", ["0", "180", "-3", "NaN", "inf", "25u", ""])
def test_invalid_trace_angle_does_not_fall_back_to_rectangle(tmp_path, degrees):
    with pytest.raises(ValueError, match="단면 각도"):
        sample(tmp_path, angle(degrees))


def test_ambiguous_angle_and_unknown_layers(tmp_path):
    with pytest.raises(ValueError, match="중복"):
        sample(tmp_path, angle(90), angle(85))
    with pytest.raises(ValueError, match="중복"):
        sample(tmp_path, angle("90 angle=85"))
    with pytest.raises(ValueError, match="도체층"):
        sample(tmp_path, angle(80, "unknown"))


@pytest.mark.parametrize("end", [60, 70])
def test_impossible_narrow_face_reports_only_the_affected_net(tmp_path, end):
    b = sample(tmp_path, angle(45), ("+ Width = 0.2mm", f"+ Width = 0.2mm EndingWidth = {end}u"))
    r = calculate(b, SRC, DST, MODES[0], ["CLK", "DATA"])
    assert [v.status for v in r.rows] == ["OK", "ERROR"]
    assert r.rows[1].ohm is None and "좁은 면" in r.stats["DATA"][1]


def test_stackup_in_excel_preserves_angle_source_and_trace_count(tmp_path):
    b = sample(tmp_path, angle(45, "BOTTOM"))
    r = calculate(b, SRC, DST, MODES[0], ["CLK"])
    book = load_workbook(export(r, tmp_path / "angle.xlsx", "Ohm"))
    try:
        assert book["NET"]["M5"].value == 1
        layers = list(book["Stackup"].iter_rows(min_row=5, values_only=True))
        assert layers[0] == ("Signal$TOP", 35, 90, "기본값", 0, 0)
        assert layers[1][:4] == ("Signal$BOTTOM", 35, 45, "SPD")
        assert layers[1][4:] == pytest.approx((35, 70))
    finally:
        book.close()


@pytest.mark.parametrize(
    "gap,diagonal,covered",
    [
        (200, "", 2),
        (200, "Width = 200u", 2),
        (200, "EndingWidth = 200u Thickness = 0.035mm", 2),
        (200, "Material = UnknownMetal", 0),
        (200, "Thickness = 70u Conductivity = 2.9e7", 0),
        (200, None, 1),
        (200, "repeated", 3),
        (210, "", 0),  # A real gap between parallel traces needs the diagonal copper.
        (202, "", 2),  # A slit this narrow is closed by the diagonals that are drawn over it.
        (200, "Width = 201u", 0),
        (200, "EndingWidth = 210u", 0),
        (200, "Thickness = 70u", 0),
    ],
)
def test_parallel_strips_do_not_double_count_filled_diagonals(tmp_path, gap, diagonal, covered):
    # Rotated 3-4-5 rectangle. The two lumped ports short the short sides.
    nodes = ["Node1!!1", "Node2!!A1", "Node12!!A3", "Node13!!13"]
    corners = [(0, 0), (400, 300), (400 - 0.6 * gap, 300 + 0.8 * gap), (-0.6 * gap, 0.8 * gap)]
    lines = [
        f"{name}::DATA X = {x:g}u Y = {y:g}u Layer = Signal$TOP"
        for name, (x, y) in zip(nodes, corners, strict=True)
    ]
    for k, (i, j) in enumerate([(0, 2), (1, 0), (1, 2), (2, 3), (3, 1), (0, 3)]):
        if k == 4 and diagonal is None:
            continue
        attrs = diagonal if k in (0, 4) and diagonal not in (None, "repeated") else ""
        lines.append(f"Trace{10 + k}::DATA StartingNode = {nodes[i]} EndingNode = {nodes[j]} {attrs}")
    if diagonal == "repeated":
        lines.append("Trace20::DATA StartingNode = Node12!!A3::DATA EndingNode = Node1!!1::DATA")
    # An extra common neighbour must not hide the two rectangle corners.
    lines.extend(
        [
            "Node14::DATA X = 2mm Y = -2mm Layer = Signal$TOP",
            "Trace21::DATA StartingNode = Node1!!1::DATA EndingNode = Node14::DATA",
            "Trace22::DATA StartingNode = Node12!!A3::DATA EndingNode = Node14::DATA",
        ]
    )
    board = sample(
        tmp_path,
        ("Node1!!1::DATA X = 0mm Y = 9mm Layer = Signal$TOP", "\n".join(lines)),
        ("Node2!!A1::DATA X = 10mm Y = 9mm Layer = Signal$TOP", ""),
        (
            "Trace1::DATA StartingNode = Node1!!1::DATA EndingNode = Node2!!A1::DATA\n+ Width = 0.2mm",
            "",
        ),
        ("1 $Demo.Node1!!1::DATA", "1 $Demo.Node1!!1::DATA\n13 $Demo.Node13!!13::DATA"),
        ("A1 $Demo.Node2!!A1::DATA", "A1 $Demo.Node2!!A1::DATA\nA3 $Demo.Node12!!A3::DATA"),
    )
    report = calculate(board, SRC, DST, MODES[0], ["DATA"])
    assert report.stats["DATA"][0]["covered_traces"] == covered
    bypass = np.hypot(2000, 2000) + np.hypot(2000 - corners[2][0], -2000 - corners[2][1])
    resistance = 1 / (SIGMA * 35e-6 * 200 * (2 / 500 + 1 / bypass))
    if covered:
        assert report.rows[0].ohm == pytest.approx(resistance)
    else:
        assert 0 < report.rows[0].ohm < resistance


def rectangle(tmp_path, turn, *changes, short=200.0, grid=0.001, width=None, long=500.0, at=(0.0, 0.0)):
    """Four traces around a rectangle 500 um long and its diagonals. The ports short its short sides.

    The corners are kept to grid, in micrometres, as a drawing keeps them to its resolution. With
    one of them at the origin that corner is exact, so a rectangle elsewhere is off by more.
    """
    c, s = np.cos(np.radians(turn)), np.sin(np.radians(turn))
    corners = [
        (0, 0),
        (long * c, long * s),
        (long * c - short * s, long * s + short * c),
        (-short * s, short * c),
    ]
    corners = [(x + at[0], y + at[1]) for x, y in corners]
    nodes = ["Node1!!1", "Node2!!A1", "Node12!!A3", "Node13!!13"]
    lines = [
        f"{name}::DATA X = {round(x / grid) * grid:.4f}u Y = {round(y / grid) * grid:.4f}u Layer = Signal$TOP"
        for name, (x, y) in zip(nodes, corners, strict=True)
    ]
    drawn = f" Width = {width}u" if width else ""
    lines += [
        f"Trace{10 + k}::DATA StartingNode = {nodes[i]} EndingNode = {nodes[j]}{drawn}"
        for k, (i, j) in enumerate([(0, 2), (1, 0), (1, 2), (2, 3), (3, 1), (0, 3)])
    ]
    board = sample(
        tmp_path,
        ("Node1!!1::DATA X = 0mm Y = 9mm Layer = Signal$TOP", "\n".join(lines)),
        ("Node2!!A1::DATA X = 10mm Y = 9mm Layer = Signal$TOP", ""),
        (
            "Trace1::DATA StartingNode = Node1!!1::DATA EndingNode = Node2!!A1::DATA\n+ Width = 0.2mm",
            "",
        ),
        ("1 $Demo.Node1!!1::DATA", "1 $Demo.Node1!!1::DATA\n13 $Demo.Node13!!13::DATA"),
        ("A1 $Demo.Node2!!A1::DATA", "A1 $Demo.Node2!!A1::DATA\nA3 $Demo.Node12!!A3::DATA"),
        *changes,
    )
    report = calculate(board, SRC, DST, MODES[0], ["DATA"])
    return report.rows[0].ohm, report.stats["DATA"][0]["covered_traces"]


@pytest.mark.parametrize("degrees", [89.99, 75, 45, 105])
def test_sloped_walls_do_not_bring_filled_diagonals_back(tmp_path, degrees):
    # The sides meet where they were drawn, at the wide face. That the wire which carries the
    # current is narrower leaves no gap between them.
    loss = 35 * abs(1 / np.tan(np.radians(degrees)))
    sides = 500 / (SIGMA * 35e-6 * 2 * (200 - loss))
    value, covered = rectangle(tmp_path, 0, angle(degrees))
    assert covered == 2
    assert value == pytest.approx(sides, rel=1e-9)
    # A gap at the wide face still needs the copper of the diagonals.
    value, covered = rectangle(tmp_path, 0, angle(degrees), short=210)
    assert not covered and value < 0.9 * sides


# Resolutions of drawings, in micrometres: 1 nm, 10 nm, 0.1 um, 0.01 mil and 1 um.
@pytest.mark.parametrize("grid", [0.001, 0.01, 0.1, 0.254, 1.0])
@pytest.mark.parametrize("turn", [7.5, 17.3, 30, 45, 233.1])
@pytest.mark.parametrize("width", [200, 75])
def test_turned_rectangle_with_rounded_corners_is_still_filled(tmp_path, width, turn, grid):
    # A drawing keeps its coordinates to a resolution, so the corners of a turned rectangle are
    # off by part of that, and its diagonals are no longer equal to the last digit.
    value, covered = rectangle(tmp_path, turn, short=width, grid=grid, width=width)
    assert covered == 2
    assert value == pytest.approx(500 / (SIGMA * 35e-6 * 2 * width), rel=max(1e-4, 3 * grid / 500))
    assert not rectangle(tmp_path, turn, short=width + 10, grid=grid, width=width)[1]


@pytest.mark.parametrize("turn", [17.3, 90.1, 144.3, 305.3])
@pytest.mark.parametrize("width", [200, 75])
def test_rounded_rectangle_away_from_the_origin_is_still_filled(tmp_path, width, turn):
    # No corner is exact here. The diagonals of the wider one differ by up to 1.9 um on this grid.
    value, covered = rectangle(tmp_path, turn, short=width, grid=1.0, width=width, at=(123.4, 567.8))
    assert covered == 2
    assert value == pytest.approx(500 / (SIGMA * 35e-6 * 2 * width), rel=6e-3)


def test_very_wide_traces_are_allowed_a_share_of_their_width(tmp_path):
    # Corners kept to 0.1 mil leave these diagonals 5.1 um apart, which is more than the 3 um that
    # narrower traces are allowed and a part in 1600 of this width.
    value, covered = rectangle(
        tmp_path, 18.9, short=8000, grid=2.54, width=8000, long=40000, at=(123.4, 567.8)
    )
    assert covered == 2
    assert value == pytest.approx(40000 / (SIGMA * 35e-6 * 2 * 8000), rel=1e-3)


@pytest.mark.parametrize(
    "width,short,turn", [(200, 1.0, 0), (200, 1.4, 0), (200, 1.6, 30), (20, 0.5, 0)]
)
def test_rectangle_thinner_than_the_allowance_keeps_its_long_sides(tmp_path, width, short, turn):
    # Its long sides are as far from each other as the allowance, and would pass for diagonals of
    # each other. With all four long traces left out the NET was open.
    value, covered = rectangle(tmp_path, turn, short=short, grid=0.0001, width=width)
    assert covered == 2
    assert value == pytest.approx(500 / (SIGMA * 35e-6 * 2 * width), rel=1e-6)


def left_out(corners, pairs, width, check=lambda: None):
    """The links that the rule leaves out of traces drawn between corners in um.

    A pair of corners is of this width, unless it names another as its third.
    """
    points = [("TOP", x * 1e-6, y * 1e-6) for x, y in corners]
    wires = defaultdict(dict)
    for edge, (i, j, *other) in enumerate(pairs):
        kind = (other[0] if other else width) * 1e-6, ("Copper", 35e-6)
        wires[i, *kind][j] = wires[j, *kind][i] = [edge]
    return {pairs[edge] for edge in _covered_diagonals(points, wires, {}, check)}


def groups(count, links):
    """How many groups of joined corners the links leave."""
    group = list(range(count))
    for i, j in links:
        group = [group[i] if g == group[j] else g for g in group]
    return len(set(group))


def test_thin_rectangles_keep_the_side_they_share():
    # Two rectangles of 500 um by 25 um, one on the other. The side between them and a diagonal of
    # each make a quadrilateral whose diagonals differ by 2.5 um, which the allowance takes for a
    # rectangle: that side would be covered by diagonals that are themselves left out.
    corners = [(0, 0), (500, 0), (0, 25), (500, 25), (0, 50), (500, 50)]
    sides = [(0, 1), (2, 3), (4, 5), (0, 2), (2, 4), (1, 3), (3, 5)]
    diagonals = [(0, 3), (1, 2), (2, 5), (3, 4)]
    assert left_out(corners, sides + diagonals, 200) == set(diagonals)


def rows(columns, tiers, long, short, turn, grid, at=(123.4, 567.8)):
    """Corners, sides and diagonals of rows of rectangles, turned and kept to grid, in um."""
    c, s = np.cos(np.radians(turn)), np.sin(np.radians(turn))
    corners = [
        (
            round((at[0] + k * long * c - m * short * s) / grid) * grid,
            round((at[1] + k * long * s + m * short * c) / grid) * grid,
        )
        for m in range(tiers + 1)
        for k in range(columns + 1)
    ]

    def node(k, m):
        return m * (columns + 1) + k

    sides = [(node(k, m), node(k + 1, m)) for m in range(tiers + 1) for k in range(columns)]
    sides += [(node(k, m), node(k, m + 1)) for m in range(tiers) for k in range(columns + 1)]
    diagonals = [(node(k, m), node(k + 1, m + 1)) for m in range(tiers) for k in range(columns)]
    diagonals += [(node(k + 1, m), node(k, m + 1)) for m in range(tiers) for k in range(columns)]
    return corners, sides, diagonals


@pytest.mark.parametrize(
    "width,long,short,grid",
    [
        (100, 10000, 100, 1.0),
        (200, 2500, 25, 0.254),
        (60, 6000, 30, 0.1),
        (200, 20000, 10, 0.01),
        # Here the rounding is 10 and 100 times finer than what tells the two readings apart.
        (100, 20000, 100, 0.1),
        (100, 20000, 100, 0.01),
    ],
)
def test_rows_of_rounded_rectangles_lose_their_diagonals_and_nothing_else(width, long, short, grid):
    # The side between two rows is as long as their diagonals to within the rounding, and passes
    # for a diagonal of the quadrilateral that it makes with one of each. Which of them was left
    # out went by their lengths, and so by the turn: diagonals stayed, or that side went.
    for turn in range(3, 360, 7):
        for columns, tiers in ((1, 2), (3, 3)):
            corners, sides, diagonals = rows(columns, tiers, long, short, turn, grid)
            assert left_out(corners, sides + diagonals, width) == set(diagonals), (turn, columns)


@pytest.mark.parametrize(
    "width,long,short,grid,turn",
    [
        (100, 10000, 100, 1.0, 144.3),
        (100, 10000, 100, 1.0, 305.3),
        (200, 2500, 25, 1.0, 17.3),
        (200, 2500, 25, 0.254, 305.3),
    ],
)
def test_three_traces_side_by_side_are_not_joined_by_rounded_diagonals(
    tmp_path, width, long, short, grid, turn
):
    # Three traces with a rung at each end and the diagonals of the two rectangles between them.
    # With diagonals left in, and the trace in the middle left out for them, the resistance was
    # 25% or 40% low at these turns.
    corners, sides, diagonals = rows(1, 2, long, short, turn, grid)
    nodes = ["Node1!!1", "Node2!!A1", "Node13!!13", "Node12!!A3", "Node14!!14", "Node15!!A4"]
    lines = [
        f"{name}::DATA X = {x:.4f}u Y = {y:.4f}u Layer = Signal$TOP"
        for name, (x, y) in zip(nodes, corners, strict=True)
    ]
    lines += [
        f"Trace{10 + k}::DATA StartingNode = {nodes[i]} EndingNode = {nodes[j]} Width = {width}u"
        for k, (i, j) in enumerate(sides + diagonals)
    ]
    board = sample(
        tmp_path,
        ("Node1!!1::DATA X = 0mm Y = 9mm Layer = Signal$TOP", "\n".join(lines)),
        ("Node2!!A1::DATA X = 10mm Y = 9mm Layer = Signal$TOP", ""),
        (
            "Trace1::DATA StartingNode = Node1!!1::DATA EndingNode = Node2!!A1::DATA\n+ Width = 0.2mm",
            "",
        ),
        (
            "1 $Demo.Node1!!1::DATA",
            "1 $Demo.Node1!!1::DATA\n13 $Demo.Node13!!13::DATA\n14 $Demo.Node14!!14::DATA",
        ),
        (
            "A1 $Demo.Node2!!A1::DATA",
            "A1 $Demo.Node2!!A1::DATA\nA3 $Demo.Node12!!A3::DATA\nA4 $Demo.Node15!!A4::DATA",
        ),
    )
    report = calculate(board, SRC, DST, MODES[0], ["DATA"])
    assert report.stats["DATA"][0]["covered_traces"] == 4
    assert report.rows[0].ohm == pytest.approx(long / (SIGMA * 35e-6 * 3 * width), rel=5e-4)


def test_rounded_rectangle_thinner_than_the_allowance_keeps_two_of_its_long_links():
    # Its two long sides and its two diagonals are one trace four times, to within the rounding.
    # Two of a kind are left out, and the two of the other kind carry the current.
    rng = random.Random(11)
    for _ in range(300):
        width, short = rng.choice([60, 100, 200]), rng.choice([0.3, 0.5, 1.0, 1.4])
        long, grid = rng.choice([500, 2000, 10000]), rng.choice([0.0001, 0.001, 0.01])
        at = rng.uniform(-2e4, 2e4), rng.uniform(-2e4, 2e4)
        corners, sides, diagonals = rows(1, 1, long, short, rng.uniform(0, 360), grid, at)
        gone = left_out(corners, sides + diagonals, width)
        assert gone in (set(diagonals), {(0, 1), (2, 3)}), (corners, width)


def test_diagonal_of_an_exact_rectangle_is_left_out_as_before():
    # Three rectangles of 500 um by 25 um in a pile, of which the lowest has no lower side and the
    # highest no upper one. The two sides of the one between them pass for diagonals as well, and
    # need less to stay than its diagonal does. Its corners are exact, so its diagonal goes.
    corners = [(k * 500, m * 25) for m in range(4) for k in range(2)]
    rungs = [(0, 2), (1, 3), (2, 4), (3, 5), (4, 6), (5, 7)]
    assert left_out(corners, rungs + [(2, 3), (4, 5), (0, 3), (2, 5), (4, 7)], 200) == {(2, 5)}


def turned(corners, turn, grid, at=(1234.5, -987.6)):
    """The corners of a drawing in um after it is turned, moved and kept to grid."""
    c, s = np.cos(np.radians(turn)), np.sin(np.radians(turn))
    return [
        (round((at[0] + x * c - y * s) / grid) * grid, round((at[1] + x * s + y * c) / grid) * grid)
        for x, y in corners
    ]


def pile(cells, long, short, ends, fork=False):
    """Corners and links of long rectangles in a pile, each with both diagonals, and the diagonals.

    ends says what the first and the last have for an outer side: a width in um, or None for no
    side at all. A fork is two traces from a further corner to the two ends of the first side.
    """
    corners = [(k * long, m * short) for m in range(cells + 1) for k in (0, 1)]
    pairs, diagonals = [], []
    for m in range(cells + 1):
        if m in (0, cells):
            pairs += [(2 * m, 2 * m + 1, ends)] if ends else []
        else:
            pairs.append((2 * m, 2 * m + 1))
        if m < cells:
            pairs += [(2 * m, 2 * m + 2), (2 * m + 1, 2 * m + 3)]
            diagonals += [(2 * m, 2 * m + 3), (2 * m + 1, 2 * m + 2)]
    if fork:
        corners.append((0, -short))
        pairs += [(len(corners) - 1, 0), (len(corners) - 1, 1)]
    return corners, pairs + diagonals, diagonals


@pytest.mark.parametrize("ends,fork", [(None, False), (150, False), (100, True)])
def test_pile_between_cells_that_are_not_filled_is_read_as_drawn_once_turned(ends, fork):
    # A cell without its outer side, or with one of another width, is not filled, and its diagonals
    # are traces. With one of them, the side that it shares with the pile passes for a diagonal,
    # and needs less to stay than the diagonals of the pile do: turned, the pile lost its sides and
    # kept its diagonals, where the corners were a thousand times finer than what tells them apart.
    corners, pairs, diagonals = pile(6, 20000, 100, ends, fork)
    filled = set(diagonals) if fork else set(diagonals[2:-2])
    assert left_out(corners, pairs, 100) == filled
    rng = random.Random(5)
    for turn in range(3, 360, 17):
        for grid in (0.001, 0.01):
            # Neither the numbers of the corners nor the order of the links say anything.
            number = rng.sample(range(len(corners)), len(corners))
            placed = [corners[number.index(n)] for n in range(len(corners))]
            mixed = rng.sample([(number[i], number[j], *other) for i, j, *other in pairs], len(pairs))
            gone = left_out(turned(placed, turn, grid), mixed, 100)
            assert gone == {(number[i], number[j]) for i, j in filled}, (turn, grid)


@pytest.mark.parametrize("cells,ends", [(5, 150), (6, None), (8, 150)])
def test_pile_that_is_not_whole_is_read_as_drawn_where_its_largest_numbers_end_in_a_nought(cells, ends):
    # Turned by 30 degrees about (1234.5, -987.6) um and kept to 0.1 um, every number of 10 mm and
    # more ends in a nought. Read as written with five digits, as they were before six were taken
    # for granted, those corners were off by a whole micrometre, which is what tells the two
    # readings apart here, and the sides went.
    corners, pairs, diagonals = pile(cells, 20000, 100, ends)
    placed = turned(corners, 30, 0.1)
    assert all(round(v * 10) % 10 == 0 for corner in placed for v in corner if abs(v) >= 10000)
    assert left_out(placed, pairs, 100) == set(diagonals[2:-2])


@pytest.mark.parametrize("turn,grid", [(30, 0.001), (45, 0.001), (30, 0.1), (17.3, 0.1), (201, 0.01)])
def test_diagonal_of_a_turned_rectangle_between_two_that_are_not_filled_is_left_out(turn, grid):
    # The pile of three of the test before this one, turned: the diagonals of its two sides differ
    # by 2.5 um where those of the rectangle differ by the rounding, and the sides went for it.
    corners = turned([(k * 500, m * 25) for m in range(4) for k in range(2)], turn, grid)
    rungs = [(0, 2), (1, 3), (2, 4), (3, 5), (4, 6), (5, 7)]
    assert left_out(corners, rungs + [(2, 3), (4, 5), (0, 3), (2, 5), (4, 7)], 200) == {(2, 5)}


def written(corners, form):
    """Corners in um as a drawing gives them back that writes each number in mm with this format."""
    return [tuple(float(form % (v / 1000)) * 1000 for v in corner) for corner in corners]


def test_whole_pile_that_was_kept_to_a_hundredth_of_a_mil_loses_only_its_diagonals():
    # A drawing in mils that is written in millimetres with five decimals: its corners are 0.01 mil
    # apart, a quarter of a micrometre, where the numbers only show ten nanometres. The diagonals
    # of the two rectangles were off by 95 nm, more than the 28 nm read from the numbers, and
    # waited; the side between them was off by 6 nm, went out before them, and they were kept.
    corners = [(-62508.38, 181282.59), (-45322.74, 186635.39), (-62517.27, 181311.30)]
    corners += [(-45331.63, 186664.09), (-62526.16, 181340.00), (-45340.52, 186692.79)]
    sides = [(0, 1), (2, 3), (4, 5), (0, 2), (2, 4), (1, 3), (3, 5)]
    diagonals = [(0, 3), (1, 2), (2, 5), (3, 4)]
    assert left_out(corners, sides + diagonals, 60) == set(diagonals)


@pytest.mark.parametrize(
    "cells,long,grid,form,turn,at",
    [
        (2, 18000, 0.254, "%.5f", 124.5, (-62056.2, 181709.2)),
        (2, 18000, 0.254, "%.5f", 17.3, (-62921.9, 181446.5)),
        (2, 18000, 0.254, "%.5f", 39.4, (-62823.8, 181073.0)),
        # Seven digits in all: ten nanometres below 100 mm and a hundred above.
        (3, 60000, 0.001, "%.6e", 289.1, (-78340.5, 162923.0)),
        (3, 60000, 0.001, "%.6e", 95.9, (-78488.3, 162366.0)),
        (3, 60000, 0.001, "%.6e", 250.7, (-78889.0, 162595.7)),
        # 0.025 mil, which is no power of ten of a mil or of a metre: 25 thousandths of a mil.
        (2, 18000, 0.635, "%.5f", 216.5, (-51318.4, -18716.8)),
        (2, 18000, 0.635, "%.5f", 38.2, (-185025.7, 20668.6)),
        # These two were read as drawn by the decimals alone, and not once a thousandth of a mil
        # was taken for the step that they keep to.
        (5, 9000, 0.635, "%.5f", 103.3, (177577.6, -172732.3)),
        (2, 3000, 0.635, "%.5f", 61.2, (-53635.6, -175059.3)),
    ],
)
def test_whole_pile_is_read_as_drawn_whatever_its_numbers_are_written_with(
    cells, long, grid, form, turn, at
):
    # The step that the corners keep to is not the last decimal of the numbers where the drawing
    # has a coarser step of its own, or where a larger number is written with fewer decimals.
    corners, pairs, diagonals = pile(cells, long, 30, 60)
    placed = written(turned(corners, turn, grid, at), form)
    assert left_out(placed, pairs, 60) == set(diagonals)


@pytest.mark.parametrize(
    "long,grid,form,turn,at",
    [
        (1800, 0.0001, "%.6e", 85.7, (698.7, 85870.0)),
        (1800, 0.0001, "%.6e", 120.2, (1016.9, 85938.4)),
        # One number is 27 nm, and its seven digits end below a picometre.
        (1800, 0.0001, "%.6e", 253.9, (383.9, 86263.6)),
        # A thousandth of a mil, written with six decimals of a millimetre.
        (2400, 0.0254, "%.6f", 71.8, (1394.4, -1179.7)),
        (2400, 0.0254, "%.6f", 51.7, (1533.9, -622.3)),
    ],
)
def test_pile_between_cells_that_are_not_filled_is_read_by_the_step_it_was_kept_to(
    long, grid, form, turn, at
):
    # The diagonals differ by the rounding and those of the other reading by 1 um or 0.75 um, a
    # hundred times the step. With the step read too small the diagonals waited as well, and the
    # sides went first, as they did before the rounding was looked at.
    corners, pairs, diagonals = pile(6, long, 30, None)
    placed = written(turned(corners, turn, grid, at), form)
    assert left_out(placed, pairs, 60) == set(diagonals[2:-2])


@pytest.mark.parametrize(
    "turns,at", [((316.0, 198.2), (22722.4, -17899.8)), ((63.5, 53.8), (-344.7, -9684.9))]
)
def test_part_of_a_drawing_is_read_by_its_own_step(turns, at):
    # A whole pile kept to 0.1 um, and a rectangle elsewhere in the NET kept to 10 nm: the numbers
    # of both together keep to 10 nm, and the pile was read by that.
    corners, pairs, diagonals = pile(2, 30000, 15, 30)
    k = len(corners)
    box = turned([(0, 0), (500, 0), (500, 24), (0, 24)], turns[1], 0.01, (60000.0, 70000.0))
    more = [(k, k + 1), (k + 1, k + 2), (k + 2, k + 3), (k + 3, k), (k, k + 2), (k + 1, k + 3)]
    gone = left_out(turned(corners, turns[0], 0.1, at) + box, pairs + more, 30)
    assert gone == {*diagonals, (k, k + 2), (k + 1, k + 3)}


@pytest.mark.parametrize("cells,turn,off", [(5, 17.3, 0.5), (3, 30, 0.8), (6, 201, 1.0)])
def test_rectangle_with_a_corner_that_is_off_does_not_decide_about_a_pile_elsewhere(cells, turn, off):
    # One wider rectangle far from the pile, with a corner drawn most of a micrometre off: the
    # rounding of the whole NET was taken from it, and the pile, kept to a nanometre, was read as
    # if it were rounded that much: its sides went and its diagonals stayed.
    corners, pairs, diagonals = pile(cells, 20000, 100, None)
    k = len(corners)
    box = [(50000.0, 50000.0), (51000.0, 50000.0), (51000.0, 50200.0), (50000.0 + off, 50200.0)]
    more = [(k, k + 1, 200), (k + 1, k + 2, 200), (k + 2, k + 3, 200), (k + 3, k, 200), (k, k + 2, 200)]
    gone = left_out(turned(corners, turn, 0.001) + box, pairs + more, 100)
    assert gone == {*diagonals[2:-2], (k, k + 2, 200)}


def test_step_of_the_rounding_is_read_from_the_corners():
    um = 1e-6
    whole = [(x * um, y * um) for x, y in [(1234.0, -987.0), (1251.0, -980.0), (1300.0, 11.0)]]
    assert _step(whole) == pytest.approx(1e-6, rel=1e-9)
    # A drawing that is moved keeps its step: only the distances between corners are rounded.
    moved = [(x + 0.3 * um, y - 0.7 * um) for x, y in whole]
    assert _step(moved) == pytest.approx(1e-6, rel=1e-6)
    mil = [(k * 2.54e-7, n * 2.54e-7) for k, n in [(3, 7), (118, -40), (5001, 12)]]
    assert _step(mil) == pytest.approx(2.54e-7, rel=1e-9)
    coarse = [(k * 25e-6, n * 25e-6) for k, n in [(0, 0), (20, 0), (0, 1), (20, 1)]]
    assert _step(coarse) == pytest.approx(25e-6, rel=1e-9)
    # Corners that are written with all their digits keep to none.
    assert _step([(0.0, 0.0), (np.sqrt(2) * 1e-3, np.pi * 1e-3), (1e-3, 2e-3)]) == 0.0


def test_step_of_numbers_written_with_so_many_digits_is_that_of_the_largest():
    mm = 1e-3
    # Seven digits: 10 nm at 78 mm and 100 nm at 162 mm.
    spots = [
        (-78.53899 * mm, 162.6146 * mm),
        (-71.78263 * mm, 102.9962 * mm),
        (-78.50918 * mm, 162.618 * mm),
    ]
    assert _step(spots) == pytest.approx(1e-7, rel=1e-9)
    assert _step([(x, y / 10) for x, y in spots]) == pytest.approx(1e-8, rel=1e-9)
    # A number near nought has its seven digits below a picometre, and says nothing against that.
    assert _step([*spots, (2.718282e-5 * mm, 84.50092 * mm)]) == pytest.approx(1e-7, rel=1e-9)
    # The same in mils: a thousandth of a mil at 3000 mil.
    mil = 2.54e-5
    spots = [
        (3092.087 * mil, 412.3456 * mil),
        (3104.551 * mil, 398.1127 * mil),
        (2998.412 * mil, 40.25113 * mil),
    ]
    assert _step(spots) == pytest.approx(2.54e-8, rel=1e-9)


def test_step_of_a_drawing_that_was_kept_to_a_coarser_one_before_it_was_written():
    counts = [(3, 7), (118, -40), (5003, 12), (-733, 2046), (15, -9)]
    # A hundredth of a mil, written with five decimals of a millimetre: both steps together.
    spots = [tuple(round(n * 0.254e-3, 5) * 1e-3 for n in pair) for pair in counts]
    assert _step(spots) == pytest.approx(2.54e-7 + 1e-8, rel=1e-9)
    # A micrometre, written with three decimals of a mil.
    spots = [tuple(round(n / 25.4, 3) * 2.54e-5 for n in pair) for pair in counts]
    assert _step(spots) == pytest.approx(1e-6 + 2.54e-8, rel=1e-9)
    # 0.025 mil is no power of ten of a mil: the numbers keep to 25 thousandths of one.
    spots = [tuple(round(n * 0.635e-3, 5) * 1e-3 for n in pair) for pair in counts]
    assert _step(spots) == pytest.approx(6.35e-7 + 1e-8, rel=1e-9)
    # Half a micrometre, written with four decimals of a mil: five tenths of a micrometre.
    spots = [tuple(round(n * 0.5 / 25.4, 4) * 2.54e-5 for n in pair) for pair in counts]
    assert _step(spots) == pytest.approx(5e-7 + 2.54e-9, rel=1e-9)
    # Numbers that keep to nothing coarser than what they are written with.
    spots = [(12.34567e-3, -9.87654e-3), (12.51239e-3, -9.80003e-3), (13.00011e-3, 0.11117e-3)]
    assert _step(spots) == pytest.approx(1e-8, rel=1e-9)


def test_step_is_read_as_more_where_the_numbers_do_not_show_it_and_never_as_less():
    # Corners kept to 10 nm. Those of 10 mm and more end in a nought: nothing shows that they were
    # written with a seventh digit, so that they may as well have been rounded to 0.1 um.
    spots = [
        (x * 1e-6, y * 1e-6) for x, y in [(18555.30, 9012.47), (18505.30, 9099.07), (1234.53, -987.61)]
    ]
    assert _step(spots) == pytest.approx(1e-7, rel=1e-9)
    # Six digits are taken for granted. 5001 um is 196.890 mil: its thousandth counts.
    counts = [(3, 7), (118, -40), (5001, 12), (-733, 2046), (15, -9)]
    spots = [tuple(round(n / 25.4, 3) * 2.54e-5 for n in pair) for pair in counts]
    assert _step(spots) == pytest.approx(1e-6 + 2.54e-8, rel=1e-9)
    # With six digits, the corners of 10 mm and more of a drawing kept to 0.1 um are not rounded
    # any further, whatever they end in.
    spots = [(x * 1e-6, y * 1e-6) for x, y in [(18555.0, 9012.4), (18505.0, 9099.0), (1234.5, -987.6)]]
    assert _step(spots) == pytest.approx(1e-7, rel=1e-9)
    # Corners of a drawing kept to 0.1 um that happen to lie whole steps of 0.2 um apart.
    spots = [
        (x * 1e-6, y * 1e-6) for x, y in [(37743.0, -82616.8), (37643.0, -82443.6), (72384.0, -62616.8)]
    ]
    assert _step(spots) == pytest.approx(2e-7, rel=1e-9)


def heaps(count, spread, seed):
    """So many corners within this many um of each other at each end of a 5 mm run, all joined."""
    rng = random.Random(seed)
    corners = [(rng.uniform(0, spread), rng.uniform(0, spread)) for _ in range(count)]
    corners += [(5000 + rng.uniform(0, spread), rng.uniform(0, spread)) for _ in range(count)]
    pairs = [(a, count + b) for a in range(count) for b in range(count)]
    pairs += [(a + end, b + end) for end in (0, count) for a in range(count) for b in range(a)]
    return corners, pairs


def test_heaps_of_corners_are_judged_in_good_time():
    # Sixteen corners within 2 um at each end of a 5 mm run, all joined: each link passes around
    # hundreds of others. Every change went through all of them again, which took 25 s here.
    corners, pairs = heaps(16, 2, 16)
    began = time.monotonic()
    gone = left_out(corners, pairs, 100)
    assert time.monotonic() - began < 10.0
    kept = [pair for pair in pairs if pair not in gone]
    assert gone and groups(len(corners), kept) == 1


def test_rule_asks_whether_to_go_on_while_it_looks_for_rectangles():
    # Sixteen corners at each end, too far apart for any four of them to pass for a rectangle:
    # 200 000 fours are tried. It asked once in 4096 corners, so only before it began, and two
    # heaps of thirty went on for ten seconds before a stop was heard.
    corners, pairs = heaps(16, 400, 5)
    asked = []
    assert left_out(corners, pairs, 100, lambda: asked.append(1)) == set()
    assert len(asked) >= 5


def test_rule_asks_whether_to_go_on_while_it_reads_the_steps(monkeypatch):
    # Three thousand piles apart from each other, each with a step of its own to read: all were
    # read without asking, which took four seconds for sixty thousand.
    corners, pairs, diagonals = pile(2, 20000, 80, 100)
    rng = random.Random(3)
    placed, links = [], []
    for n in range(3000):
        at = (1234.5 + n % 60 * 30000.0, -987.6 + n // 60 * 30000.0)
        links += [(a + len(placed), b + len(placed), *other) for a, b, *other in pairs]
        placed += turned(corners, rng.uniform(0, 360), 0.001, at)
    asked, before = [], []
    read = model._step
    monkeypatch.setattr(model, "_step", lambda spots: before.append(len(asked)) or read(spots))
    gone = left_out(placed, links, 100, lambda: asked.append(1))
    assert len(gone) == 3000 * len(diagonals) and len(before) == 3000
    assert before[-1] - before[0] >= 3


def test_rule_stops_wherever_it_asks_whether_to_go_on():
    class Stop(Exception):
        pass

    # Eleven corners within 2 um at each end: it asks while it looks for rectangles, while it
    # sorts them, and while it leaves links out.
    corners, pairs = heaps(11, 2, 12)
    asked = []
    whole = left_out(corners, pairs, 100, lambda: asked.append(1))
    assert whole and len(asked) >= 8
    for stop in range(1, len(asked) + 1):
        calls = iter(range(1, stop + 1))

        def check(calls=calls, stop=stop):
            if next(calls) == stop:
                raise Stop

        with pytest.raises(Stop):
            left_out(corners, pairs, 100, check)


def test_links_that_are_left_out_never_part_what_the_drawing_joins():
    # Heaps of corners within the allowance of each other, thin rectangles and rows of them, with
    # all links or most. A link is left out only where shorter links still join its ends.
    rng = random.Random(7)
    for _ in range(3000):
        width = rng.choice([20, 60, 200, 4000])
        kind = rng.choice(["heap", "thin", "row"])
        if kind == "heap":
            corners = [(rng.uniform(0, 3), rng.uniform(0, 3)) for _ in range(rng.randint(4, 7))]
        else:
            long, short = (
                rng.uniform(0.3, 30) * width,
                rng.choice([0.04, 0.2, 0.5, 1.0, 1.4, 3.0, 25.0]),
            )
            cells = rng.randint(2, 3) if kind == "row" else 1
            corners = [(k * long, y) for y in (0, short) for k in range(cells + 1)]
            corners.append((corners[0][0] + rng.uniform(-3, 3), corners[0][1] + rng.uniform(-3, 3)))
        turn, grid = rng.uniform(0, 360), rng.choice([1e-4, 1e-2, 0.254, 1.0])
        c, s = np.cos(np.radians(turn)), np.sin(np.radians(turn))
        corners = [
            (round((x * c - y * s) / grid) * grid, round((x * s + y * c) / grid) * grid)
            for x, y in corners
        ]
        if len(set(corners)) < len(corners):
            continue
        pairs = [(i, j) for i in range(len(corners)) for j in range(i) if rng.random() < 0.9]
        gone = left_out(corners, pairs, width)

        kept = [pair for pair in pairs if pair not in gone]
        assert groups(len(corners), kept) == groups(len(corners), pairs), (corners, width)


@pytest.mark.parametrize(
    "width,short,covered",
    [
        # The allowance is 3 um, and 5% of the drawn width where that is less.
        (200, 202.9, 2),
        (200, 203.2, 0),
        (40, 41.9, 2),
        (40, 42.2, 0),
        # It follows the width down, so that a gap between the finest traces stays one.
        (0.5, 0.52, 2),
        (0.5, 0.55, 0),
        (0.05, 0.14, 0),
    ],
)
def test_slit_within_the_allowance_for_rounding_is_filled(tmp_path, width, short, covered):
    value, found = rectangle(tmp_path, 0, short=short, grid=0.0001, width=width)
    assert found == covered
    sides = 500 / (SIGMA * 35e-6 * 2 * width)
    if covered:
        assert value == pytest.approx(sides, rel=1e-9)
    else:
        assert value < 0.6 * sides


def test_taper_and_temperature(tmp_path):
    b = sample(tmp_path, ("+ Width = 0.2mm", "+ Width = 0.2mm EndingWidth = 0.4mm"))
    r = calculate(b, SRC, DST, MODES[0], ["DATA"], Settings(temperature=42.5))
    assert r.rows[0].ohm == pytest.approx(0.01 * log(2) / (5.48e7 * 35e-6 * 0.2e-3))


def test_offset_landing(tmp_path):
    b = sample(
        tmp_path,
        (
            "X = 0mm Y = 9mm Layer = Signal$TOP",
            "X = 0mm Y = 9mm Layer = Signal$TOP PadStack = PAD\nNode12::DATA X = .1mm Y = 9mm Layer = Signal$TOP",
        ),
        ("StartingNode = Node1!!1::DATA", "StartingNode = Node12::DATA"),
    )
    r = calculate(b, SRC, DST, MODES[0], ["DATA"])
    assert r.rows[0].ohm == pytest.approx(0.0099 / (SIGMA * 35e-6 * 0.2e-3))
    assert r.stats["DATA"][0]["pad_contacts"] == 1


@pytest.mark.parametrize("mode,count", list(zip(MODES, [1, 3, 2, 6], strict=True)))
def test_sheet_modes(mode, count):
    b = scan(DEMO)
    r = calculate(b, SRC, DST, mode, ["VDD"])
    assert len(r.rows) == count
    assert all(row.status == "OK" and 0 < row.ohm < 0.01 for row in r.rows)
    assert r.stats["VDD"][0]["triangles"] > 100
    back = calculate(
        b, DST, SRC, MODES[{1: 2, 2: 1}.get(MODES.index(mode), MODES.index(mode))], ["VDD"]
    )
    assert sorted(i.ohm for i in r.rows) == pytest.approx(sorted(i.ohm for i in back.rows))


def test_sheet_analytic_full_width_busbars():
    # A rectangle two squares long, with 1 S per square and contacts on both full edges.
    pitch = 1e-4
    contacts = [(x, y, i, 0.0) for i, x in enumerate((0.0, 0.002)) for y in np.linspace(0, 0.001, 11)]
    size, edges, _ = sheet(box(0, 0, 0.002, 0.001), contacts, 1.0, pitch, 2, lambda: None)
    assert solve(size, edges, [0], [1], MODES[0], fem=True)[0, 0] == pytest.approx(2.0, rel=1e-9)


def test_hole_split_and_mesh_refinement(tmp_path):
    hole = "Circle1::VDD- Sub-element 6mm 3mm 1mm"
    split = sample(tmp_path, (hole, "Box1::VDD- 5mm -1mm 2mm 8mm"))
    r = calculate(split, SRC, DST, MODES[0], ["VDD"])
    assert r.rows[0].status == "OPEN"
    assert r.rows[0].ohm is None
    uncut = sample(tmp_path, (hole, ""))
    full = calculate(uncut, SRC, DST, MODES[0], ["VDD"]).rows[0].ohm
    a, b = (
        calculate(scan(DEMO), SRC, DST, MODES[0], ["VDD"], Settings(pitch_mm=p)).rows[0].ohm
        for p in (0.35, 0.175)
    )
    assert a > full
    assert a == pytest.approx(b, rel=0.04)


def test_channel_group_and_pin_subset(tmp_path):
    b = sample(
        tmp_path, (" VDD -> PowerNets", " VDD -> PowerNets::Unselected||DropShape\n AUX::Unselected")
    )
    assert b.nets["AUX"] == "PWR" and b.nets["VDD"] == "PWR"
    a = Port("DUT", "U1", ("3",))
    d = Port("LGA", "J1", ("B2", "B3"))
    assert sum(p.count() for p in plan(b, a, d, MODES[-1])) == 2
    rows = calculate(b, a, d, MODES[-1], ["VDD"]).rows
    assert [(r.src_pin, r.dst_pin) for r in rows] == [("3", "B2"), ("3", "B3")]
    assert all(p.count() == 0 for p in plan(b, a, a, MODES[0]))


def test_unresolved_is_not_zero_or_open(tmp_path):
    b = sample(tmp_path, ("EndingNode = Node2!!A1", "EndingNode = Node99!!A1"))
    r = calculate(b, SRC, DST, MODES[0], ["CLK", "DATA"])
    assert [row.status for row in r.rows] == ["OK", "ERROR"]
    assert r.rows[1].ohm is None
    assert "Node99" in r.stats["DATA"][1]
    b.path.write_text("changed")
    with pytest.raises(ValueError, match="변경"):
        calculate(b, SRC, DST, MODES[0], ["CLK"])


def test_export_units_and_formula_safety(tmp_path):
    b = sample(tmp_path, ("DATA", "=2+3"))
    original = b.path.read_bytes()
    r = calculate(b, SRC, DST, MODES[-1], b.nets)
    for unit, scale in (("Ohm", 1), ("mOhm", 1000)):
        path = export(r, tmp_path / (unit + ".xlsx"), unit)
        wb = load_workbook(path)
        assert wb.sheetnames == ["DCR", "NET", "Pins"]
        ws = wb["DCR"]
        assert ws.freeze_panes == "B5" and ws.auto_filter.ref == "A4:O12"
        assert ws["G4"].value == f"DCR ({unit})"
        assert ws["A5"].data_type == "s" and ws["A5"].value == "=2+3"
        assert all(
            v.value == pytest.approx(row.ohm * scale)
            for v, row in zip(ws["G"][4:], r.rows, strict=True)
        )
        assert all(
            cell.font.sz is None or cell.font.sz.is_integer()
            for tab in wb
            for line in tab
            for cell in line
        )
        wb.close()
    with pytest.raises(ValueError):
        export(r, b.path, "Ohm")
    assert b.path.read_bytes() == original


def test_cancel_leaves_previous_file_intact(tmp_path):
    r = calculate(scan(DEMO), SRC, DST, MODES[0], ["DATA"])
    path = tmp_path / "old.xlsx"
    path.write_bytes(b"previous")

    def cancel():
        raise InterruptedError

    with pytest.raises(InterruptedError):
        export(r, path, "Ohm", cancel)
    assert path.read_bytes() == b"previous"
    assert not list(tmp_path.glob("*.tmp"))


def test_continuations_implicit_net_and_combined_overlap(tmp_path):
    b = sample(
        tmp_path,
        ("Trace1::DATA", "Trace1"),
        ("Via1::CLK", "Via1"),
        ("+ Width = 0.2mm", "  \t+ Width = 0.5mm"),
    )
    r = calculate(b, SRC, DST, MODES[0], ["DATA", "CLK"])
    assert r.rows[0].status == "OK"
    assert r.rows[1].ohm == pytest.approx(0.010 / (SIGMA * 35e-6 * 0.5e-3))
    assert not any(p.count() for p in plan(b, Port("DUT", combine=True), Port("DUT", "U1"), MODES[0]))


def test_unnamed_subtractive_shape(tmp_path):
    b = sample(tmp_path, ("Circle1::VDD- Sub-element 6mm 3mm 1mm", "Box2- 5mm -1mm 2mm 8mm"))
    assert calculate(b, SRC, DST, MODES[0], ["VDD"]).rows[0].status == "OPEN"


@pytest.mark.parametrize(
    "old,new,reason",
    [
        (".Shape Pour", ".Shape", "이름 없는 .Shape"),
        ("Circle1::VDD- Sub-element 6mm 3mm 1mm", "Box2+", "Box 좌표 개수 확인 필요 · Box2"),
        # With unlabelled copper the Nodes are read for its contacts while the drawing is opened.
        ("X = 0mm Y = 9mm", "Y = 9mm", "Node 좌표 확인 필요 · Node1!!1"),
    ],
)
def test_malformed_rows_are_refused_in_the_words_of_the_program(tmp_path, old, new, reason):
    with pytest.raises(ValueError, match=reason):
        sample(tmp_path, (".EndShape", "Box9+ 20mm 20mm 1mm 1mm\n.EndShape"), (old, new))


def test_unusable_trace_width_stays_on_its_net_beside_unlabelled_copper(tmp_path):
    b = sample(
        tmp_path,
        (".EndShape", "Box9+ 20mm 20mm 4mm 4mm\n.EndShape"),
        ("Width = 0.12mm", "Width = 0mm"),
    )
    for settings in (Settings(), Settings(analysis="precision", finish_um=((200, 250),))):
        r = calculate(b, SRC, DST, MODES[0], ["CLK", "DATA", "VDD"], settings=settings)
        assert [row.status for row in r.rows] == ["ERROR", "OK", "OK"]
        assert r.stats["CLK"][1] == "배선 폭은 양수여야 합니다."


def test_line_of_blank_space_outside_ascii_is_a_blank_line(tmp_path):
    blank = "\u3000\xa0\n"
    b = sample(tmp_path, *((row, blank + row) for row in ("Box1::VDD+", "1 $Demo.Node1", " CLK\n")))
    assert set(b.nets) == {"DATA", "CLK", "VDD"} and not b.islands
    assert calculate(b, SRC, DST, MODES[0], ["VDD"]).rows[0].status == "OK"


def test_foreign_plane_drill_uses_padstack_only_across_its_span(tmp_path):
    import shapely as sh

    from spd_dc.ownership import subtract_drills

    board = sample(
        tmp_path,
        (
            "Medium$Core Thickness = 0.40mm",
            """Plane$A Thickness = 20u
Medium$Core Thickness = 0.40mm
Plane$B Thickness = 20u""",
        ),
        (
            ".PadStackDef BARREL 0.10mm 0.08mm Material = Copper",
            """.PadStackDef BARREL 0.10mm 0.08mm Material = Copper
.PadDef DefaultLibLayer
Regular Circle 0.15mm
Anti Circle 0.25mm
.EndPadDef
.PadDef Plane$B
Regular Circle 0.15mm
Anti Circle 0.30mm
.EndPadDef""",
        ),
        (
            ".EndPackage",
            """Plane$Other Thickness = 20u
.EndPackage""",
        ),
    )
    full = sh.box(0.0, 0.009, 0.01, 0.013)

    def pour(net, layer, area=full):
        return subtract_drills(board, net, layer, area, "precision", lambda: None)

    assert set(board.drills) == {"Plane$A", "Plane$B"}
    assert pour("CLK", "Plane$A").area == full.area
    assert full.area - pour("DATA", "Plane$A").area == pytest.approx(pi * 0.00025**2, rel=0.01)
    assert full.area - pour("DATA", "Plane$B").area == pytest.approx(pi * 0.00030**2, rel=0.01)
    clear = full - sh.Point(0.005, 0.011).buffer(0.00035)
    assert pour("VDD", "Plane$B", clear).area == pytest.approx(clear.area, rel=1e-6)


def test_common_cut_and_later_refill(tmp_path):
    from spd_dc.sheet import copper

    b = sample(
        tmp_path,
        (
            ".EndShape",
            """Box2::DATA+ 0mm 8mm 12mm 2mm
Box3- 5mm -1mm 2mm 12mm
Box4::DATA+ 4mm 8mm 4mm 2mm
.EndShape""",
        ),
    )
    raw = b.path.read_bytes()
    vdd, data = (copper(raw, b.shapes[n]["Pour"], 5e-5, lambda: None) for n in ("VDD", "DATA"))
    assert len(vdd.geoms) == 2 and vdd.area == pytest.approx(60e-6)
    assert data.area == pytest.approx(24e-6)


def test_common_cut_in_mixed_film_does_not_remove_later_copper(tmp_path):
    from spd_dc.sheet import copper

    b = sample(
        tmp_path,
        (
            ".EndShape",
            """Box2+ 0mm 8.5mm 10mm 1mm
Box3- 5mm -1mm 2mm 12mm
Box4::VDD+ 4mm 2mm 4mm 2mm
.EndShape""",
        ),
    )
    named = copper(b.path.read_bytes(), b.shapes["VDD"]["Pour"], 5e-5, lambda: None)
    assert named.area == pytest.approx(64e-6)
    assert b.islands["DATA"]["Pour"].area == pytest.approx(8e-6)
    assert not b.conflicts


def test_unassigned_through_hole_clears_every_plane_net(tmp_path):
    from spd_dc.ownership import subtract_drills

    b = sample(
        tmp_path,
        ("Medium$Core", "Plane$P Thickness = 20u\nMedium$Core"),
        (
            ".EndPackage",
            """Node41 X = 6mm Y = 4mm Layer = Signal$TOP
Node42 X = 6mm Y = 4mm Layer = Signal$BOTTOM
Via41 UpperNode = Node41 LowerNode = Node42 PadStack = NC
.PadStackDef NC 0.1mm 0.08mm Material = Copper
.PadDef Plane$P
Anti Circle 0.25mm
.EndPadDef
.EndPadStackDef
.EndPackage""",
        ),
    )
    surface = box(0.0, 0.0, 0.008, 0.008)
    assert b.drills["Plane$P"][0, 3] == -1
    for net in b.nets:
        cut = subtract_drills(b, net, "Plane$P", surface, "precision", lambda: None)
        assert surface.area - cut.area == pytest.approx(pi * 0.00025**2, rel=0.01)


def test_anonymous_islands_assign_by_contact_not_by_layer(tmp_path):
    b = sample(
        tmp_path,
        (
            ".EndShape",
            """Box2+ 0mm 8.5mm 10mm 1mm
Box3- 4mm 8mm 2mm 2mm
Box4+ 20mm 8mm 2mm 2mm
.EndShape""",
        ),
    )
    assert set(b.islands) == {"DATA"}
    assert b.islands["DATA"]["Pour"].area == pytest.approx(8e-6)
    assert not b.conflicts


def test_anonymous_edge_contact_and_conflict(tmp_path):
    b = sample(
        tmp_path,
        ("Regular Circle 0.2mm", "Regular Box .4mm .66mm"),
        (
            ".EndShape",
            """Box2+ .8mm 6.33mm .4mm .5mm
Box3+ 4mm 9.05mm 1mm 2mm
.EndShape""",
        ),
        ("Y = 4mm Layer", "Y = 6mm Layer"),
    )
    assert set(b.islands) == {"VDD"}
    assert b.islands["VDD"]["Pour"].area == pytest.approx((0.4 * 0.5 + 0.4 * 0.66) * 1e-6)
    assert set(b.conflicts) == {"DATA", "CLK"}
    result = calculate(b, SRC, DST, MODES[0], ["DATA", "CLK", "VDD"])
    assert {r.net: r.status for r in result.rows} == {"DATA": "ERROR", "CLK": "ERROR", "VDD": "OK"}
    assert "미지정 도체" in result.stats["DATA"][1]


@pytest.mark.parametrize("angle,touches", [(0, False), (90, True)])
def test_anonymous_copper_touches_only_rotated_polygon_rim(tmp_path, angle, touches):
    b = sample(
        tmp_path,
        (
            "Regular Circle 0.2mm",
            "Regular Polygon -.4mm -.1mm .4mm -.1mm .4mm .1mm -.4mm .1mm",
        ),
        ("Y = 4mm Layer", f"Y = 6mm AbsoluteRotation = {angle} Layer"),
        (".EndShape", "Box3+ .95mm 6.4mm .1mm .2mm\n.EndShape"),
    )
    assert ("VDD" in b.islands) is touches
    assert not b.conflicts


@pytest.mark.parametrize("angle,status", [(0, "OK"), (90, "OPEN")])
def test_rectangular_pad_rotation(tmp_path, angle, status):
    b = sample(
        tmp_path,
        ("Regular Circle 0.2mm", "Regular Box .4mm .2mm"),
        (
            "X = 0mm Y = 9mm Layer = Signal$TOP",
            f"X = 0mm Y = 9mm Layer = Signal$TOP PadStack = PAD AbsoluteRotation = {angle}\nNode12::DATA X = .15mm Y = 9mm Layer = Signal$TOP",
        ),
        ("StartingNode = Node1!!1::DATA", "StartingNode = Node12::DATA"),
    )
    assert calculate(b, SRC, DST, MODES[0], ["DATA"]).rows[0].status == status


def test_distinct_trace_endpoint_inside_via(tmp_path):
    b = sample(
        tmp_path,
        (
            "Node4::CLK X = 5mm",
            "Node12::CLK X = 4.9999mm Y = 11mm Layer = Signal$TOP\nNode4::CLK X = 5mm",
        ),
        ("EndingNode = Node4::CLK", "EndingNode = Node12::CLK"),
    )
    r = calculate(b, SRC, DST, MODES[0], ["CLK"])
    assert r.rows[0].status == "OK"
    assert r.stats["CLK"][0]["via_contacts"] == 1


INSIDE_VIA = (
    ("Node4::CLK X = 5mm", "Node12::CLK X = 4.9999mm Y = 11mm Layer = Signal$TOP\nNode4::CLK X = 5mm"),
    ("EndingNode = Node4::CLK", "EndingNode = Node12::CLK"),
)


@pytest.mark.parametrize("box", ["2mm 10mm 1mm 2mm", "-1mm 10mm 2mm 2mm"])
def test_distinct_trace_endpoint_inside_via_where_copper_covers_the_trace(tmp_path, box):
    # Copper of the NET lies over the middle of the trace or over its pin. What is left of the
    # trace still ends inside the barrel, 0.1 um from the Node of the via.
    copper = (".Shape Pour", f".Shape Pour\nBox2::CLK+ {box}")
    r = calculate(sample(tmp_path, copper, *INSIDE_VIA), SRC, DST, MODES[0], ["CLK"])
    assert r.rows[0].status == "OK" and r.stats["CLK"][0]["via_contacts"] == 1
    # The resistance is that of the trace drawn to the Node of the via, but for 0.1 um of it,
    # and the copper makes it less than that of the trace alone.
    joined = calculate(sample(tmp_path, copper), SRC, DST, MODES[0], ["CLK"])
    assert joined.stats["CLK"][0]["sheets"] == 1 and not joined.stats["CLK"][0].get("via_contacts")
    assert r.rows[0].ohm == pytest.approx(joined.rows[0].ohm, rel=1e-4)
    assert r.rows[0].ohm < calculate(scan(DEMO), SRC, DST, MODES[0], ["CLK"]).rows[0].ohm


def test_trace_endpoint_inside_via_carries_its_share_beside_another_route(tmp_path):
    # Two routes from the pin to the via. The shorter one ends inside the barrel and has copper
    # of the NET over its middle. Were it not joined to the via, the NET would not be open: the
    # resistance would be that of the longer route alone, with nothing to show for it.
    changes = [
        (".Shape Pour", ".Shape Pour\nBox2::CLK+ 2mm 10.5mm 1mm 1mm"),
        (
            "Node4::CLK X = 5mm",
            "Node12::CLK X = 4.9999mm Y = 11mm Layer = Signal$TOP\n"
            "Node13::CLK X = 0mm Y = 13mm Layer = Signal$TOP\n"
            "Node14::CLK X = 5mm Y = 13mm Layer = Signal$TOP\n"
            "Node4::CLK X = 5mm",
        ),
        ("EndingNode = Node4::CLK", "EndingNode = Node12::CLK"),
        (
            "Via1::CLK",
            "Trace4::CLK StartingNode = Node3!!2::CLK EndingNode = Node13::CLK\n"
            "Trace5::CLK StartingNode = Node13::CLK EndingNode = Node14::CLK\n"
            "Trace6::CLK StartingNode = Node14::CLK EndingNode = Node4::CLK\n"
            "Via1::CLK",
        ),
    ]
    both = calculate(sample(tmp_path, *changes), SRC, DST, MODES[0], ["CLK"])
    short = "Trace2::CLK StartingNode = Node3!!2::CLK EndingNode = Node12::CLK Width = 0.12mm\n"
    alone = calculate(sample(tmp_path, *changes, (short, "")), SRC, DST, MODES[0], ["CLK"])
    assert both.stats["CLK"][0]["via_contacts"] == 1 and alone.stats["CLK"][0]["traces"] == 4
    assert alone.rows[0].status == "OK" and both.rows[0].ohm < 0.8 * alone.rows[0].ohm


PIECE = """.Package $Piece
Signal$TOP Thickness = 35u Material = Copper Width = 0.1mm
Patch1 Shape = Pour Layer = Signal$TOP
.Shape Pour
Box1::SIG+ 0mm -1mm 5mm 2mm
.EndShape
Node1!!1::SIG X = {start} Layer = Signal$TOP
Node2::SIG X = {end} Layer = Signal$TOP
Node3!!A1::SIG X = 9mm Y = 0mm Layer = Signal$TOP
Trace1::SIG StartingNode = Node1!!1::SIG EndingNode = Node2::SIG Width = 0.4mm
Trace2::SIG StartingNode = Node2::SIG EndingNode = Node3!!A1::SIG Width = 0.1mm
.EndPackage
.Material
.MetalModel Copper
25 5.8e7
.EndMetalModel
.EndMaterial
.Connect U1 DUT
1 $Piece.Node1!!1::SIG
.EndC
.Connect J1 LGA
A1 $Piece.Node3!!A1::SIG
.EndC
.NetList
 SIG
.EndNetList
.End
"""


def test_trace_that_leaves_copper_by_a_hair_feeds_it_over_its_width(tmp_path):
    # A wide trace runs under copper to a Node just outside its edge, where a narrow trace goes
    # on. In the first drawing the piece outside copper is 1 pm long and both its ends are one
    # position of the model, so that no wire is made of it. The Node feeds the copper over the
    # width of the wide trace all the same, as it does where the piece is 1 um long, and as it
    # did when that width was kept as a radius of the Node. Over the narrow trace alone the
    # contact would be a quarter as wide and the resistance 1 % more.
    def ohm(start, end):
        path = tmp_path / "piece.spd"
        path.write_text(PIECE.format(start=start, end=end), encoding="utf8")
        (row,) = calculate(scan(path), Port("DUT"), Port("LGA"), MODES[0], ["SIG"]).rows
        assert row.status == "OK"
        return row.ohm

    hair = ohm("4.55000000045mm Y = -0.94999999753mm", "5.00000000045mm Y = 0.00000000247mm")
    clear = ohm("4.55mm Y = -0.95mm", "5.001mm Y = 0.0021mm")
    assert hair == pytest.approx(clear, rel=5e-4)


def test_workbook_auto_split(tmp_path, monkeypatch):
    import spd_dc.export as xlsx

    monkeypatch.setattr(xlsx, "SHEET_ROWS", 3)
    b = scan(DEMO)
    r = calculate(b, SRC, DST, MODES[3], b.nets)
    wb = load_workbook(export(r, tmp_path / "split.xlsx", "mOhm"))
    names = [s for s in wb.sheetnames if s.startswith("DCR")]
    assert names == ["DCR", "DCR 2", "DCR 3"]
    assert wb["DCR 3"].auto_filter.ref == "A4:O6"
    assert len([n for n in wb.sheetnames if n.startswith("Pins")]) == 3
    assert [
        line[6] for n in names for line in wb[n].iter_rows(min_row=5, values_only=True)
    ] == pytest.approx([row.ohm * 1000 for row in r.rows])
    wb.close()


def vdd(board, mode=MODES[0], **options):
    report = calculate(board, SRC, DST, mode, ["VDD"], **options)
    return report.rows, report.stats["VDD"]


def test_names_that_start_with_a_plus_sign(tmp_path):
    expected = vdd(scan(DEMO))[0][0].ohm
    b = sample(
        tmp_path,
        ("VDD", "+3V3"),
        (" +3V3 -> PowerNets", " +3V3 -> PowerNets::Unselected"),
        ("3 $Demo.Node7!!3::+3V3", "+ $Demo.Node7!!3::+3V3"),
        (".Connect U1 DUT\n", ".Connect U1\n+ DUT\n"),
    )
    assert b.nets["+3V3"] == "PWR" and "+3V3" in b.inactive
    assert [pin.name for pin in b.components["DUT"]["U1"]["+3V3"]] == ["+", "4"]
    r = calculate(b, SRC, DST, MODES[0], ["+3V3"])
    assert r.rows[0].ohm == pytest.approx(expected, rel=1e-12)
    one = calculate(b, Port("DUT", "U1", ("+",)), DST, MODES[2], ["+3V3"]).rows
    assert [(row.src_pin, row.status) for row in one] == [("+", "OK")]


def test_scale_suffixes():
    assert number("1t") == pytest.approx(1e12)
    assert number("2f") == pytest.approx(2e-15)
    assert number("3Meg") == pytest.approx(3e6)
    assert number("4µm") == pytest.approx(4e-6)


def test_default_library_pad_layer(tmp_path):
    expected, _ = vdd(scan(DEMO))
    rows, (counts, notes) = vdd(sample(tmp_path, (".PadDef Signal$TOP", ".PadDef DefaultLibLayer")))
    assert rows[0].ohm == pytest.approx(expected[0].ohm, rel=1e-12)
    assert "패드 없는 핀" not in notes
    # A definition for the layer itself comes before the default one.
    both = sample(
        tmp_path,
        (
            ".PadDef Signal$TOP\nRegular Circle 0.2mm\n.EndPadDef",
            ".PadDef DefaultLibLayer\nRegular Circle 0.5mm\n.EndPadDef\n"
            ".PadDef Signal$TOP\nRegular Circle 0.2mm\n.EndPadDef",
        ),
    )
    assert vdd(both)[0][0].ohm == pytest.approx(expected[0].ohm, rel=1e-12)


def test_drawing_temperature(tmp_path):
    title = "Title SPD DC Calculator - Synthetic 2-layer reference\n"
    hot = sample(tmp_path, (title, title + ".Temp 60\n"))
    assert hot.temperature == 60
    ohm = 0.010 / (35e-6 * 0.2e-3)
    assert calculate(hot, SRC, DST, MODES[0], ["DATA"]).rows[0].ohm == pytest.approx(ohm / 5.16e7)
    chosen = calculate(hot, SRC, DST, MODES[0], ["DATA"], Settings(temperature=25))
    assert chosen.rows[0].ohm == pytest.approx(ohm / SIGMA)
    odd = sample(tmp_path, (title, title + ".Temp warm\n"))
    assert odd.temperature is None
    r = calculate(odd, SRC, DST, MODES[0], ["DATA"])
    assert r.rows[0].ohm == pytest.approx(ohm / SIGMA)
    assert ".Temp" in r.stats["DATA"][1]


def test_objects_left_out_are_reported(tmp_path):
    line = "Trace1::DATA StartingNode"
    b = sample(
        tmp_path,
        (
            line,
            "ClippedTrace7::DATA StartingNode = Node1!!1::DATA EndingNode = Node2!!A1::DATA\n" + line,
        ),
    )
    r = calculate(b, SRC, DST, MODES[0], ["DATA", "CLK"])
    assert "해석 제외 객체 · ClippedTrace 1개" in r.stats["DATA"][1]
    assert "해석 제외" not in r.stats["CLK"][1]
    assert r.rows[1].ohm == pytest.approx(0.010 / (SIGMA * 35e-6 * 0.2e-3))


def test_byte_order_mark(tmp_path):
    text = DEMO.read_text(encoding="utf8").split("\n", 1)[1]
    assert text.startswith(".Package")
    path = tmp_path / "Marked.spd"
    path.write_bytes(b"\xef\xbb\xbf" + text.encode())
    b = scan(path)
    assert b.package["name"] == "$Demo"
    assert calculate(b, SRC, DST, MODES[0], ["DATA"]).rows[0].status == "OK"


def test_shape_record_attributes(tmp_path):
    expected, _ = vdd(scan(DEMO))
    b = sample(tmp_path, ("Box1::VDD+ 0mm 0mm 12mm 6mm", "Box1::VDD+ Color = 4 0mm 0mm 12mm 6mm"))
    rows, _ = vdd(b)
    assert rows[0].status == "OK" and rows[0].ohm == pytest.approx(expected[0].ohm, rel=1e-12)


def test_plane_layer_whose_nodes_make_no_contact(tmp_path):
    pad = "Node8!!4::VDD X = 1mm Y = 4mm"
    b = sample(
        tmp_path,
        ("Patch1 Shape = Pour Layer = Signal$TOP", "Patch1 Shape = Pour Layer = Signal$BOTTOM"),
        (
            pad,
            "Node12::VDD X = 3mm Y = 2mm Layer = Signal$BOTTOM Contact = 0\n"
            "Node13::VDD X = 1mm Y = 2mm Layer = Signal$BOTTOM Contact = 0\n" + pad,
        ),
        (
            "Trace1::DATA",
            "Trace9::VDD StartingNode = Node12::VDD EndingNode = Node13::VDD\nTrace1::DATA",
        ),
    )
    rows, (_, notes) = vdd(b)
    # The pins are on the other layer, with no copper between them.
    assert rows[0].status == "OPEN", notes


def test_pin_without_a_pad_has_a_finite_contact(tmp_path):
    b = sample(
        tmp_path,
        ("Y = 1mm Layer = Signal$TOP PadStack = PAD\nNode8", "Y = 1mm Layer = Signal$TOP\nNode8"),
    )
    values = []
    for pitch in (0.35, 0.175):
        rows, (_, notes) = vdd(b, MODES[3], settings=Settings(pitch_mm=pitch))
        assert "패드 없는 핀 접점" in notes
        values.append([row.ohm for row in rows])
    # The contact has a size of its own, so the result no longer follows the mesh.
    assert values[0] == pytest.approx(values[1], rel=0.03)


def test_pads_side_by_side_and_one_inside_another(tmp_path):
    def moved(x):
        return sample(tmp_path, ("Node8!!4::VDD X = 1mm Y = 4mm", f"Node8!!4::VDD X = {x}mm Y = 1mm"))

    # Pads of 0.2 mm radius: 0.05 mm apart, 0.1 mm into each other, and one centre inside the other pad.
    for x in (1.45, 1.3):
        r = calculate(moved(x), SRC, DST, MODES[3], ["VDD"])
        assert all(row.status == "OK" and row.ohm > 0 for row in r.rows)
        assert "겹친" not in r.stats["VDD"][1]
        by_pin = {(row.src_pin, row.dst_pin): row.ohm for row in r.rows}
        assert by_pin["3", "B1"] > by_pin["4", "B1"]
    r = calculate(moved(1.15), SRC, DST, MODES[3], ["VDD"])
    assert "패드가 겹친 핀을 한 전극으로 처리" in r.stats["VDD"][1]
    by_pin = {(row.src_pin, row.dst_pin): row.ohm for row in r.rows}
    assert by_pin["3", "B1"] == pytest.approx(by_pin["4", "B1"], rel=1e-12)


def test_contact_inside_a_pad_keeps_the_pad(tmp_path):
    expected, _ = vdd(scan(DEMO), MODES[3])
    pad = "Node8!!4::VDD X = 1mm Y = 4mm"
    b = sample(
        tmp_path,
        (
            pad,
            "Node12::VDD X = 1.1mm Y = 1mm Layer = Signal$TOP\n"
            "Node13::VDD X = 1.1mm Y = 1mm Layer = Signal$BOTTOM\n" + pad,
        ),
        (
            "Via1::CLK",
            "Via9::VDD UpperNode = Node12::VDD LowerNode = Node13::VDD PadStack = BARREL\nVia1::CLK",
        ),
    )
    rows, (counts, _) = vdd(b, MODES[3])
    assert counts["pad_contacts"] == 1
    assert [row.ohm for row in rows] == pytest.approx([row.ohm for row in expected], rel=1e-9)


def test_contacts_close_together_on_a_large_plane(tmp_path):
    b = sample(
        tmp_path,
        ("Box1::VDD+ 0mm 0mm 12mm 6mm", "Box1::VDD+ 0mm 0mm 150mm 150mm"),
        ("Node8!!4::VDD X = 1mm Y = 4mm", "Node8!!4::VDD X = 1.6mm Y = 1mm"),
        ("Node9!!B1::VDD X = 11mm Y = 1mm", "Node9!!B1::VDD X = 1mm Y = 1.7mm"),
        ("Node10!!B2::VDD X = 11mm Y = 3mm", "Node10!!B2::VDD X = 1.6mm Y = 1.7mm"),
        ("Node11!!B3::VDD X = 11mm Y = 5mm", "Node11!!B3::VDD X = 1.3mm Y = 2.3mm"),
    )
    rows, (counts, notes) = vdd(b, MODES[3])
    assert all(row.status == "OK" for row in rows), notes
    assert counts["triangles"] < 500_000


def test_two_discs_on_a_wide_sheet():
    # Two discs in a plane: R = acosh(d / 2r) / (pi * sheet conductance).
    from math import acosh

    for radius, distance, side, pitch in (
        (0.3e-3, 3e-3, 60e-3, 0.35e-3),
        (0.2e-3, 1e-3, 40e-3, 0.35e-3),
        (0.2e-3, 0.5e-3, 40e-3, 0.7e-3),
        (0.2e-3, 0.5e-3, 40e-3, 0.35e-3),
    ):
        contacts = [(side / 2 + s * distance / 2, side / 2, k, radius) for k, s in enumerate((-1, 1))]
        size, edges, _ = sheet(box(0, 0, side, side), contacts, 1.0, pitch, 2, lambda: None)
        value = solve(size, edges, [0], [1], MODES[0], fem=True)[0, 0]
        # Linear elements between held electrodes give too little resistance, never too much.
        assert -0.02 < value * pi / acosh(distance / (2 * radius)) - 1 < 0.003


def test_disc_in_a_round_sheet():
    # A disc in the middle of a round sheet with its rim held: R = ln(R / r) / (2 pi).
    from shapely import Polygon

    radius, rim = 0.2e-3, 5e-3
    angle = np.linspace(0, 2 * np.pi, 180, endpoint=False)
    edge = np.column_stack((rim * np.cos(angle), rim * np.sin(angle)))
    contacts = [(0.0, 0.0, 0, radius), *((x, y, 1, 0.0) for x, y in edge)]
    size, edges, _ = sheet(Polygon(edge), contacts, 1.0, 0.35e-3, 2, lambda: None)
    value = solve(size, edges, [0], [1], MODES[0], fem=True)[0, 0]
    assert value == pytest.approx(log(rim / radius) / (2 * pi), rel=0.01)


def test_rectangle_as_a_disc_of_the_same_capacity():
    from math import gamma

    from spd_dc.model import _disc_radius

    # A square of side a has the logarithmic capacity a * gamma(1/4)^2 / (4 pi^1.5).
    assert _disc_radius(0.5, 0.5) == pytest.approx(gamma(0.25) ** 2 / (4 * pi**1.5), rel=1e-9)
    assert _disc_radius(1.0, 0.5) == pytest.approx(0.8748, rel=2e-4)
    assert _disc_radius(0.5, 1.0) == _disc_radius(1.0, 0.5)
    # A thin strip of length a nears a / 4.
    assert _disc_radius(0.5, 5e-7) == pytest.approx(0.25, rel=1e-3)
    side = 40e-3
    centres = [(side / 2 - 2e-3, side / 2), (side / 2 + 2e-3, side / 2)]
    frame = (0.4e-3, 0.15e-3, 1.0, 0.0)
    same = _disc_radius(*frame[:2])

    def between(contacts, pitch=0.35e-3):
        size, edges, _ = sheet(box(0, 0, side, side), contacts, 1.0, pitch, 2, lambda: None)
        return solve(size, edges, [0], [1], MODES[0], fem=True)[0, 0]

    framed = [(x, y, k, same, frame) for k, (x, y) in enumerate(centres)]
    coarse, fine = between(framed), between(framed, 0.12e-3)
    assert coarse == pytest.approx(fine, rel=0.02)
    # Far apart, the rectangles and the discs in their place carry the same field.
    assert fine == pytest.approx(
        between([(x, y, k, same) for k, (x, y) in enumerate(centres)]), rel=0.02
    )


def test_dense_contacts_take_a_coarser_mesh_within_the_budget():
    side = 20e-3
    grid = [(2e-3 + 0.8e-3 * i, 2e-3 + 0.8e-3 * j) for i in range(20) for j in range(20)]
    contacts = [(x, y, k, 0.25e-3) for k, (x, y) in enumerate(grid)]
    sizes = {}
    for budget in (150_000, 4_000):
        notes = set()
        size, edges, _ = sheet(
            box(0, 0, side, side), contacts, 1.0, 0.35e-3, 400, lambda: None, notes, budget
        )
        sizes[budget] = size, notes, solve(size, edges, [0], [399], MODES[0], fem=True)[0, 0]
    assert not sizes[150_000][1]
    assert sizes[4_000][1] == {"접점이 밀집한 구리면 · 접점 주변 메시를 줄여 계산"}
    assert sizes[4_000][0] < sizes[150_000][0]
    assert sizes[4_000][2] == pytest.approx(sizes[150_000][2], rel=0.1)
