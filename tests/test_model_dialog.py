"""End-to-end editing without a real library, simulator, or user's settings."""

import time
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
from test_full_path import EXPECTED, VIA, drawing, measure

from spd_dc import library, preferences, profiles
from spd_dc.app import FULL_DEMO, Window
from spd_dc.model_dialog import ModelDialog
from spd_dc.spd import scan

EXAMPLE = Path(__file__).resolve().parents[1] / "docs" / "relay-example.lib"
RELAY = "* 용도 측정\n" + EXAMPLE.read_text(encoding="utf8")


@pytest.fixture
def window():
    app = QApplication.instance() or QApplication([])
    w = Window()
    w.show()
    yield w
    w.close()
    app.processEvents()


def wait(widget):
    start = time.monotonic()
    while widget.worker is not None:
        QApplication.processEvents()
        time.sleep(0.002)
        assert time.monotonic() - start < 15
    QApplication.processEvents()


def test_index_search_load_edit_state_and_restore(window, tmp_path):
    board = drawing(tmp_path, ("Rcontact 3 2 40m", ""))
    original = board.path.read_bytes()
    folder = tmp_path / "SPICE"
    for name in ("A", "B"):
        (folder / name).mkdir(parents=True)
        (folder / name / "Relay.lib").write_text(RELAY, encoding="utf8")
    d = ModelDialog(window, board)
    d.find_part.setText("k1")
    d.role.setCurrentText("Relay")
    assert d.target == "RELAY" and d.states.count() == 2
    d.scan_folder(folder)
    wait(d)
    assert preferences.read()["library_folder"] == str(folder)
    d.query.setText("측정 channel_on")
    assert len(d.files.rows) == 2 and d.files.rows[0][2] != d.files.rows[1][2]
    for i, e in enumerate(d.matches):
        assert str(e.path) in d.files.data(d.files.index(i, 0), Qt.ItemDataRole.ToolTipRole)
    d.use.click()
    assert d.definition.currentText() == "Channel_ON"
    d.order.setText("1, 8, 2, 3")
    d.states.setCurrentText("OFF")
    d.query.setText("channel_off")
    assert [e.name for e in d.matches[:2]] == ["Channel_OFF"] * 2
    d.results.setCurrentIndex(d.files.index(1, 0))
    d.results.doubleClicked.emit(d.files.index(1, 0))
    d.order.setText("1 8 2 3")
    d.validate()
    assert "검사 통과" in d.note.text()
    d.states.setCurrentText("ON")
    assert d.order.text() == "1 8 2 3"
    d.editor.setPlainText(d.editor.toPlainText().replace("40m", "80m"))
    d.change_name("예비", True)
    d.editor.setPlainText("Ralt 2 3 10m")
    d.find_part.setText("no such device")
    assert not d.use.isEnabled() and not d.editor_box.isEnabled()
    d.find_part.setText("RELAY")
    assert d.states.count() == 3
    d.apply.click()
    assert d.result_board.assignments["RELAY"].states[2].label == "예비"
    assert (folder / "B" / "Relay.lib").read_text(encoding="utf8") == RELAY
    (folder / "A" / "Relay.lib").write_text("corrupted", encoding="utf8")
    restored = profiles.restore(scan(board.path))
    assert restored.assignments == d.result_board.assignments and board.path.read_bytes() == original
    assert [r.ohm for r in measure(restored).rows] == pytest.approx(
        [0.02 + VIA + 1 / (1 / 0.09 + 1 / 0.13), 0.11 + VIA, 0.02 + VIA + 1 / (1 / 0.09 + 1 / 0.06)]
    )


def test_direct_entry_delete_reset_and_cancel(window, tmp_path, monkeypatch):
    board = drawing(tmp_path)
    path = tmp_path / "single.mod"
    path.write_text("R1 1 2 20m")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(path), ""))
    d = ModelDialog(window, board)
    d.find_part.setText("R70")
    d.open_file()
    assert d.editor.toPlainText() == "R1 1 2 20m"
    d.clear_model()
    assert d.opened.isChecked() and not d.editor.isEnabled()
    d.accept()
    assert measure(d.result_board).rows[0].ohm == pytest.approx(0.11 + VIA)
    cancel = ModelDialog(window, d.result_board)
    cancel.find_part.setText("R70")
    cancel.reset_device()
    cancel.reject()
    assert cancel.result_board is None and profiles.restore(board).assignments
    restore = ModelDialog(window, d.result_board)
    restore.find_part.setText("R70")
    restore.reset_device()
    restore.accept()
    assert not profiles.restore(board).assignments
    assert measure(restore.result_board).rows[0].ohm == pytest.approx(EXPECTED)
    assert path.read_text() == "R1 1 2 20m"


