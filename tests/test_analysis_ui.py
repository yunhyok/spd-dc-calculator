"""The analysis selection and saved pitches are independent of the electrical ports and units."""

import threading
from dataclasses import replace
from pathlib import Path

import pytest
from openpyxl import load_workbook
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QInputDialog,
    QPushButton,
)

from spd_dc import preferences
from spd_dc.app import DEMO, Window, apply_theme
from spd_dc.export import export
from spd_dc.measure import MODES, calculate
from spd_dc.model import Settings
from spd_dc.spd import scan
from spd_dc.views import FinishDialog


@pytest.fixture
def app():
    qt = QApplication.instance() or QApplication([])
    apply_theme(qt)
    yield qt
    qt.processEvents()


@pytest.fixture
def window(app):
    w = Window()
    yield w
    w.close()


def test_angle_status_follows_the_loaded_stackup(window, tmp_path):
    text = DEMO.read_text(encoding="utf-8")
    spd = tmp_path / "tilted.spd"
    spd.write_text(
        text.replace(".EndPackage", ".TrapezoidalTraceAngle Layer=Signal$TOP Angle=75\n.EndPackage"),
        encoding="utf-8",
    )
    window.loaded(scan(spd))
    assert "경사 1층" in window.info.text() and "Signal$TOP   75°" in window.info.toolTip()
    many = scan(spd)
    for i in range(50):
        many.layers[f"Signal$extra{i}"] = many.layers["Signal$TOP"]
    window.loaded(many)
    assert "외 43층" in window.info.toolTip() and "Stackup" in window.info.toolTip()
    window.loaded(scan(DEMO))
    assert "기본 90°" in window.info.text() and "75°" not in window.info.toolTip()


def test_analysis_is_independent_and_restart_keeps_both_pitches(app):
    # Settings written by 0.4.1 contain neither a mode-specific pitch nor an adaptive switch.
    preferences.write(pitch_mm=0.275, temperature=55, mode=MODES[3], unit="Ohm", gpu=False)
    w = Window()
    try:
        assert w.options == Settings(55, pitch_mm=0.275)
        assert w.analysis.currentText() == "일반 해석" and w.analysis.accessibleName() == "해석 방식"
        w.loaded(scan(DEMO))
        before = w.src.value(), w.dst.value(), w.nets.checked.copy()
        QTest.keyClick(w.analysis, Qt.Key.Key_Down)
        assert w.analysis.currentText() == "정밀 해석"
        assert w.options == Settings(55, pitch_mm=0.05, analysis="precision")
        assert (w.src.value(), w.dst.value(), w.nets.checked) == before
        assert w.mode.currentText() == MODES[3] and w.unit.currentText() == "Ohm"
        w.apply_settings(replace(w.options, pitch_mm=0.041, adaptive=False), w.performance)
    finally:
        w.close()

    assert preferences.write(width_um=125)  # A custom fallback width saved by 0.7.1.
    again = Window()
    try:
        assert again.options == Settings(55, pitch_mm=0.041, analysis="precision", adaptive=False)
        assert again.analysis.currentData() == "precision" and not again.use_gpu.isChecked()
        again.analysis.setCurrentIndex(0)
        assert again.options == Settings(55, pitch_mm=0.275, adaptive=False)
        again.analysis.setCurrentIndex(1)
        assert again.options.pitch_mm == 0.041
    finally:
        again.close()
    assert "width_um" not in preferences.read()


