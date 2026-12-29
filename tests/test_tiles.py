"""Large-plane reduction, including the electrical independence of repeated layers."""

from types import SimpleNamespace

import numpy as np
import pytest
import shapely as sh
from test_large import graph_of, measure
from test_parallel import DST, SRC, here, layout

from spd_dc import large, model, tiles
from spd_dc.measure import MODES, Settings, calculate
from spd_dc.resources import GIB, Limits
from spd_dc.sheet import sheet
from spd_dc.spd import scan


def resistance(poly, contacts, step):
    n = len(contacts)
    size, block, _ = tiles.condense(poly, contacts, 1.0, step, n, lambda: None)
    graph = large.assemble([block], size, np.arange(n), lambda: None)
    values, _, _ = measure(graph, [([0], [1]), ([1], [0])])
    assert values[0] == pytest.approx(values[1], rel=1e-6)
    return values[0]


@pytest.mark.parametrize("step", [2e-3, 3e-3])
def test_full_width_electrodes_linear_potential(step):
    frame = (0.0001, 0.0016, 1.0, 0.0)
    contacts = [(0.0001, 0.0015, 0, 0.0001, frame), (0.0083, 0.0015, 1, 0.0001, frame)]
    r = resistance(sh.box(0.0, 0.0, 0.0084, 0.003), contacts, step)
    assert r == pytest.approx(8 / 3, rel=1.0e-5)


def test_fine_sheet_and_partly_cut_interface():
    contacts = [(0.00114, 0.00212, 0, 0.000125), (0.00925, 0.00437, 1, 0.000125)]
    plate = sh.box(0.0001, -0.00041, 0.0108, 0.00647)
    slot = sh.box(0.00387, -0.0005, 0.00419, 0.00424)
    cut = plate - slot
    size, edges, _ = sheet(cut, contacts, 1.0, 0.025e-3, 2, lambda: None, adaptive=True)
    (expected,), _, _ = measure(graph_of(size, edges), [([0], [1])])
    r = resistance(cut, contacts, 0.002)
    assert r > resistance(plate, contacts, 0.002)
    assert r == pytest.approx(expected, rel=0.05)


def test_tangent_void_survives_fast_clipping():
    hole = sh.Point(0.002, 0.0013).buffer(0.001, quad_segs=8)
    poly = sh.box(0.0, 0.0, 0.003, 0.005) - hole
    assert poly.is_valid
    pieces = tiles._tiles(poly, 0.002, lambda: None, np.array([-0.0002, -0.0001]))
    assert sh.is_valid(pieces).all()
    assert sh.union_all(pieces).symmetric_difference(poly).area < 1e-18


def test_condensed_island_preserves_floating_and_lumped_pins():
    contacts = [
        (0.0003, 0.0003, 1, 0.0001),
        (0.0019, 0.0016, 3, 0.00012),
        (0.0027, 0.0008, 4, 0.0001),
    ]
    poly = sh.box(0.0, 0.0, 0.003, 0.002)
    size, edges, _ = sheet(poly, contacts, 1.0, 0.05e-3, 5, lambda: None)
    island = tiles.island(edges, 5)
    assert island[0].dtype == island[1].dtype == np.int32
    reduced = large.assemble([island], 5, np.arange(5), lambda: None)
    pairs = [([1], [4]), ([1, 3], [4]), ([1, 3, 0], [4, 2])]
    full, _, _ = measure(graph_of(size, edges), pairs)
    result, _, messages = measure(reduced, pairs)
    assert result == pytest.approx(full, rel=1e-7)
    assert any("입력 2/3 · 출력 1/2" in line for line in messages)


def test_layout_and_repeated_layer_criteria():
    data = b"Box1::A+ 0 0 1 2\nBox22::A+ 0 0 1 2\nBox3::A- 0 0 1 2\n"
    starts = [0, data.index(b"Box22"), data.index(b"Box3")]
    layers = {key: [off] * 4096 for key, off in zip("ABC", starts, strict=True)}
    b = SimpleNamespace(patches={}, drills={})
    assert tiles.outlines(b, data, layers, {}, lambda: None) == dict(A="A", B="A", C="C")
    b.drills["B"] = object()
    assert tiles.outlines(b, data, layers, {}, lambda: None)["B"] == "B"
    b.drills.clear()
    assert tiles.outlines(b, data, layers, {"B": object()}, lambda: None)["B"] == "B"


def test_template_keeps_separate_potentials_and_contact_order():
    poly = sh.box(0.0, 0.0, 0.1, 0.1)
    contacts = [(0.01, 0.02, 9, 0.0001, None), (0.03, 0.04, 4, 0.0001, None)]
    other = [(0.03, 0.04, 3, 0.0001, None), (0.01, 0.02, 1, 0.0001, None)]
    jobs = [(1, "A", poly, contacts, 1.0), (2, "B", poly, other, 1.0), (3, "C", poly, other, 2.0)]
    assert tiles.repeated(jobs) == {1: 0}
    original = (11, (np.array([9, 4]), np.array([10, 9]), np.array([0.8, 0.2])), 2, True)
    _, (a, b, _), _, _ = tiles.remap(original, 10, contacts, other)
    assert a.tolist() == [1, 3] and b.tolist() == [10, 1]
    assert original[1][0].tolist() == [9, 4]


