"""Pins from several selected components must form physical terminals, not averaged DCRs."""

from collections import defaultdict

import pytest
from openpyxl import load_workbook
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLineEdit, QWidget
from test_parallel import in_processes, table

from spd_dc.app import Window, apply_theme
from spd_dc.export import export
from spd_dc.measure import MODES, Port, calculate, plan
from spd_dc.spd import scan
from spd_dc.views import Grid, Picker, Terminal

SRC = Port(("LGA_A", "LGA_B"))
DST = Port(("PROBE_A", "PROBE_B", "SPARE"))
R = 1e-3 / (58e6 * 35e-6 * 0.2e-3)


def grouped_layout(path):
    """Six radial traces meet in the middle. Three independent signals use different subsets."""
    lines = [".Package $Star", "Signal$TOP Thickness=35u Width=200u Conductivity=5.8e7"]
    refs = defaultdict(list)
    number = 0

    def node(net, x, y, name="", ref="", pin=""):
        nonlocal number
        number += 1
        code = f"Node{number}" + (f"!!{pin}" if pin else "") + f"::{net}"
        lines.append(f"{code} X={x}mm Y={y}mm Layer=Signal$TOP")
        if name:
            refs[name, ref].append(f"{pin} $Star.{code}")
        return code

    centre = node("VDD", 0, 0)
    for x, y, part, ref, pin in [
        (-1, 0, "LGA_A", "J1", "1"),
        (0, 2, "LGA_A", "J1", "2"),
        (0, -4, "LGA_A", "J2", "1"),
        (-4.8, 6.4, "LGA_B", "J1", "1"),
        (3, 0, "PROBE_A", "P1", "1"),
        (3.6, 4.8, "PROBE_B", "P2", "1"),
    ]:
        end = node("VDD", x, y, part, ref, pin)
        lines.append(f"Trace{number}::VDD StartingNode={centre} EndingNode={end}")
    for i, (a, b, p) in enumerate([("A", "A", "P1"), ("A", "B", "P2"), ("B", "A", "P1")], 1):
        start = node(f"S{i}", 0, 9 + i, "LGA_" + a, "J1", f"A{i}")
        end = node(f"S{i}", 10, 9 + i, "PROBE_" + b, p, f"B{i}")
        lines.append(f"Trace{number}::S{i} StartingNode={start} EndingNode={end}")
    node("TEST", 1, 15, "SPARE", "P3", "1")
    lines.append(".EndPackage")
    for (name, ref), pins in refs.items():
        lines.extend((f".Connect {ref} {name}", *pins, ".EndC"))
    lines.extend((".NetList", " PowerNets Color = RED", " VDD -> PowerNets", ".EndNetList", ".End"))
    path.write_text("\n".join(lines) + "\n", encoding="utf8")
    return scan(path)


@pytest.fixture
def board(tmp_path):
    return grouped_layout(tmp_path / "star.spd")


@pytest.mark.parametrize("mode", MODES)
def test_multi_component_analytic_star_and_independent_signals(board, mode):
    x = {("LGA_A / J1", "1"): 1, ("LGA_A / J1", "2"): 2, ("LGA_A / J2", "1"): 4, ("LGA_B / J1", "1"): 8}
    y = {("PROBE_A / P1", "1"): 3, ("PROBE_B / P2", "1"): 6}
    if mode.startswith("Lumped"):
        x = {("LGA_A + LGA_B", "전체 (4)"): 8 / 15}
    if mode.endswith("Lumped"):
        y = {("PROBE_A + PROBE_B", "전체 (2)"): 2}
    counts = {p.net: p.count() for p in plan(board, SRC, DST, mode)}
    assert counts == {"S1": 1, "S2": 1, "S3": 1, "VDD": len(x) * len(y), "TEST": 0}
    report = calculate(board, SRC, DST, mode, ["VDD", "S1", "S2", "S3"])
    assert all(r.status == "OK" and "SPARE" not in r.dst for r in report.rows)
    signals = report.rows[:3]
    assert [r.dst for r in signals] == ["PROBE_A / P1", "PROBE_B / P2", "PROBE_A / P1"]
    assert [r.ohm for r in signals] == pytest.approx([10 * R] * 3)
    star = report.rows[3:]
    pairs = {((r.src, r.src_pin), (r.dst, r.dst_pin)): r.ohm for r in star}
    assert len(pairs) == len(star)
    assert pairs == pytest.approx({(a, b): (x[a] + y[b]) * R for a in x for b in y})
    swapped = MODES[(0, 2, 1, 3)[MODES.index(mode)]]
    reverse = calculate(board, DST, SRC, swapped, ["VDD"])
    assert sorted(r.ohm for r in reverse.rows) == pytest.approx(sorted(r.ohm for r in star))


