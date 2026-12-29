"""Integration tests for replacing filled loops once, and only when isolated."""

from math import pi

import pytest

from spd_dc.local_fem import admittance
from spd_dc.measure import MODES, Port, calculate
from spd_dc.model import Settings
from spd_dc.spd import scan

LAYOUT = """Title Four vias on a filled copper square
.Package $Demo
Signal$TOP Thickness = 10u
Medium$Core1 Thickness = 15u
Signal$MID Thickness = 10u
Medium$Core2 Thickness = 15u
Signal$BOT Thickness = 10u
.PadStackDef SOLID 20u 0
.EndPadStackDef
Node1!!1::NET X = 0u Y = 0u Layer = Signal$TOP
Node2!!2::NET X = 0u Y = 100u Layer = Signal$TOP
Node3!!3::NET X = 100u Y = 0u Layer = Signal$BOT
Node4!!4::NET X = 100u Y = 100u Layer = Signal$BOT
Node5::NET X = 0u Y = 0u Layer = Signal$MID
Node6::NET X = 0u Y = 100u Layer = Signal$MID
Node7::NET X = 100u Y = 0u Layer = Signal$MID
Node8::NET X = 100u Y = 100u Layer = Signal$MID
Via1::NET UpperNode = Node1!!1 LowerNode = Node5 PadStack = SOLID
Via2::NET UpperNode = Node2!!2 LowerNode = Node6 PadStack = SOLID
Via3::NET UpperNode = Node7 LowerNode = Node3!!3 PadStack = SOLID
Via4::NET UpperNode = Node8 LowerNode = Node4!!4 PadStack = SOLID
Trace1::NET StartingNode = Node5 EndingNode = Node6
Trace2::NET StartingNode = Node8 EndingNode = Node7
Trace3::NET StartingNode = Node7 EndingNode = Node5
Trace4::NET StartingNode = Node6 EndingNode = Node8
Trace5::NET StartingNode = Node7 EndingNode = Node6
Trace6::NET StartingNode = Node8 EndingNode = Node5
.EndPackage
.Connect U1 SOURCE
1 $Demo.Node1!!1::NET
2 $Demo.Node2!!2::NET
.EndC
.Connect U2 LOAD
3 $Demo.Node3!!3::NET
4 $Demo.Node4!!4::NET
.EndC
.End
"""


def run(tmp_path, layout=LAYOUT, *, layer_width=None, **kwargs):
    if layer_width is not None:
        layout = layout.replace("Signal$MID Thickness", f"Signal$MID Width={layer_width}u Thickness")
    path = tmp_path / "bridge.spd"
    path.write_text(layout, encoding="utf8")
    result = calculate(scan(path), Port("SOURCE"), Port("LOAD"), MODES[0], ["NET"], Settings(**kwargs))
    assert result.rows[0].status == "OK", result.stats
    return result.rows[0].ohm, result.stats["NET"][0]


@pytest.mark.parametrize("analysis", ["standard", "precision"])
def test_solid_bridge_keeps_vertical_resistance_once(tmp_path, analysis):
    measured, counts = run(tmp_path, analysis=analysis)
    assert counts["local_cells"] == 1
    g = admittance(analysis, (100, 100, 100, 100, 20, 20, 10, 15, 15, 58, 58, 58))
    barrel = 25e-6 / (58e6 * pi * (20e-6) ** 2)
    assert measured == pytest.approx(barrel + 1 / sum(g[1:5]), rel=1e-7)


@pytest.mark.parametrize("analysis", ["standard", "precision"])
def test_effective_width_reaches_the_local_solver(tmp_path, analysis):
    tilted = LAYOUT.replace(
        ".EndPackage", ".TrapezoidalTraceAngle Layer=Signal$MID Angle=45\n.EndPackage"
    )
    measured, counts = run(tmp_path, tilted, analysis=analysis, layer_width=110)
    reference, _ = run(tmp_path, analysis=analysis)
    assert counts["local_cells"] == 1 and counts["angled_traces"] == 6
    assert measured == pytest.approx(reference, rel=1e-9)


def test_no_resistance_jump_at_one_trace_width(tmp_path):
    low, high = [run(tmp_path, layer_width=w) for w in (99.99, 100.01)]
    assert low[1]["local_cells"] == high[1]["local_cells"] == 1
    assert low[0] == pytest.approx(high[0], rel=0.002)


@pytest.mark.parametrize(
    "layout",
    [
        LAYOUT.replace("20u 0", "20u 10u"),
        LAYOUT.replace("Node6\nTrace2", "Node6 EndingWidth = 110u\nTrace2"),
        LAYOUT.replace("Node6\nTrace2", "Node6 Thickness = 20u\nTrace2"),
        LAYOUT.replace(
            ".EndPackage",
            """Node9::NET X = -80u Y = 50u Layer = Signal$MID
Node10::NET X = 180u Y = 50u Layer = Signal$MID
Trace7::NET StartingNode = Node9 EndingNode = Node10
.EndPackage""",
        ),
        LAYOUT.replace(".EndC", "5 $Demo.Node5::NET\n.EndC", 1),
    ],
)
def test_unsupported_junctions_remain_traces(tmp_path, layout):
    assert not run(tmp_path, layout)[1]["local_cells"]


def test_open_loop_never_turns_into_a_plate(tmp_path):
    sides = "\n".join(line for line in LAYOUT.splitlines() if not line.startswith(("Trace5", "Trace6")))
    assert not run(tmp_path, sides, layer_width=95)[1]["local_cells"]


