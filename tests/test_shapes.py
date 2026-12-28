"""Rows of a Shape that name no NET, where several NETs have rows in that Shape."""

from array import array
from pathlib import Path

import numpy as np
import pytest
from shapely import box

from spd_dc import measure, resources
from spd_dc.measure import MODES, Performance, Port, calculate
from spd_dc.model import Settings
from spd_dc.resources import cores
from spd_dc.sheet import SLIVER, copper
from spd_dc.spd import Holes, record, scan

DEMO = Path(__file__).resolve().parents[1] / "spd_dc" / "Demo.spd"
SRC, DST = Port("DUT"), Port("LGA")
PATCH = "Box2::DATA+ 4mm 8mm 2mm 2mm"  # copper of a second NET in the Shape of the example
TAKEN = "소속 NET 없는 구멍으로 구리 제거 · Signal$TOP"
LEFT_OUT = "소속 NET 없는 Shape 제외"


def drawing(tmp_path, *rows, name="Shared.spd"):
    """The example with rows added at the end of its Shape, which VDD has copper in."""
    text = DEMO.read_text(encoding="utf8")
    assert text.count(".EndShape\n") == 1
    path = tmp_path / name
    end = "".join(f"{row}\n" for row in (*rows, ".EndShape"))
    path.write_text(text.replace(".EndShape\n", end), encoding="utf8")
    return scan(path)


def measured(board, monkeypatch, nets=("DATA", "VDD"), **options):
    """Status, resistance and remarks of each NET, measured in this process."""
    monkeypatch.setattr(measure, "POOL_SECONDS", float("inf"))
    report = calculate(
        board, SRC, DST, MODES[0], list(nets), performance=Performance(workers=1), **options
    )
    return {row.net: (row.status, row.ohm, report.stats[row.net][1]) for row in report.rows}


def values(result):
    return {net: row[:2] for net, row in result.items()}


@pytest.fixture
def plain(tmp_path, monkeypatch):
    """Two NETs with copper in one Shape, and no row without a name."""
    result = measured(drawing(tmp_path, PATCH, name="Plain.spd"), monkeypatch)
    assert all(status == "OK" and ohm > 0 and not notes for status, ohm, notes in result.values())
    return result


def test_holes_of_the_board_leave_copper_that_they_do_not_reach_as_it_is(tmp_path, monkeypatch, plain):
    # Tooling holes and a slot at the end of the Shape of a layer, away from the copper of either NET.
    slot = "Polygon9- 40mm 40mm 42mm 40mm\n+ 42mm 41mm 40mm 41mm"
    board = drawing(tmp_path, PATCH, "Circle7- 30mm 30mm 1.5mm", "Circle8- -30mm 3mm 0.8mm", slot)
    assert set(board.voids) == {"Pour"} and not board.notes
    with board.path.open("rb") as stream:
        data = stream.read()
    assert [record(data, pos).split()[0] for pos in board.voids["Pour"].offsets] == [
        "Circle7-",
        "Circle8-",
        "Polygon9-",
    ]
    assert not len(board.voids["Pour"].copper)
    # Not a digit of either result depends on rows that take nothing away.
    assert measured(board, monkeypatch) == plain


def test_a_hole_of_the_board_takes_away_the_copper_under_it(tmp_path, monkeypatch, plain):
    named = measured(
        drawing(tmp_path, PATCH, "Circle7::VDD- 3mm 3mm 1mm", name="Named.spd"), monkeypatch
    )
    loose = measured(drawing(tmp_path, PATCH, "Circle7- 3mm 3mm 1mm"), monkeypatch)
    assert values(loose) == values(named) and loose["VDD"][1] > 1.05 * plain["VDD"][1]
    assert loose["VDD"][2] == f"{TAKEN} 1개" and not named["VDD"][2]
    assert loose["DATA"] == plain["DATA"]