def test_finish_dialog_is_precision_only_and_remembers_the_same_drawing(window, monkeypatch, tmp_path):
    w = window
    w.loaded(scan(DEMO))
    assert w.finish.isHidden()
    w.analysis.setCurrentIndex(1)
    assert not w.finish.isHidden()
    w.widths = w.board.trace_widths_um()

    def enter(dialog):
        assert list(dialog.fields) == [120, 200]
        cell = dialog.fields[200]
        for bad in ("0", "-3", "NaN", "1e999", "abc"):
            cell.setText(bad)
            dialog.accept()
            assert not dialog.result() and not dialog.error.isHidden()
        cell.setText("175.5")
        dialog.angle_fields["Signal$TOP"].setText("180")
        dialog.accept()
        assert not dialog.result() and dialog.tabs.currentIndex() == 1
        monkeypatch.setattr(QInputDialog, "getDouble", lambda *args: (72.5, True))
        dialog.fill_angles()
        assert all(field.text() == "72.5" for field in dialog.angle_fields.values())
        dialog.angle_fields["Signal$BOTTOM"].clear()
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(FinishDialog, "exec", enter)
    w.edit_finish()
    assert w.options.finish_um == ((200, 175.5),)
    assert w.options.angles_deg == (("Signal$TOP", 72.5),)
    assert not {"finish_um", "angles_deg"} & preferences.read().keys()
    again = Window()
    try:
        again.loaded(scan(DEMO))
        assert again.options == w.options
        again.analysis.setCurrentIndex(0)
        assert not again.options.finish and not again.options.angles
        again.analysis.setCurrentIndex(1)
        assert again.options == w.options
        other = tmp_path / "other.spd"
        other.write_bytes(DEMO.read_bytes())
        again.loaded(scan(other))
        assert not again.options.finish_um and not again.options.angles_deg
    finally:
        again.close()

    def erase(dialog):
        assert dialog.fields[200].text() == "175.5"
        dialog.clear_tab()
        assert dialog.angle_fields["Signal$TOP"].text() == "72.5"
        dialog.tabs.setCurrentIndex(1)
        dialog.clear_tab()
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(FinishDialog, "exec", lambda dialog: dialog.reject())
    w.edit_finish()
    assert w.options.finish_um == ((200, 175.5),)
    monkeypatch.setattr(FinishDialog, "exec", erase)
    w.edit_finish()
    assert not w.options.finish_um and not w.options.angles_deg


def test_finish_dialog_takes_one_value_per_row_from_the_keyboard(window, app):
    board = scan(DEMO)
    window.show()
    dialog = FinishDialog(window, board.trace_widths_um(), board.layers, Settings(analysis="precision"))
    dialog.show()
    dialog.activateWindow()
    QTest.qWaitForWindowActive(dialog)
    # A refused value is selected for typing over; Tab then goes to the next row and Enter applies.
    QTest.keyClicks(app.focusWidget(), "abc")
    apply = next(b for b in dialog.findChildren(QPushButton) if b.text() == "적용")
    QTest.mouseClick(apply, Qt.MouseButton.LeftButton)
    assert not dialog.result() and dialog.isVisible() and app.focusWidget() is dialog.fields[120]
    QTest.keyClicks(app.focusWidget(), "90")
    QTest.keyClick(app.focusWidget(), Qt.Key.Key_Tab)
    assert app.focusWidget() is dialog.fields[200]
    QTest.keyClicks(app.focusWidget(), "150")
    QTest.keyClick(app.focusWidget(), Qt.Key.Key_Return)
    assert dialog.result() and dialog.finish_um == ((120, 90), (200, 150))
    dialog.deleteLater()


def test_settings_retry_a_windows_lock_and_keep_the_old_file_if_it_persists(monkeypatch):
    assert preferences.write(gpu=False, analysis="standard")
    original = Path.replace
    attempts = []

    def locked(path, target):
        attempts.append(target)
        if len(attempts) != 2:
            exc = PermissionError("locked")
            exc.winerror = 5
            raise exc
        return original(path, target)

    monkeypatch.setattr(Path, "replace", locked)
    assert preferences.write(gpu=True)
    assert len(attempts) == 2
    assert not preferences.write(analysis="precision")
    assert preferences.read() == {"gpu": True, "analysis": "standard"}
    # What could not replace the file is not left beside it.
    assert [path.name for path in preferences.home().iterdir()] == [preferences.FILE]


