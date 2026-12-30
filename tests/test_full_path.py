"""Independent DC checks on an assembled PCB, without an external simulator."""

from dataclasses import replace
from math import pi

import pytest
from openpyxl import load_workbook
from PySide6.QtWidgets import QApplication
from test_parallel import in_processes

from spd_dc import large
from spd_dc.app import DEMO, FULL_DEMO, Window
from spd_dc.export import export
from spd_dc.measure import MODES, Port, calculate, plan
from spd_dc.model import Settings
from spd_dc.spd import scan

TOP, BOTTOM = Port("POGO"), Port("LGA")
PAIR = ("POGO_PAD", "LGA_PAD")
VIA = 0.001 / (5e7 * pi * (0.0001**2 - 0.00008**2))
EXPECTED = 0.02 + VIA + 0.09 / 2


def drawing(tmp_path, *changes, base=FULL_DEMO):
    text = base.read_text(encoding="utf8")
    for old, new in changes:
        assert old in text
        text = text.replace(old, new)
    path = tmp_path / "회로.spd"
    path.write_text(text, encoding="utf8")
    return scan(path)


def measure(board, mode=MODES[0], **kwargs):
    return calculate(board, TOP, BOTTOM, mode, [PAIR], full=True, **kwargs)


def test_top_to_bottom_parallel_paths_include_shared_copper_exactly_once(tmp_path):
    board = scan(FULL_DEMO)
    assert not any(p.count() for p in plan(board, TOP, BOTTOM, MODES[0]))
    assert [p.count() for p in plan(board, TOP, BOTTOM, MODES[0], full=True)] == [1]
    assert board.placements["P1"] == "Signal$TOP" and board.placements["J1"] == "Signal$BOTTOM"
    report = measure(board, settings=Settings(analysis="precision"))
    (row,) = report.rows
    assert row.ohm == pytest.approx(EXPECTED, rel=1e-12)
    assert row.status == "OK" and row.length is None
    path = report.paths[row.net]
    assert set(path.nets) == {"POGO_PAD", "LGA_PAD", "CONTACT"}
    assert [p.ref for p in path.parts] == ["K1", "R1", "R2"]
    assert report.stats[row.net][0]["traces"] == 7
    reverse = calculate(board, BOTTOM, TOP, MODES[0], [PAIR[::-1]], full=True)
    assert reverse.rows[0].ohm == pytest.approx(EXPECTED)
    wider = measure(board, settings=Settings(analysis="precision", finish_um=((100, 200),)))
    assert wider.rows[0].ohm == pytest.approx(0.01 + VIA + 1 / (1 / 0.075 + 1 / 0.08))

    book = load_workbook(export(report, tmp_path / "PCB.xlsx", "mOhm"))
    assert book["DCR"]["A5"].value == PAIR[0] and book["DCR"]["I5"].value == PAIR[1]
    assert book["DCR"]["G5"].value == pytest.approx(EXPECTED * 1000)
    assert book["DCR"]["K5"].value == 3
    assert [r[6].value for r in book["Pins"]][4:] == ["Signal$TOP", "Signal$BOTTOM"]
    assert [r[7].value for r in book["SPICE"]][4:] == pytest.approx([40, 70, 20])
    assert "Rcoil" not in [r[4].value for r in book["SPICE"]]
    book.close()


@pytest.mark.parametrize("mode", MODES)
def test_only_lumped_electrodes_are_shorted(tmp_path, mode):
    board = drawing(
        tmp_path,
        (
            ".EndPackage",
            """Node14::POGO_PAD X=8mm Y=0mm Layer=Signal$TOP
Node15::LGA_PAD X=-1mm Y=0mm Layer=Signal$BOTTOM
Trace8::POGO_PAD StartingNode=Node11!!B1 EndingNode=Node14
Trace9::LGA_PAD StartingNode=Node1!!A1 EndingNode=Node15
.EndPackage""",
        ),
        ("B1 $PCB.", "B2 $PCB.Node14::POGO_PAD\nB1 $PCB."),
        ("A1 $PCB.", "A2 $PCB.Node15::LGA_PAD\nA1 $PCB."),
    )
    rows = measure(board, mode).rows
    assert len(rows) == (2 if mode.startswith("Multiple") else 1) * (
        2 if mode.endswith("Multiple") else 1
    )
    for row in rows:
        extra = 0.01 * ((row.src_pin == "B2") + (row.dst_pin == "A2"))
        assert row.ohm == pytest.approx(EXPECTED + extra)