def test_a_hole_of_the_board_leaves_copper_that_is_drawn_after_it(tmp_path, monkeypatch, plain):
    hole = "Circle7- 5mm 9mm 0.5mm"
    assert measured(drawing(tmp_path, hole, PATCH, name="Before.spd"), monkeypatch) == plain
    after = measured(drawing(tmp_path, PATCH, hole), monkeypatch)
    assert after["DATA"][1] > 1.001 * plain["DATA"][1] and after["DATA"][2] == f"{TAKEN} 1개"
    assert after["VDD"] == plain["VDD"]


def test_holes_are_counted_by_layer_and_only_where_copper_is_left(tmp_path, monkeypatch, plain):
    rows = (
        PATCH,
        "Circle3- 6mm 3mm 0.5mm",  # inside the cut of VDD that the example has there
        "Circle4- 3mm 3mm 0.5mm",
        "Box5- 8mm 2mm 1mm 1mm",
        "Circle6- 5mm 9mm 0.4mm",
        "Box7- 0mm 6mm 12mm 1mm",  # along the edge of the copper of VDD, on none of it
    )
    result = measured(drawing(tmp_path, *rows), monkeypatch)
    assert result["VDD"][2] == f"{TAKEN} 2개" and result["DATA"][2] == f"{TAKEN} 1개"
    assert result["VDD"][1] > plain["VDD"][1] and result["DATA"][1] > plain["DATA"][1]


def test_copper_of_no_net_joins_none_of_the_nets_of_its_shape(tmp_path, monkeypatch, plain):
    # It lies along the whole trace of DATA: as copper of DATA it would carry most of the current.
    board = drawing(tmp_path, PATCH, "Box9+ 0mm 6.5mm 12mm 4mm")
    assert board.notes == [LEFT_OUT] and not board.voids
    result = measured(board, monkeypatch)
    assert values(result) == values(plain)
    assert all(notes == LEFT_OUT for *_, notes in result.values())


def test_a_hole_in_copper_of_no_net_is_not_a_hole_of_the_board(tmp_path, monkeypatch, plain):
    hole = "Circle7- 5mm 9mm 0.5mm"  # on the copper of DATA
    # Like the drill of a pad without a NET: the hole lies inside copper of no NET drawn before it.
    board = drawing(tmp_path, PATCH, "Box9+ 3mm 7mm 4mm 4mm", hole)
    result = measured(board, monkeypatch)
    assert values(result) == values(plain) and result["DATA"][2] == LEFT_OUT
    assert board.voids["Pour"].through.tolist() == [False]
    # Across the edge of that copper, or drawn before it, the hole goes through the board.
    for k, rows in enumerate(
        [(PATCH, "Box9+ 3mm 7mm 2mm 4mm", hole), (PATCH, hole, "Box9+ 3mm 7mm 4mm 4mm")]
    ):
        board = drawing(tmp_path, *rows, name=f"Through {k}.spd")
        result = measured(board, monkeypatch)
        assert result["DATA"][1] > 1.001 * plain["DATA"][1]
        assert result["DATA"][2] == f"{LEFT_OUT} · {TAKEN} 1개"
        assert result["VDD"][:2] == plain["VDD"][:2] and result["VDD"][2] == LEFT_OUT
        assert board.voids["Pour"].through.tolist() == [True]


def test_a_shape_of_one_net_keeps_its_rows_without_a_name(tmp_path, monkeypatch):
    # Without a second NET in the Shape, its rows without a name are rows of VDD, as they were.
    named = drawing(
        tmp_path, "Circle7::VDD- 3mm 3mm 1mm", "Box9::VDD+ 12mm 0mm 2mm 6mm", name="Named.spd"
    )
    board = drawing(tmp_path, "Circle7- 3mm 3mm 1mm", "Box9+ 12mm 0mm 2mm 6mm")
    assert not board.voids and not board.notes
    assert len(board.shapes["VDD"]["Pour"]) == len(named.shapes["VDD"]["Pour"]) == 4
    result = measured(board, monkeypatch)
    assert result == measured(named, monkeypatch) and not result["VDD"][2]