TILTED = ".TrapezoidalTraceAngle Layer=Signal$MID Angle={}\n.EndPackage"


@pytest.mark.parametrize("analysis", ["standard", "precision"])
def test_sloped_walls_leave_touching_sides_a_filled_plate(tmp_path, analysis):
    # Sides alone, as wide as their spacing, fill the square where they were drawn: at the wide
    # face. The narrower width that carries the current is no slit between them.
    sides = "\n".join(line for line in LAYOUT.splitlines() if not line.startswith(("Trace5", "Trace6")))
    flat, counts = run(tmp_path, sides, analysis=analysis)
    assert counts["local_cells"] == 1
    tilted = sides.replace(".EndPackage", TILTED.format(89.99))
    value, counts = run(tmp_path, tilted, analysis=analysis)
    assert counts["local_cells"] == 1 and counts["angled_traces"] == 4
    assert value == pytest.approx(flat, rel=1e-4)
    # A slit at the wide face is one at any angle.
    assert not run(tmp_path, tilted, analysis=analysis, layer_width=95)[1]["local_cells"]


@pytest.mark.parametrize("distance,expected", [(107, 0), (111, 1)])
def test_neighbour_is_kept_clear_of_the_drawn_width(tmp_path, distance, expected):
    # Traces 110 um wide at the wide face and 100 um for the current. One that passes 107 um
    # from the corners overlaps the square as it was drawn.
    extra = f"""Node9::NET X = -{distance}u Y = -80u Layer = Signal$MID
Node10::NET X = -{distance}u Y = 180u Layer = Signal$MID
Trace7::NET StartingNode = Node9 EndingNode = Node10
{TILTED.format(45)}"""
    layout = LAYOUT.replace(".EndPackage", extra)
    assert run(tmp_path, layout, layer_width=110)[1]["local_cells"] == expected


@pytest.mark.parametrize("angle,expected", [(0, 0), (90, 1)])
def test_real_outline_of_a_neighbouring_pad(tmp_path, angle, expected):
    pad = f""".PadStackDef LAND
.PadDef Signal$MID
Regular Box 180u 40u
.EndPadDef
.EndPadStackDef
Node9::NET X = -105u Y = 50u Layer = Signal$MID PadStack = LAND AbsoluteRotation = {angle}
.EndPackage"""
    assert run(tmp_path, LAYOUT.replace(".EndPackage", pad))[1]["local_cells"] == expected


@pytest.mark.parametrize(
    "regular,expected",
    [("Circle 50u", 1), ("Circle 90u", 0), ("Unsupported 50u", 0), ("Circle 50u OffsetX = 5u", 0)],
)
def test_via_land_must_fit_in_the_copper_outline(tmp_path, regular, expected):
    pad = f".PadDef Signal$MID\nRegular {regular}\n.EndPadDef\n.EndPadStackDef"
    layout = LAYOUT.replace(".EndPadStackDef", pad)
    assert run(tmp_path, layout, layer_width=99.99)[1]["local_cells"] == expected


def test_a_remote_branch_cannot_widen_its_neighbour(tmp_path):
    extra = """Node9::NET X = -65u Y = -100u Layer = Signal$MID
Node10::NET X = -65u Y = 200u Layer = Signal$MID
Node11::NET X = -265u Y = 200u Layer = Signal$MID
Trace7::NET StartingNode = Node9 EndingNode = Node10 Width = 20u
Trace8::NET StartingNode = Node10 EndingNode = Node11 Width = 60u
.EndPackage"""
    value, counts = run(tmp_path, LAYOUT.replace(".EndPackage", extra))
    assert counts["local_cells"] == 1 and value == pytest.approx(run(tmp_path)[0])


def test_corner_whose_barrel_takes_in_other_traces_stays_traces(tmp_path):
    def layout(x, *widths):
        # A fifth pin of the source, on traces that end at a point of their own near a corner.
        lines = [
            f"Node9::NET X = {x}u Y = {x}u Layer = Signal$MID",
            "Node10!!5::NET X = -300u Y = -300u Layer = Signal$MID",
            *(
                f"Trace{k}::NET StartingNode = Node10!!5 EndingNode = Node9 Width = {width}u"
                for k, width in enumerate(widths, 7)
            ),
            ".EndPackage",
        ]
        return LAYOUT.replace(".EndPackage", "\n".join(lines)).replace(
            ".EndC", "5 $Demo.Node10!!5::NET\n.EndC", 1
        )

    # 14 um from the corner, inside its barrel of 20 um: two traces are part of that via as one
    # trace of their widths together is, and the corner is no port of a four-terminal plate.
    pair, counts = run(tmp_path, layout(-10, 30, 30))
    single, alone = run(tmp_path, layout(-10, 60))
    assert counts["via_contacts"] == alone["via_contacts"] == 1
    assert not counts["local_cells"] and not alone["local_cells"]
    assert pair == pytest.approx(single, rel=1e-12)
    # 28 um from it they end outside, and carry nothing.
    apart, counts = run(tmp_path, layout(-20, 30, 30))
    assert not counts["via_contacts"] and not counts["local_cells"]
    assert pair < apart * (1 - 1e-3)


def test_solver_failure_keeps_original_branches(tmp_path, monkeypatch):
    def reject(*args):
        raise ArithmeticError

    monkeypatch.setattr("spd_dc.junctions.admittance", reject)
    value, counts = run(tmp_path)
    assert counts["local_fallback"] == 1 and not counts["local_cells"]
    assert value == pytest.approx((25e-6 / (pi * (20e-6) ** 2) + 0.5 / 10e-6) / 58e6)