def test_single_ref_and_grouped_probes_do_not_mix_or_require_every_component(board):
    refs = Port("LGA_A")
    rows = calculate(board, refs, DST, MODES[0], ["S1", "S2", "VDD"]).rows
    assert [r.src for r in rows] == ["J1", "J1", "J1", "J2"]
    assert [r.ohm for r in rows] == pytest.approx([10 * R, 10 * R, (2 / 3 + 2) * R, 6 * R])
    one = Port("LGA_A", "J1", ("2",))
    assert calculate(board, one, DST, MODES[0], ["VDD"]).rows[0].ohm == pytest.approx(4 * R)
    combined = Port("LGA_A", combine=True)
    assert calculate(board, combined, DST, MODES[0], ["VDD"]).rows[0].ohm == pytest.approx(
        (4 / 7 + 2) * R
    )


def test_overlap_excludes_affected_nets_only(board):
    dest = Port(("LGA_B", "PROBE_A", "PROBE_B"))
    plans = {p.net: p for p in plan(board, SRC, dest, MODES[0])}
    assert plans["S1"].count() == plans["S2"].count() == 1
    assert not plans["VDD"].count() and not plans["S3"].count()
    report = calculate(board, SRC, dest, MODES[0], ["VDD", "S1"])
    assert [r.status for r in report.rows] == ["OK", "ERROR"]
    assert "같은 핀" in report.stats["VDD"][1]
    assert report.rows[1].ohm is None


def test_parallel_plans_log_and_original_pin_provenance(board, monkeypatch, tmp_path):
    args = board, SRC, DST, MODES[0], ["VDD", "S1", "S2", "S3"]
    single = calculate(*args)
    log = []
    parallel = calculate(*args, performance=in_processes(monkeypatch), log=log.append)
    assert parallel.workers == 2 and table(parallel) == table(single)
    assert any("[S2] 입력" in t and "PROBE_B" in t and "PROBE_A" not in t for t in log)
    wb = load_workbook(export(parallel, tmp_path / "group.xlsx", "mOhm"))
    assert wb["DCR"]["C8"].value == "LGA_A + LGA_B"
    assert wb["DCR"]["E8"].value == "PROBE_A + PROBE_B"
    assert wb["DCR"]["G8"].value == pytest.approx((8 / 15 + 2) * R * 1000)
    pins = list(wb["Pins"].iter_rows(min_row=5, values_only=True))
    assert len(pins) == 12 and all(r[2] != "SPARE" for r in pins)
    assert {r[2:5] for r in pins if r[:2] == ("VDD", "입력")} == {
        ("LGA_A", "J1", "1"),
        ("LGA_A", "J1", "2"),
        ("LGA_A", "J2", "1"),
        ("LGA_B", "J1", "1"),
    }
    wb.close()


def test_group_picker_filter_cancel_roundtrip_and_single_return(board, monkeypatch):
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    w = Window()
    w.loaded(board)
    w.split.setEnabled(True)
    w.src.load(board, "LGA_A")
    w.dst.load(board, "PROBE_A")
    original = w.src.value()

    def pick(dialog):
        search = dialog.findChild(QLineEdit)
        view = dialog.findChild(Grid)
        ok = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
        assert dialog.model.checked == {"LGA_A"}
        dialog.model.checked.clear()
        dialog.model.refresh()
        assert not ok.isEnabled()
        search.setText("j1")
        assert len(dialog.model.rows) == 2
        view.selectAll()
        QTest.keyClick(view, Qt.Key.Key_Space)
        assert ok.isEnabled()
        search.setText("probe")
        assert set(dialog.model.checked) == set(SRC.names)
        return True

    monkeypatch.setattr(Picker, "exec", lambda dlg: False)
    w.src.multi.click()
    assert w.src.value() == original
    monkeypatch.setattr(Picker, "exec", pick)
    w.src.multi.click()
    assert w.src.value() == SRC and not w.src.ref.isEnabled() and not w.src.select.isEnabled()

    def probes(dlg):
        dlg.model.checked = set(DST.names)
        return True

    monkeypatch.setattr(Picker, "exec", probes)
    w.dst.multi.click()
    assert w.dst.value() == DST and len(w.nets.rows) == 4
    w.select_visible()
    assert w.counts["VDD"] == 1
    assert next(row for row in w.nets.rows if row[0] == "VDD")[2:5] == (4, 2, "1")
    assert "PROBE_B" in w.nets.notes["S2"] and "SPARE" not in w.nets.notes["S2"]
    w.mode.setCurrentIndex(3)
    assert w.counts["VDD"] == 8
    w.finished(calculate(board, SRC, DST, MODES[3], w.nets.checked))
    assert len(w.values.rows) == 11 and w.save.isEnabled()
    w.close()
    w = Window()
    w.loaded(board)
    w.split.setEnabled(True)
    assert (w.src.value(), w.dst.value()) == (SRC, DST)
    assert w.mode.currentIndex() == 3 and w.nets.checked == {"S1", "S2", "S3", "VDD"}
    w.finished(calculate(board, SRC, DST, MODES[3], w.nets.checked))
    assert w.report and w.save.isEnabled()
    w.src.component.setCurrentText("LGA_A")
    assert w.src.value() == original and w.src.ref.isEnabled()
    assert not w.save.isEnabled() and not w.report and not w.values.rows
    w.close()