def test_a_shape_that_no_net_has_rows_in_is_left_out(tmp_path, monkeypatch):
    lone = (".EndShape", ".Shape Lone", "Box9+ 0mm 6.5mm 12mm 4mm", "Circle7- 3mm 8mm 1mm")
    board = drawing(tmp_path, *lone)
    assert board.notes == [LEFT_OUT] and not board.voids and set(board.shapes) == {"VDD"}
    result = measured(board, monkeypatch)
    assert values(result) == values(measured(scan(DEMO), monkeypatch))
    assert all(notes == LEFT_OUT for *_, notes in result.values())


def test_a_hole_of_the_board_that_cannot_be_read_is_an_error_of_the_nets_there(tmp_path, monkeypatch):
    board = drawing(tmp_path, PATCH, "Arc7- 3mm 3mm 1mm")
    result = measured(board, monkeypatch, nets=("CLK", "DATA", "VDD"))
    assert [result[net][0] for net in ("CLK", "DATA", "VDD")] == ["OK", "ERROR", "ERROR"]
    assert "지원하지 않는 영역 · Arc7-" in result["VDD"][2]
    assert result["CLK"] == measured(scan(DEMO), monkeypatch, nets=("CLK",))["CLK"]


def test_what_is_found_about_the_holes_serves_another_mesh(tmp_path, monkeypatch):
    rows = (PATCH, "Circle7- 3mm 3mm 1mm", "Circle8- 5mm 9mm 0.5mm", "Circle9- 30mm 30mm 1mm")
    board = drawing(tmp_path, *rows)
    assert board.voids["Pour"].bounds is None
    measured(board, monkeypatch, settings=Settings(pitch_mm=0.3))
    bounds = board.voids["Pour"].bounds
    assert bounds == pytest.approx(
        np.array([[2, 2, 4, 4], [4.5, 8.5, 5.5, 9.5], [29, 29, 31, 31]]) * 1e-3
    )
    again = measured(board, monkeypatch, settings=Settings(pitch_mm=0.1))
    assert board.voids["Pour"].bounds is bounds
    fresh = measured(
        drawing(tmp_path, *rows, name="Fresh.spd"), monkeypatch, settings=Settings(pitch_mm=0.1)
    )
    assert again == fresh and again["VDD"][2] == again["DATA"][2] == f"{TAKEN} 1개"


def test_holes_of_the_board_reach_the_worker_processes(tmp_path, monkeypatch):
    rows = (PATCH, "Box9+ 3mm 10.5mm 1mm 1mm", "Circle7- 3mm 3mm 1mm", "Circle8- 5mm 9mm 0.5mm")
    here = measured(drawing(tmp_path, *rows, name="Here.spd"), monkeypatch)
    assert here["VDD"][2] == here["DATA"][2] == f"{LEFT_OUT} · {TAKEN} 1개"
    monkeypatch.setattr(measure, "cores", lambda: max(2, cores()))
    monkeypatch.setattr(resources, "cores", lambda: max(2, cores()))
    monkeypatch.setattr(measure, "POOL_SECONDS", 0.0)
    monkeypatch.setattr(measure, "JOB_SECONDS", 1e-9)
    for board in (drawing(tmp_path, *rows), drawing(tmp_path, *rows, name="Surveyed.spd")):
        if board.path.name == "Surveyed.spd":
            # What this process found about the holes goes to the workers with the board.
            assert measured(board, monkeypatch) == here and board.voids["Pour"].bounds is not None
            monkeypatch.setattr(measure, "POOL_SECONDS", 0.0)
        report = calculate(
            board, SRC, DST, MODES[0], ["DATA", "VDD"], performance=Performance(workers=2)
        )
        assert report.workers == 2
        assert {row.net: (row.status, row.ohm, report.stats[row.net][1]) for row in report.rows} == here


def rows_of(records):
    offsets = np.cumsum([0, *map(len, records)])[:-1].tolist()
    return b"".join(records), offsets