def test_detour_returns_to_same_net_and_internal_nodes_are_local_to_each_ref(tmp_path):
    extra = """.PartialCkt Route ExtNode = 1 2
R1 1 mid 7m
R2 mid 2 13m
.EndPartialCkt
.Connect R1 Route
1 $Demo.Node1!!1::DATA
2 $Demo.Node3!!2::CLK
.EndC
.Connect R2 Route
1 $Demo.Node2!!A1::DATA
2 $Demo.Node6!!A2::CLK
.EndC
"""
    board = drawing(tmp_path, (".NetList", extra + ".NetList"), base=DEMO)
    args = (board, Port("DUT"), Port("LGA"), MODES[0])
    clk, data = calculate(*args, ["DATA", "CLK"]).rows
    through = calculate(*args, [("DATA", "DATA")], full=True)
    assert through.rows[0].ohm == pytest.approx(1 / (1 / data.ohm + 1 / (clk.ohm + 0.04)))
    assert len(through.paths["DATA → DATA"].parts) == 2
    assert data.length and not through.rows[0].length


def test_unbalanced_bridge_keeps_the_cross_connection(tmp_path):
    bridge = """R1 1 x 1
R2 x 2 2
R3 1 y 3
R4 y 2 4
R5 x y 5"""
    board = drawing(tmp_path, ("R1 1 2 70m", bridge), ("Rcontact 3 2 40m", "C1 3 2 1u"))
    # At 1 V, the two midpoints are 102/155 V and 92/155 V. The source supplies 74/155 A.
    assert measure(board).rows[0].ohm == pytest.approx(0.04 + VIA + 155 / 74)


def test_plane_and_same_net_spice_branch_in_parallel(tmp_path):
    branch = """.PartialCkt Shunt ExtNode = 1 2
R1 1 2 2m
.EndP
.Connect R1 Shunt
1 $Demo.Node7!!3::VDD
2 $Demo.Node9!!B1::VDD
.EndC
"""
    board = drawing(tmp_path, (".NetList", branch + ".NetList"), base=DEMO)
    args = board, Port("DUT"), Port("LGA"), MODES[0]
    copper = calculate(*args, ["VDD"]).rows[0].ohm
    with_shunt = calculate(*args, [("VDD", "VDD")], full=True).rows[0].ohm
    assert with_shunt == pytest.approx(1 / (1 / copper + 1 / 0.002))
    bare = scan(DEMO)
    assert calculate(bare, *args[1:], [("VDD", "VDD")], full=True).rows[0].ohm == pytest.approx(copper)


@pytest.mark.parametrize("value", ["0", "100k", "1t"])
def test_extreme_off_resistance_and_zero_ohm_jumper(tmp_path, value):
    board = drawing(
        tmp_path, ("R1 1 2 70m", "C1 1 2 1u"), ("Rcontact 3 2 40m", f"Rcontact 3 2 {value}")
    )
    expected = {"0": 0, "100k": 1e5, "1t": 1e12}[value] + 0.07 + VIA
    assert measure(board).rows[0].ohm == pytest.approx(expected, rel=1e-12)


@pytest.mark.parametrize("attribute", ["Absent=1", "Usage = 0b111000", "Usage=56", "Usage=0x38"])
def test_disabled_is_open_and_never_guessed_from_name(tmp_path, attribute):
    board = drawing(tmp_path, ("Usage=0b1000 Checked=1", attribute), ("R1 1 2 70m", "C1 1 2 1u"))
    (row,) = measure(board).rows
    assert row.status == "OPEN" and row.ohm is None


@pytest.mark.parametrize(
    "change",
    [
        ("Rcoil 1 8 500\nRcontact 3 2 40m", ""),
        ("Rcontact 3 2 40m", "Rcontact 3 2 40m\nD1 2 3 unknown"),
        ("Rcontact 3 2 40m", "S1 3 2 1 8 Relay ON"),
        ("3 $PCB.Node4", "9 $PCB.Node4"),
        ("K1 RELAY", "K1 RELAY_SHORT"),
        ("Usage=0b1000", "Usage=broken"),
        ("Usage=0b1000", "Absent=2"),
    ],
)
def test_unknown_contact_cannot_leave_a_false_ok_through_a_parallel_resistor(tmp_path, change):
    report = measure(drawing(tmp_path, change))
    (row,) = report.rows
    assert row.status == "ERROR" and row.ohm is None
    assert "K1" in report.stats[row.net][1]
    book = load_workbook(export(report, tmp_path / "error.xlsx", "Ohm"))
    assert book["DCR"]["G5"].value is None and book["SPICE"]["B5"].value == "K1"
    book.close()