def test_result_table_fits_three_active_groups_and_resets_for_single(board):
    app = QApplication.instance() or QApplication([])
    w = Window()
    w.loaded(board)
    src = Port("LGA_A", "J1")
    dst = Port(("PROBE_A", "PROBE_B", "LGA_B"))
    w.finished(calculate(board, src, dst, MODES[0], ["VDD"]))
    # The terminals follow the resistance, the length, the impedance and the status.
    assert w.values.headers[7] == "출력" and w.values.rows[0][7] == "PROBE_A + PROBE_B + LGA_B"
    column = w.result_table.columnWidth(7)
    assert min(w.result_table.sizeHintForColumn(7), 220) <= column <= 220
    report = calculate(board, src, Port("PROBE_A"), MODES[0], ["VDD"])
    report.rows[0].src_pin = "전체 (1234)"
    report.rows[0].dst_pin = "전체 (5678)"
    w.finished(report)
    assert w.result_table.columnWidth(7) < column
    for i in (6, 8):
        assert w.result_table.columnWidth(i) >= min(120, w.result_table.sizeHintForColumn(i))
    w.close()
    app.processEvents()


def test_many_refdes_remain_searchable_and_single_pin_filter_works(board, monkeypatch):
    app = QApplication.instance() or QApplication([])
    terminal = Terminal("출력")
    refs = board.components["PROBE_A"]
    refs.update({f"P{i}": refs["P1"] for i in range(2, 2001)})
    terminal.load(board, "PROBE_B")

    def select_by_ref(dialog):
        dialog.findChild(QLineEdit).setText("p2000")
        assert len(dialog.model.rows) == 1
        assert dialog.model.rows[0][:2] == ("PROBE_A", "P2000 외 1,999개")
        dialog.model.checked = {"PROBE_A"}
        return True

    monkeypatch.setattr(Picker, "exec", select_by_ref)
    terminal.multi.click()
    assert terminal.value() == Port("PROBE_A")
    terminal.ref.setCurrentText("P2000")

    def select_by_net(dialog):
        dialog.findChild(QLineEdit).setText("s3")
        assert dialog.model.rows == [("B3", "S3")]
        dialog.model.mark([0], True)
        return True

    monkeypatch.setattr(Picker, "exec", select_by_net)
    terminal.select.click()
    assert terminal.value() == Port("PROBE_A", "P2000", ("B3",))
    assert set(terminal.value().groups(board)) == {"S3"}
    groups = Port(("PROBE_A", "PROBE_B"))
    multiple = next(p for p in plan(board, SRC, groups, MODES[1]) if p.net == "S3")
    assert multiple.count() == 2000 and "외 1,994개" in multiple.terminals()
    terminal.close()
    app.processEvents()


@pytest.mark.parametrize("components", [False, True])
def test_enter_in_the_search_field_applies_the_selection(components):
    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    owner.title = "입력"
    if components:
        data = [("LGA_A", ["J1", "J2"], "2", "3"), ("LGA_B", ["J1"], "1", "1")]
        headers, widths, chosen = ["Component", "RefDes", "NET 수", "핀 수"], [200, 76, 76], {"LGA_A"}
    else:
        data = [("1", "VDD"), ("2", "VDD"), ("A1", "GND"), ("A2", "GND")]
        headers, widths, chosen = ["핀", "NET"], [290], {"1", "A1"}
    dialog = Picker(owner, chosen, data, headers, widths, components=components)
    closed = []
    dialog.finished.connect(closed.append)
    dialog.show()
    QTest.qWaitForWindowExposed(dialog)
    search = dialog.findChild(QLineEdit)
    search.setFocus()
    # Enter is for the button that applies, not for the first one, which checks every row shown.
    QTest.keyClick(search, Qt.Key.Key_Return)
    app.processEvents()
    assert dialog.model.checked == chosen
    assert closed == [QDialog.DialogCode.Accepted] and not dialog.isVisible()
    dialog.deleteLater()
    owner.deleteLater()
    app.processEvents()


def test_reject_unknown_or_corrupt_selection(board):
    app = QApplication.instance() or QApplication([])
    w = Window()
    w.loaded(board)
    saved = w.selection()["source"]
    for invalid in ([], ["LGA_A"], ["LGA_A", "LGA_A"], ["LGA_A", "unknown"], ["LGA_A", {}]):
        assert not w.src.restore(board, dict(saved, component=invalid, ref="", pins=[], combine=False))
    with pytest.raises(ValueError, match="도면에 없는"):
        plan(board, Port(("LGA_A", "unknown")), DST, MODES[0])
    w.close()
    app.processEvents()
