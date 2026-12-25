from math import log, pi
from pathlib import Path

import numpy as np
import pytest
from openpyxl import load_workbook
from shapely import box

from spd_dc.export import export
from spd_dc.measure import MODES, Port, calculate, plan
from spd_dc.model import Settings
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
        assert ws.freeze_panes == "B5" and ws.auto_filter.ref == "A4:H12"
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


def test_workbook_auto_split(tmp_path, monkeypatch):
    import spd_dc.export as xlsx

    monkeypatch.setattr(xlsx, "SHEET_ROWS", 3)
    b = scan(DEMO)
    r = calculate(b, SRC, DST, MODES[3], b.nets)
    wb = load_workbook(export(r, tmp_path / "split.xlsx", "mOhm"))
    names = [s for s in wb.sheetnames if s.startswith("DCR")]
    assert names == ["DCR", "DCR 2", "DCR 3"]
    assert wb["DCR 3"].auto_filter.ref == "A4:H6"
    assert len([n for n in wb.sheetnames if n.startswith("Pins")]) == 3
    assert [
        line[6] for n in names for line in wb[n].iter_rows(min_row=5, values_only=True)
    ] == pytest.approx([row.ohm * 1000 for row in r.rows])
    wb.close()