def test_dangling_unmodeled_circuit_does_not_disqualify_unrelated_measurements(tmp_path):
    extra = """.Connect UNKNOWN Unmodeled
1 $PCB.Node6!!2::CONTACT
2 $PCB.Node12!!1::COIL_P
.EndC
.Connect UNKNOWN2 Unmodeled
1 $PCB.Node12!!1::COIL_P
2 $PCB.Node13!!8::COIL_N
.EndC
"""
    board = drawing(tmp_path, (".Component J1", extra + ".Component J1"))
    assert measure(board).rows[0].ohm == pytest.approx(EXPECTED)


def test_unselected_ref_of_endpoint_type_still_needs_a_model(tmp_path):
    board = drawing(tmp_path, ("K1 RELAY Usage", "K1 POGO Usage"))
    report = calculate(board, Port("POGO", pins=("B1",)), BOTTOM, MODES[0], [PAIR], full=True)
    assert report.rows[0].status == "ERROR" and "K1" in report.stats[report.rows[0].net][1]


@pytest.mark.parametrize("suffix", [":LGA_PAD", ""])
def test_package_node_reference_keeps_the_parallel_branch(tmp_path, suffix):
    board = drawing(tmp_path, ("$PCB.Node5!!1::LGA_PAD", "$PCB.Node5!!1" + suffix))
    assert measure(board).rows[0].ohm == pytest.approx(EXPECTED)


def test_parallel_worker_and_large_graph_keep_intermediate_nets(monkeypatch):
    board = scan(FULL_DEMO)
    performance = replace(in_processes(monkeypatch, 1), gpu=False)
    assert measure(board, performance=performance).rows[0].ohm == pytest.approx(EXPECTED)
    monkeypatch.setattr("spd_dc.measure.POOL_SECONDS", float("inf"))
    monkeypatch.setattr(large, "DIRECT_LIMIT", 1)
    assert measure(board).rows[0].ohm == pytest.approx(EXPECTED)


@pytest.mark.parametrize("contact", ["2k", "10g", "1t"])
@pytest.mark.parametrize("alone", [False, True])
def test_large_graph_keeps_a_resistance_far_above_the_copper(tmp_path, monkeypatch, contact, alone):
    # The relay contact beside the way through the other resistor, or the only way there is.
    changes = [("Rcontact 3 2 40m", f"Rcontact 3 2 {contact}")]
    if alone:
        changes.append(("R1 1 2 70m", "C1 1 2 1u"))
    board = drawing(tmp_path, *changes)
    exact = measure(board).rows[0].ohm
    assert (exact > 2000) == alone
    monkeypatch.setattr("spd_dc.measure.POOL_SECONDS", float("inf"))
    monkeypatch.setattr(large, "DIRECT_LIMIT", 1)
    report = measure(board)
    assert report.rows[0].ohm == pytest.approx(exact, rel=1e-9 if alone else 1e-6)
    assert ("도체 구간별 풀이" in report.stats[report.rows[0].net][1]) == alone


def test_limit_covers_cumulative_work_before_meshing(monkeypatch):
    board = scan(FULL_DEMO)
    monkeypatch.setattr("spd_dc.measure.PATH_RECORDS", 10)
    monkeypatch.setattr("spd_dc.paths.build", lambda *a, **kw: pytest.fail("preflight did not run"))
    with pytest.raises(ValueError, match="누적 NET"):
        calculate(
            board, TOP, Port(("LGA", "R20")), MODES[0], [PAIR, ("POGO_PAD", "CONTACT")], full=True
        )


def test_full_ui_selection_round_trip_and_partial_mode_restored():
    app = QApplication.instance() or QApplication([])
    window = Window()
    window.loaded(scan(FULL_DEMO))
    assert window.scope.currentIndex() == 1 and window.calc.isEnabled()
    assert window.nets.checked == {"POGO_PAD → LGA_PAD"}
    assert "TOP" in window.src.ref.currentText() and "BOTTOM" in window.dst.ref.currentText()
    window.finished(measure(window.board))
    assert window.values.rows[0][1] == pytest.approx(EXPECTED * 1000)
    assert "K1" in window.note.text() and window.save.isEnabled()
    window.close()
    app.processEvents()
    reopened = Window()
    reopened.loaded(scan(FULL_DEMO))
    assert reopened.nets.checked == window.nets.checked
    reopened.scope.setCurrentIndex(0)
    assert not reopened.nets.checked and not reopened.calc.isEnabled()
    reopened.loaded(scan(DEMO))
    assert reopened.scope.currentIndex() == 0 and len(reopened.nets.checked) == 3
    reopened.close()