def test_settings_that_cannot_be_read_now_are_not_replaced_by_a_part(monkeypatch):
    kept = {"gpu": False, "unit": "Ohm", "drawing": {"nets": ["VDD"]}}
    assert preferences.write(**kept)
    original = Path.read_text
    refused = []

    def held(path, *args, **more):
        if path.name == preferences.FILE and len(refused) < limit:
            refused.append(path)
            exc = PermissionError("in use")
            exc.winerror = 32
            raise exc
        return original(path, *args, **more)

    monkeypatch.setattr(Path, "read_text", held)
    # Held for a moment: the values join what the file holds once it can be read.
    limit = 2
    assert preferences.write(unit="mOhm") and len(refused) == 2
    assert preferences.read() == {**kept, "unit": "mOhm"}
    # Held all the time: nothing is written, since all but the new values would be lost.
    limit = 100
    assert not preferences.write(unit="uOhm") and len(refused) == 2 + len(preferences.PAUSES)
    monkeypatch.setattr(Path, "read_text", original)
    assert preferences.read() == {**kept, "unit": "mOhm"}
    assert [path.name for path in preferences.home().iterdir()] == [preferences.FILE]
    # A file that makes no sense is still replaced: that is how the settings recover.
    (preferences.home() / preferences.FILE).write_text("{ no json", encoding="utf8")
    assert preferences.write(unit="Ohm") and preferences.read() == {"unit": "Ohm"}


def test_settings_that_are_held_for_a_moment_are_still_read(monkeypatch):
    kept = {"gpu": False, "unit": "Ohm", "temperature": 85.0}
    assert preferences.write(**kept)
    original = Path.read_text
    refused = []

    def held(path, *args, **more):
        if path.name == preferences.FILE and len(refused) < limit:
            refused.append(path)
            exc = PermissionError("in use")
            exc.winerror = 32
            raise exc
        return original(path, *args, **more)

    monkeypatch.setattr(Path, "read_text", held)
    # A window that read nothing here would show its defaults and write them when it closes.
    limit = 2
    assert preferences.read() == kept and len(refused) == 2
    limit = 3
    assert not preferences.load().gpu and len(refused) == 3
    # Held all the time: nothing is read, after as many attempts as before a write.
    limit = 100
    assert preferences.read() == {} and len(refused) == 3 + len(preferences.PAUSES)


def test_invalid_analysis_preferences_are_ignored(app):
    preferences.write(
        analysis=["precision"],
        adaptive="false",
        pitch_mm=True,
        analysis_pitches={"standard": False, "precision": 50},
    )
    w = Window()
    try:
        assert w.options == Settings()
        w.analysis.setCurrentIndex(1)
        assert w.options == Settings(analysis="precision")
    finally:
        w.close()


def test_dialog_cancel_and_recommended_pitch(window):
    w = window
    for accept in (False, True):
        dialog, entered = w.settings_dialog()
        mode = dialog.findChild(QComboBox)
        box = next(b for b in dialog.findChildren(QDoubleSpinBox) if "간격" in b.accessibleName())
        adapt = next(b for b in dialog.findChildren(QCheckBox) if "적응형" in b.text())
        reset = next(b for b in dialog.findChildren(QPushButton) if "권장" in b.text())
        assert entered()[0] == Settings() and box.value() == 0.175 and adapt.isChecked()
        box.setValue(0.215)
        mode.setCurrentIndex(1)
        assert box.value() == 0.05
        box.setValue(0.075)
        reset.click()
        assert box.value() == 0.05
        box.setValue(0.06)
        adapt.setChecked(False)
        mode.setCurrentIndex(0)
        assert box.value() == 0.215
        mode.setCurrentIndex(1)
        assert entered()[0] == Settings(pitch_mm=0.06, analysis="precision", adaptive=False)
        if accept:
            dialog.accept()
            w.apply_settings(*entered())
        else:
            dialog.reject()
            assert w.options == Settings() and w.analysis.currentData() == "standard"
        dialog.deleteLater()
    assert w.analysis.currentData() == "precision" and "0.06 mm" in w.conditions.text()
    w.analysis.setCurrentIndex(0)
    assert w.options == Settings(pitch_mm=0.215, adaptive=False)