def test_copper_with_holes_of_the_board_in_both_ways_of_overlaying():
    records = [
        b"Box1::A+ 0 0 10 10\n",
        b"Box2::A- 4 4 2 2\n",
        b"Circle1- 5 5 0.5\n",  # inside the cut of the NET: nothing is left under it
        b"Box3::A+ 20 0 10 10\n",
        b"Box4- 9 9 12 2\n",  # across both pieces: one hole
        b"Box5- 40 40 1 1\n",  # away from the copper
        b"Box6- 0 0 1e-6 1e-6\n",  # less than counts
        b"Box7::A+ 9 9 1 1\n",  # an island added back where the hole was
        b"Box8- 9.2 9.2 0.2 0.2\n",  # and a hole in the island
        b"Box9::A- 50 50 1 1\n",
    ]
    data, offsets = rows_of(records)
    own = [pos for pos, row in zip(offsets, records, strict=True) if b"::" in row]
    loose = [pos for pos, row in zip(offsets, records, strict=True) if b"::" not in row]
    assert 1e-6 * 1e-6 < SLIVER < 0.2 * 0.2
    expected = (box(0, 0, 10, 10) - box(4, 4, 6, 6) - box(9, 9, 21, 11)) | box(9, 9, 10, 10)
    expected = (expected - box(9.2, 9.2, 9.4, 9.4)) | (box(20, 0, 30, 10) - box(9, 9, 21, 11))
    assert expected.area == pytest.approx(194.96)
    holes = Holes(array("Q", loose), array("Q"))
    area, count = copper(data, own, 0.1, lambda: None, holes)
    assert count == 2 and area.equals(expected)
    assert holes.through.all() and len(holes.bounds) == 5
    bulk, count = copper(data, own + [own[-1]] * 2048, 0.1, lambda: None, holes)
    assert count == 2 and bulk.equals(expected)
    # Without the holes of the board, and with holes that take nothing: the copper of the NET alone.
    alone, count = copper(data, own, 0.1, lambda: None)
    assert count == 0 and alone.area == pytest.approx(196.0)
    idle = Holes(array("Q", [loose[0], loose[2], loose[3]]), array("Q"))
    for rows in (own, own + [own[-1]] * 2048):
        area, count = copper(data, rows, 0.1, lambda: None, idle)
        assert count == 0 and area.equals_exact(copper(data, rows, 0.1, lambda: None)[0], 0)


@pytest.mark.parametrize(
    "pad, hole",
    [
        ("Box1 0.75mm 0mm 2mm 2mm", "Circle2- 2.25mm 1mm 0.5mm"),  # touches a side of the box
        ("Circle1 1.75mm 2.25mm 1.25mm", "Circle2- 1.75mm 1.75mm 0.75mm"),  # touches the circle
        ("Circle1 3mm 3mm 1mm", "Circle2- 3mm 3mm 1mm"),  # as large as the pad
        ("Polygon1 0mm 0mm 3mm 0mm 0mm 3mm", "Polygon2- 1mm 1mm 2mm 1mm 1mm 2mm"),  # along a side
        ("Box1 0mm 0mm 0.3mm 0.3mm", "Box2- 0.1mm 0.1mm 0.2mm 0.2mm"),  # shares a corner
    ],
)
def test_a_hole_that_touches_the_edge_of_copper_of_no_net_from_inside_is_in_it(pad, hole):
    # Whether such a hole is inside to the last digit depends on how its coordinates round.
    plane = "Box9::A+ -5mm -5mm 20mm 20mm"  # copper of a NET under all of it
    data, offsets = rows_of([f"{row}\n".encode() for row in (plane, pad, hole)])
    holes = Holes(array("Q", offsets[2:]), array("Q", offsets[1:2]))
    area, count = copper(data, offsets[:1], 1e-4, lambda: None, holes)
    assert holes.through.tolist() == [False] and count == 0
    assert area.equals(box(-5e-3, -5e-3, 15e-3, 15e-3))
    # The same hole before that copper in the file goes through the board.
    data, offsets = rows_of([f"{row}\n".encode() for row in (plane, hole, pad)])
    holes = Holes(array("Q", offsets[1:2]), array("Q", offsets[2:]))
    area, count = copper(data, offsets[:1], 1e-4, lambda: None, holes)
    assert holes.through.tolist() == [True] and count == 1 and area.area < 4e-4


