import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from openpyxl import load_workbook
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDoubleSpinBox,
    QMessageBox,
    QPushButton,
    QSpinBox,
)

import spd_dc.app as application
from spd_dc import __version__, gpu
from spd_dc.app import DEMO, Window, apply_theme
from spd_dc.export import export
from spd_dc.measure import MODES, Port, calculate
from spd_dc.model import Settings
from spd_dc.progress import Pace
from spd_dc.resources import Performance, cores
from spd_dc.spd import scan


def test_workflow(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(str(args)))
    window = Window()
    window.resize(830, 550)
    window.show()

    def finish():
        start = time.monotonic()
        while window.worker is not None:
            app.processEvents()
            time.sleep(0.002)
            assert time.monotonic() - start < 20
        assert not errors

    window.demo.click()
    finish()
    assert len(window.nets.checked) == 3
    window.clear()
    window.search.setText("dat")
    assert len(window.nets.rows) == 1
    window.nets.setData(window.nets.index(0, 0), Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole)
    window.search.clear()
    assert window.nets.checked == {"DATA"}
    window.kind.setCurrentText("PWR")
    window.select_visible()
    assert window.nets.checked == {"DATA", "VDD"}
    window.mode.setCurrentIndex(3)
    window.calc.click()
    finish()
    assert len(window.values.rows) == 7 and window.save.isEnabled()
    old = window.values.rows[0][1]
    window.unit.setCurrentText("Ohm")
    assert abs(window.values.rows[0][1] * 1000 - old) < 1e-10
    destination = tmp_path / "결과.xlsx"
    window.save_to(destination)
    finish()
    wb = load_workbook(destination)
    assert wb["DCR"]["G4"].value == "DCR (Ohm)"
    assert wb["DCR"].max_row == 11
    wb.close()
    window.mode.setCurrentIndex(0)
    assert not window.save.isEnabled()
    window.close()


@pytest.fixture
def desk(monkeypatch):
    """A window, a wait for its task or for something else, and the messages it showed."""
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    window = Window()
    window.resize(1000, 600)
    window.show()

    def wait(done=lambda: window.worker is None, seconds=30):
        start = time.monotonic()
        while not done():
            app.processEvents()
            time.sleep(0.002)
            assert time.monotonic() - start < seconds
        app.processEvents()

    yield window, wait, errors
    if window.worker:
        window.stop()
    wait()
    window.close()


def test_status_bar_tells_progress_and_remaining_time(desk, monkeypatch):
    window, wait, errors = desk
    moment = [1000.0]
    monkeypatch.setattr(application, "Pace", lambda: Pace(lambda: moment[0]))
    steps = [threading.Event(), threading.Event()]
    seen = []

    def task(worker):
        steps[0].wait(30)
        worker.update(40.0, "NET 2 / 5   ·   VDD")
        steps[1].wait(30)
        worker.check()
        return "끝"

    window.start("계산 준비", task, seen.append)
    # Until the task reports, the bar only shows that something is going on.
    assert window.status.text() == "계산 준비"
    assert window.progress.isVisible() and window.progress.maximum() == 0
    assert window.cancel.isVisible() and not window.calc.isEnabled() and not window.open.isEnabled()
    assert window.elapsed.text() == "경과 0:00" and not window.remaining.isVisible()
    moment[0] += 20
    steps[0].set()
    wait(lambda: window.percent == 40)
    window.tick()
    assert window.status.text() == "NET 2 / 5   ·   VDD"
    assert (window.progress.maximum(), window.progress.value()) == (1000, 400)
    assert window.progress.text() == "40.0 %"
    assert window.elapsed.text() == "경과 0:20"
    assert window.remaining.isVisible() and window.remaining.text() == "남은 시간 약 30초"
    assert window.arrival.isVisible() and window.arrival.text().startswith("완료 예상 ")
    assert window.windowTitle().startswith("40 %")
    # A later report of less does not take the bar back.
    window.update_progress(25.0, "NET 2 / 5   ·   VDD")
    assert window.progress.value() == 400
    steps[1].set()
    wait()
    assert seen == ["끝"] and not errors
    for widget in (window.progress, window.elapsed, window.remaining, window.arrival, window.cancel):
        assert not widget.isVisible()
    assert window.windowTitle() == f"SPD DC Calculator   {__version__}"
    assert window.open.isEnabled()


def test_stop_button(desk):
    window, wait, errors = desk
    called = []

    def task(worker):
        worker.update(10.0, "작업")
        while True:
            worker.check()
            time.sleep(0.005)

    window.start("작업", task, called.append)
    wait(lambda: window.percent == 10)
    window.cancel.click()
    assert window.status.text() == "진행 중인 단계를 멈추는 중입니다."
    assert not window.cancel.isEnabled()
    wait()
    assert window.status.text().startswith("작업 중지됨   ·   경과 ")
    assert not called and not errors and window.open.isEnabled()


def test_failure_of_a_task_is_shown(desk):
    window, wait, errors = desk

    def task(worker):
        raise ValueError("도면을 읽을 수 없습니다.")

    window.start("작업", task, None)
    wait()
    assert errors == ["도면을 읽을 수 없습니다."] and window.status.text() == "작업 실패"