def test_accept_saves_inactive_pitch_even_if_active_settings_are_unchanged(window):
    dialog, entered = window.settings_dialog()
    mode = dialog.findChild(QComboBox)
    mode.setCurrentIndex(1)
    pitch = next(b for b in dialog.findChildren(QDoubleSpinBox) if "간격" in b.accessibleName())
    pitch.setValue(0.065)
    mode.setCurrentIndex(0)
    dialog.accept()
    window.apply_settings(*entered())
    dialog.deleteLater()
    assert window.options == Settings()
    assert preferences.read()["analysis_pitches"] == {"standard": 0.175, "precision": 0.065}


def test_busy_window_locks_analysis_and_ignores_changes(window, app):
    w = window
    release = threading.Event()
    w.start("작업", lambda worker: release.wait(10), lambda _: None)
    try:
        assert not w.analysis.isEnabled() and not w.conditions.isEnabled()
        w.analysis.setCurrentIndex(1)
        w.apply_settings(Settings(analysis="precision"), w.performance)
        assert w.analysis.currentData() == "standard" and w.options == Settings()
    finally:
        release.set()
        assert w.worker.wait(5000)
        app.processEvents()
    assert w.analysis.isEnabled() and w.conditions.isEnabled()


@pytest.mark.parametrize("adaptive, net", [(True, "VDD"), (True, "CLK"), (False, "VDD")])
def test_analysis_provenance_and_stale_results(window, tmp_path, adaptive, net):
    w = window
    w.loaded(scan(DEMO))
    w.clear()
    w.search.setText(net)
    w.select_visible()
    options = Settings(45, pitch_mm=0.06, analysis="precision", adaptive=adaptive)
    w.apply_settings(options, w.performance)
    report = calculate(
        w.board, w.src.value(), w.dst.value(), w.mode.currentText(), w.nets.checked, options
    )
    stats, notes = report.stats[net]
    used = stats.get("adaptive_sheets", 0)
    if not adaptive or net == "CLK":
        assert not used
    else:
        assert used == 1
        # Exercise the optional four-terminal count even though the demo lacks these junctions.
        stats["local_cells"] = 4
    w.finished(report)
    summary = w.analysis_info.text()
    assert "정밀 해석" in summary and "요청 간격 0.06 mm" in summary
    assert (f"켬 ({used}면 적용)" if adaptive else "적응형 메시 끔") in summary
    assert f"적응형 적용 {used}면" in w.note.text()
    assert w.save.isEnabled()

    workbook = load_workbook(export(report, tmp_path / "result.xlsx", "mOhm"))
    try:
        assert summary in workbook["DCR"]["A1"].value
        assert workbook["DCR"]["G4"].value == "DCR (mOhm)"
        audit = workbook["NET"]
        assert summary in audit["A2"].value
        assert audit["J4"].value == "참고 사항" and (audit["J5"].value or "") == notes
        assert audit["K5"].value == used and audit["L5"].value == stats.get("local_cells", 0)
    finally:
        workbook.close()
    if adaptive and net == "VDD":
        w.analysis.setCurrentIndex(0)
    elif adaptive:
        w.apply_settings(replace(options, adaptive=False), w.performance)
    else:
        w.apply_settings(replace(options, pitch_mm=0.07), w.performance)
    assert w.report is None and not w.save.isEnabled() and not w.values.rows
    assert not w.analysis_info.text() and not w.note.toolTip()
    assert w.nets.checked == {net}