def test_a_hole_is_outside_copper_of_no_net_from_a_sliver_on():
    plane, pad = "Box9::A+ -5mm -5mm 20mm 20mm", "Box1 0mm 0mm 1mm 1mm"
    assert 0.2e-3 * 1e-7 < SLIVER < 0.2e-3 * 1e-6
    for beyond, through in ((1e-4, False), (1e-3, True)):  # mm of the hole past the side of the pad
        hole = f"Box2- {0.8 + beyond}mm 0.4mm 0.2mm 0.2mm"
        data, offsets = rows_of([f"{row}\n".encode() for row in (plane, pad, hole)])
        holes = Holes(array("Q", offsets[2:]), array("Q", offsets[1:2]))
        assert copper(data, offsets[:1], 1e-4, lambda: None, holes)[1] == through
        assert holes.through.tolist() == [through]


@pytest.mark.parametrize(
    "rows, taking, left",
    [
        # A cut of the NET before its copper takes nothing off it: the hole there has copper under it.
        (["Box1::A- 0 0 2 2", "Box2::A+ 0 0 10 10", "Box3- 0.5 0.5 1 1"], 1, 99.0),
        # A cut of the NET after its copper and half over the hole: the other half is under the hole.
        (["Box1::A+ 0 0 10 10", "Box2::A- 5 5 1 1", "Box3- 5.5 5 1 1"], 1, 98.5),
        (["Box1::A+ 0 0 10 10", "Box3- 5.5 5 1 1", "Box2::A- 5 5 1 1"], 1, 98.5),
        # Two cuts of the NET that cover the hole between them: nothing is under it.
        (
            ["Box1::A+ 0 0 10 10", "Box2::A- 7 7 1 1", "Box3::A- 8 7 1 1", "Box4- 7.5 7.25 1 0.5"],
            0,
            98.0,
        ),
        # One cut of the NET that covers it, written after the hole.
        (["Box1::A+ 0 0 10 10", "Circle2- 5 5 0.5", "Box3::A- 4 4 2 2"], 0, 96.0),
        # Copper drawn after the hole is not under it, the copper before it that it does not reach neither.
        (["Box1::A+ 0 0 10 10", "Box2- 20 0 5 5", "Box3::A+ 20 0 5 5"], 0, 125.0),
        # A hole across the edge of the copper: the part on the copper.
        (["Box1::A+ 0 0 10 10", "Box2- 9.5 4 1 1"], 1, 99.5),
        # A hole that touches the copper along a side, and one at a corner.
        (["Box1::A+ 0 0 10 10", "Box2- 10 4 1 1", "Box3- 10 10 1 1"], 0, 100.0),
    ],
)
def test_the_copper_left_under_a_hole_of_the_board_decides_whether_it_takes_any(rows, taking, left):
    data, offsets = rows_of([f"{row}\n".encode() for row in rows])
    own = [pos for pos, row in zip(offsets, rows, strict=True) if "::" in row]
    loose = [pos for pos, row in zip(offsets, rows, strict=True) if "::" not in row]
    # The last row of the NET written 2,048 times more changes nothing but the way of overlaying.
    for positions in (own, own + [own[-1]] * 2048):
        area, count = copper(data, positions, 0.1, lambda: None, Holes(array("Q", loose), array("Q")))
        assert count == taking and area.area == pytest.approx(left, abs=1e-9)


def test_a_net_with_cuts_only_meets_no_hole_of_the_board():
    data, offsets = rows_of([b"Box1::A- 0 0 10 10\n", b"Circle1- 5 5 1\n"])
    holes = Holes(array("Q", offsets[1:]), array("Q"))
    area, count = copper(data, offsets[:1], 0.1, lambda: None, holes)
    assert area.is_empty and count == 0 and holes.bounds is None