def perforated(tmp_path, point, performance):
    """A VDD plane with the antipads of 144 GND vias, and at will a trace end that is a point contact."""
    rows = [".Package $P", ".Shape Pour", "Box1::VDD+ 0mm 0mm 12mm 12mm"]
    rows += ["Circle1::VDD- 1mm 1mm 0.03mm"] * point  # The Node of the first via is in this void.
    rows += [".EndShape", "Signal$TOP Thickness = 35u Material = Copper", "Medium$A Thickness = 0.1mm"]
    rows += ["Plane$P Thickness = 20u Material = Copper", "Patch1 Shape = Pour Layer = Plane$P"]
    rows += ["Medium$B Thickness = 0.1mm", "Signal$BOTTOM Thickness = 35u Material = Copper"]
    pins = []
    for k, (xy, outer) in enumerate((("X = 1mm Y = 1mm", "TOP"), ("X = 11mm Y = 11mm", "BOTTOM"))):
        ends = [f"Node{k}0!!1::VDD", f"Node{k}1::VDD"]
        rows += [
            f"{ends[0]} {xy} Layer = Signal${outer} PadStack = PAD",
            f"{ends[1]} {xy} Layer = Plane$P",
        ]
        upper, lower = ends[:: 1 if outer == "TOP" else -1]
        rows += [f"Via{k}::VDD UpperNode = {upper} LowerNode = {lower} PadStack = BARREL"]
        pins += [f".Connect U{k} {('DUT', 'LGA')[k]}", f"1 $P.{ends[0]}", ".EndC"]
    for i in range(144):
        xy = f"X = {1.5 + 0.7 * (i % 12):g}mm Y = {1.5 + 0.7 * (i // 12):g}mm"
        rows += [f"NodeA{i}::GND {xy} Layer = Signal$TOP", f"NodeB{i}::GND {xy} Layer = Signal$BOTTOM"]
        rows += [f"ViaG{i}::GND UpperNode = NodeA{i}::GND LowerNode = NodeB{i}::GND PadStack = THRU"]
    if point:  # A trace without pads that ends inside the barrel of that via.
        rows += [f"Node9{k}::VDD X = 1.06mm Y = {y}mm Layer = Plane$P" for k, y in enumerate((1, 1.3))]
        rows += ["Trace9::VDD StartingNode = Node90::VDD EndingNode = Node91::VDD Width = 0.1mm"]
    rows += [".PadStackDef PAD Material = Copper", ".PadDef DefaultLibLayer", "Regular Circle 0.2mm"]
    rows += [".EndPadDef", ".EndPadStackDef", ".PadStackDef BARREL 0.10mm 0.08mm Material = Copper"]
    rows += [".EndPadStackDef", ".PadStackDef THRU 0.10mm 0.08mm Material = Copper", ".PadDef Plane$P"]
    rows += ["Anti Circle 0.25mm", ".EndPadDef", ".EndPadStackDef", ".EndPackage", ".Material"]
    rows += [".MetalModel Copper", "25 5.8e7", ".EndMetalModel", ".EndMaterial", *pins]
    rows += [".NetList", " GND", " VDD -> PowerNets", ".EndNetList", ".End"]
    path = tmp_path / f"perforated{point}.spd"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return calculate(scan(path), SRC, DST, MODES[0], ["VDD"], performance=performance)


def test_perforated_plane_with_a_point_contact_is_meshed_whole(tmp_path, monkeypatch):
    by_regions, whole = (perforated(tmp_path, point, here(monkeypatch)) for point in (False, True))
    assert "다공 구리면" in by_regions.stats["VDD"][1] and "다공 구리면" not in whole.stats["VDD"][1]
    # The reduction by regions refuses a contact without a radius, and the NET ended in ERROR.
    assert [r.status for r in by_regions.rows + whole.rows] == ["OK", "OK"]
    # The void of 0.03 mm and the stub of 0.3 mm change the resistance little.
    assert whole.rows[0].ohm == pytest.approx(by_regions.rows[0].ohm, rel=0.2)


def test_large_stack_path_with_separate_vias(tmp_path, monkeypatch):
    board = layout(tmp_path)

    def run():
        return calculate(
            board,
            SRC,
            DST,
            MODES[0],
            ["VDD"],
            Settings(analysis="precision"),
            performance=here(monkeypatch),
        )

    direct = run()
    monkeypatch.setattr(tiles, "STACK_RECORDS", 1)
    monkeypatch.setattr(tiles, "TILE_AREA", 1e-6)
    reduced = run()
    assert "영역별" in reduced.stats["VDD"][1]
    assert all(q.status == "OK" for q in reduced.rows)
    assert [r.ohm for r in reduced.rows] == pytest.approx([r.ohm for r in direct.rows], rel=0.055)


def test_stack_refreshes_memory_after_meshing_and_reports_partial_work(tmp_path, monkeypatch):
    board = layout(tmp_path)
    monkeypatch.setattr(tiles, "STACK_RECORDS", 1)
    monkeypatch.setattr(tiles, "TILE_AREA", 1e-6)
    free = 2 * GIB
    monkeypatch.setattr(model, "memory", lambda: (8 * GIB, free))
    original = tiles.condense
    progress, midway = [], []

    def release(*args, report, **kwargs):
        nonlocal free
        report(5, 10)
        midway.append(progress[-1])
        free = 6 * GIB
        return original(*args, **kwargs)

    monkeypatch.setattr(tiles, "condense", release)
    circuit = model.build(
        board,
        board.path.read_bytes(),
        "VDD",
        limit=Limits(vertices=1),
        progress=progress.append,
        lumped=True,
    )
    assert circuit.graph is not None and circuit.size > 1
    assert midway and 0.3 < midway[0] < 1
    assert progress == pytest.approx(sorted(progress), abs=1e-14)
    assert progress[-1] == 1