def test_window_closes_once_the_task_has_stopped(desk):
    window, wait, errors = desk
    release = threading.Event()

    def task(worker):
        release.wait(30)
        worker.check()

    window.start("작업", task, None)
    assert not window.close()
    assert window.isVisible() and window.closing and window.worker.halt.is_set()
    release.set()
    wait(lambda: not window.isVisible())
    assert window.worker is None and not errors


def test_temperature_of_the_drawing_becomes_the_condition(desk, tmp_path):
    window, wait, errors = desk
    title = "Title SPD DC Calculator - Synthetic 2-layer reference\n"
    text = DEMO.read_text(encoding="utf8")
    assert title in text
    hot = tmp_path / "Hot.spd"
    hot.write_text(text.replace(title, title + ".Temp 60\n"), encoding="utf8")
    plain = tmp_path / "Plain.spd"
    plain.write_text(text, encoding="utf8")
    default = Settings().temperature
    window.load(hot)
    wait()
    assert window.options.temperature == 60 and "60 °C" in window.conditions.text()
    assert "도면 온도(.Temp) 60 °C 적용" in window.status.text()
    window.load(plain)
    wait()
    assert window.options.temperature == default and ".Temp" not in window.status.text()
    # A temperature that was entered by hand stays when a drawing without one is opened.
    window.apply_settings(Settings(temperature=85.0), window.performance)
    window.load(plain)
    wait()
    assert window.options.temperature == 85 and not errors


def test_conditions_dialog_and_performance_settings(desk, monkeypatch):
    window, wait, errors = desk
    window.demo.click()
    wait()
    window.calc.click()
    wait()
    assert window.report and "소요 0:0" in window.status.text()
    assert window.machine.text() == f"병렬 작업 자동 {cores():,}개"
    monkeypatch.setattr(gpu, "installed", lambda: False)
    dlg, entered = window.settings_dialog()
    count = dlg.findChild(QSpinBox)
    device = next(w for w in dlg.findChildren(QCheckBox) if "GPU" in w.text())
    trial = next(w for w in dlg.findChildren(QPushButton) if w.text() == "GPU 확인")
    assert count.accessibleName() == "병렬 작업 수" and count.text() == "자동"
    assert (count.minimum(), count.maximum()) == (0, cores())
    # Without the GPU packages the choice is not offered.
    assert not device.isEnabled() and not trial.isEnabled()
    assert entered() == (window.options, Performance())
    count.setValue(1)
    options, performance = entered()
    assert performance == Performance(workers=1)
    # Performance settings keep the results, other conditions do not.
    window.apply_settings(options, performance)
    assert window.report and window.machine.text() == "병렬 작업 1개"
    boxes = dlg.findChildren(QDoubleSpinBox)
    boxes[0].setValue(70.0)
    window.apply_settings(*entered())
    assert window.report is None and window.options.temperature == 70 and not window.save.isEnabled()
    dlg.deleteLater()
    # With the packages the choice is offered, and the check runs in a process of its own.
    monkeypatch.setattr(gpu, "installed", lambda: True)
    monkeypatch.setattr(gpu, "examine", lambda: (True, "GPU 분해 확인 · 미지수 14,400개"))
    dlg, entered = window.settings_dialog()
    device = next(w for w in dlg.findChildren(QCheckBox) if "GPU" in w.text())
    trial = next(w for w in dlg.findChildren(QPushButton) if w.text() == "GPU 확인")
    assert device.isEnabled() and trial.isEnabled()
    trial.click()
    assert any(
        w.text() == "GPU 분해 확인 · 미지수 14,400개" for w in dlg.findChildren(type(window.status))
    )
    device.setChecked(True)
    window.apply_settings(*entered())
    assert window.performance == Performance(workers=1, gpu=True)
    assert window.machine.text() == "병렬 작업 1개   ·   GPU 분해 사용"
    dlg.deleteLater()


def test_space_key_with_rows_that_cannot_be_checked(desk):
    window, wait, errors = desk
    window.demo.click()
    wait()
    # No pin of the source is on CLK any more, so that NET can no longer be checked.
    window.src.pins = ("1", "3", "4")
    window.replan()
    window.common.setChecked(False)
    assert window.nets.disabled == {"CLK"} and len(window.nets.rows) == 3
    window.clear()
    window.net_table.selectAll()
    space = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
    window.net_table.keyPressEvent(space)
    assert window.nets.checked == {"DATA", "VDD"}
    window.net_table.keyPressEvent(space)
    assert window.nets.checked == set()


def test_export_to_a_file_that_is_open_elsewhere(tmp_path, monkeypatch):
    report = calculate(scan(DEMO), Port("DUT"), Port("LGA"), MODES[0], ["DATA"])
    target = tmp_path / "열린 파일.xlsx"
    target.write_bytes(b"kept")

    def locked(self, other):
        raise PermissionError(13, "used by another process")

    monkeypatch.setattr(Path, "replace", locked)
    with pytest.raises(ValueError, match="Excel 등에서 열려 있으면 닫고"):
        export(report, target, "mOhm")
    # The earlier file stays, and nothing else is left in the folder.
    assert target.read_bytes() == b"kept" and [f.name for f in tmp_path.iterdir()] == [target.name]
    monkeypatch.undo()
    with pytest.raises(ValueError, match="저장 폴더에 쓸 수 없습니다"):
        export(report, tmp_path / "없는 폴더" / "결과.xlsx", "mOhm")