def test_bulk_fixed_refs_rename_and_invalid_state_block_application(window, tmp_path, monkeypatch):
    board = drawing(tmp_path, (".Connect R2 R20", ".Connect R2 R70"))
    d = ModelDialog(window, board)
    d.find_part.setText("R70")
    d.role.setCurrentText("Switch")
    d.states.setCurrentText("OFF")
    d.opened.setChecked(True)
    d.refs_view.selectAll()
    d.choice.setCurrentText("OFF")
    d.set_fixed.click()
    d.change_name("절연", False)
    assert d.device.fixed == {"R1": "절연", "R2": "절연"}
    d.find_ref.setText("R2")
    d.refs_view.selectRow(0)
    d.choice.setCurrentIndex(0)
    d.set_fixed.click()
    assert d.device.fixed == {"R1": "절연"}
    d.remove_state()
    assert not d.device.fixed and d.states.count() == 1
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    d.accept()
    assert (
        "2개 이상" in warnings[0] and d.result_board is None and not profiles.restore(board).assignments
    )
    d.reject()


def test_closing_while_indexing_cancels_worker(window, tmp_path, monkeypatch):
    def busy(folder, check, progress):
        while True:
            check()
            time.sleep(0.002)

    monkeypatch.setattr(library, "scan", busy)
    d = ModelDialog(window, scan(FULL_DEMO))
    d.show()
    d.scan_folder(tmp_path)
    d.close()
    wait(d)
    assert not d.isVisible() and d.result_board is None


def test_window_filters_conditions_and_discards_stale_results_when_model_changes(window, monkeypatch):
    original = profiles.Device("일반", (profiles.State("기본", "R1 1 2 123m"),))
    profiles.save(profiles.applied(scan(FULL_DEMO), {"R20": original}))
    window.load_switches()
    wait(window)
    window.calc.click()
    wait(window)
    assert len(window.values.rows) == 4 and window.report.switching
    assert window.values.headers[2] == "릴레이·스위치 상태" and window.case_search.isVisible()
    window.case_search.setText("k1=OFF pogo_pad")
    assert len(window.values.rows) == 2 and "표시 2건" in window.result_summary.text()
    window.result_filter.setCurrentText("OPEN")
    assert len(window.values.rows) == 1 and window.values.rows[0][2] == "K1=OFF · R1=OFF"
    assert "K1=OFF" in window.values.data(window.values.index(0, 2), Qt.ItemDataRole.ToolTipRole)
    window.case_search.clear()
    window.result_filter.setCurrentIndex(0)

    def edit(dialog):
        dialog.find_part.setText("K1")
        dialog.reset_device()
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(ModelDialog, "exec", edit)
    window.edit_models()
    assert profiles.restore(scan(FULL_DEMO)).assignments == {"R20": original}
    assert not window.report and not window.values.rows and not window.save.isEnabled()
    assert set(window.board.assignments) == {"R70"} and window.scope.currentIndex() == 1
    window.calc.click()
    wait(window)
    assert [r[2] for r in window.values.rows] == ["R1=ON", "R1=OFF"]


def test_partial_edits_never_switch_contact_or_discard_a_pin_map(window):
    d = ModelDialog(window, profiles.example(scan(FULL_DEMO)))
    d.find_part.setText("K1")
    d.load_text(RELAY, "Channel_ON")
    d.order.setText("1 8 2 3")
    d.editor.setPlainText(RELAY.split(".ENDS", 1)[0])
    d.states.setCurrentText("OFF")
    d.states.setCurrentText("ON")
    assert d.order.text() == "1 8 2 3"
    d.editor.setPlainText(RELAY[RELAY.index(".SUBCKT Channel_OFF") :])
    d.validate()
    assert "찾을 수 없습니다" in d.note.text()
    assert d.definition.isEnabled()
    d.editor.setPlainText(RELAY)
    d.validate()
    assert d.definition.currentData() == "Channel_ON"
    assert "검사 통과" in d.note.text()
    d.accept()
    assert measure(d.result_board).rows[0].ohm == pytest.approx(EXPECTED)


def test_open_checkbox_retains_the_model_when_reenabled_after_reopen(window, tmp_path):
    board = profiles.example(drawing(tmp_path))
    d = ModelDialog(window, board)
    d.find_part.setText("K1")
    d.change_name("모든 조합", True)
    assert d.states.count() == 2
    d.opened.setChecked(True)
    d.states.setCurrentText("OFF")
    d.opened.setChecked(True)
    d.accept()
    window.load(board.path)
    wait(window)
    assert window.scope.currentIndex() == 1
    restore = ModelDialog(window, window.board)
    restore.find_part.setText("K1")
    for state in ("ON", "OFF"):
        restore.states.setCurrentText(state)
        assert restore.opened.isChecked()
        restore.opened.setChecked(False)
        assert "Rcoil" in restore.editor.toPlainText()
    restore.accept()
    assert restore.result_board.assignments == board.assignments


def test_unreadable_settings_require_explicit_fallback_to_unmodified_spd(window, tmp_path, monkeypatch):
    board = drawing(tmp_path)
    profiles.save(profiles.example(board))
    (file,) = (preferences.home() / "models").glob("*.json")
    file.write_text("{", encoding="utf8")
    answers = iter([QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])
    monkeypatch.setattr(QMessageBox, "question", lambda *args: next(answers))
    window.load(board.path)
    wait(window)
    assert window.board is None
    window.load(board.path)
    wait(window)
    assert window.board.path == board.path and not window.board.assignments
    assert file.read_text() == "{"
