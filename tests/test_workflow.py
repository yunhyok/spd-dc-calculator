import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from openpyxl import load_workbook
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDoubleSpinBox,
    QFileDialog,
    QMessageBox,
    QPushButton,
    QSpinBox,
)

import spd_dc.app as application
from spd_dc import __version__, gpu, preferences, runlog, runtime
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
    logs = sorted(runlog.folder().glob("*.log"))
    assert len(logs) == 3
    assert "도면 읽는 중" in logs[0].read_text(encoding="utf-8-sig")
    measured = logs[1].read_text(encoding="utf-8-sig")
    assert (
        "일반 해석" in measured and "[VDD] 메시 시작" in measured and "DCR 계산 완료 · OK 7" in measured
    )
    assert "결과.xlsx" in logs[2].read_text(encoding="utf-8-sig")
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
    wait(lambda: not (window.examiner and window.examiner[0].is_alive()))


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
    window.resize(820, 520)
    window.worker.latest = (40, "NET 2 / 5 · VDD · 메시 완료 · " + "Signal" * 15)
    window.tick()
    QApplication.processEvents()
    assert window.status.wordWrap() and window.statusBar().height() < window.height() / 5
    assert window.status.width() + window.device.width() >= window.width() - 60
    assert window.progress.mapTo(window, window.progress.rect().bottomLeft()).y() < (
        window.status.mapTo(window, window.status.rect().topLeft()).y()
    )
    window.worker.latest = (40, "VDD · 행렬 분해 1/1")
    window.tick()
    assert "행렬 분해" in window.status.text() and "Ctrl+L" in window.status.toolTip()
    # A later report of less does not take the bar back.
    window.update_progress(25.0, "NET 2 / 5   ·   VDD")
    assert window.progress.value() == 400
    moment[0] += 60
    window.tick()
    assert window.remaining.text() == "남은 시간 추정 보류" and not window.arrival.isVisible()
    window.update_progress(99.9, "NET 4 / 5   ·   VDD")
    window.tick()
    assert window.windowTitle().startswith("99 %") and window.arrival.isVisible()
    steps[1].set()
    wait()
    assert not window.status.wordWrap()
    assert seen == ["끝"] and not errors
    for widget in (window.progress, window.elapsed, window.remaining, window.arrival, window.cancel):
        assert not widget.isVisible()
    assert window.windowTitle() == f"SPD DC Calculator   {__version__}"
    assert window.open.isEnabled()


def test_kept_status_filter_does_not_empty_the_table_of_a_new_result(desk):
    window, wait, errors = desk
    window.demo.click()
    wait()
    # As after a restart with the drawing of the last run: the filter comes back with it.
    window.result_filter.setCurrentText("OPEN")
    window.calc.click()
    wait()
    assert len(window.values.rows) == 3 and not window.result_filter.currentIndex()
    assert "OPEN 결과가 없어 상태 필터 해제" in window.status.text()
    # A filter that shows a part of the result stays.
    window.result_filter.setCurrentText("OK")
    window.calc.click()
    wait()
    assert window.result_filter.currentText() == "OK" and len(window.values.rows) == 3
    assert "필터" not in window.status.text() and not errors


def test_stop_button(desk):
    window, wait, errors = desk
    called = []

    def task(worker):
        worker.update(10.0, "작업")
        while True:
            worker.check()
            time.sleep(0.005)

    window.start("작업", task, called.append)
    path = window.worker.log.path
    wait(lambda: window.percent == 10)
    window.cancel.click()
    assert window.status.text() == "진행 중인 단계를 멈추는 중입니다."
    assert not window.cancel.isEnabled()
    wait()
    assert window.status.text().startswith("작업 중지됨   ·   경과 ")
    assert not called and not errors and window.open.isEnabled()
    assert "작업 중지됨" in path.read_text(encoding="utf-8-sig")


def test_failure_of_a_task_is_shown(desk):
    window, wait, errors = desk

    def task(worker):
        raise ValueError("도면을 읽을 수 없습니다.")

    window.start("작업", task, None)
    path = window.worker.log.path
    wait()
    assert errors == ["도면을 읽을 수 없습니다."] and window.status.text() == "작업 실패"
    assert "ValueError: 도면을 읽을 수 없습니다." in path.read_text(encoding="utf-8-sig")


def test_live_log_while_gui_is_not_pumping_events(desk, monkeypatch):
    window, wait, errors = desk
    release = threading.Event()
    entered = threading.Event()
    monkeypatch.setattr(runlog, "HEARTBEAT", 0.05)

    def task(worker):
        worker.update(20.0, "테스트 진행")
        entered.set()
        return release.wait(10)

    window.start("테스트", task, lambda _: None)
    path = window.worker.log.path
    try:
        assert entered.wait(5)
        for _ in range(100):
            content = path.read_text(encoding="utf-8-sig")
            if "진행 확인" in content:
                break
            time.sleep(0.02)
        assert "테스트 진행" in content and "진행 확인" in content
        assert "작업 완료" not in content
        opened = []
        monkeypatch.setattr(application.QDesktopServices, "openUrl", lambda u: opened.append(u) or True)
        item = window.menuBar().actions()[2].menu().actions()[0]
        assert item.shortcut().toString() == "Ctrl+L" and item.isEnabled()
        item.trigger()
        assert Path(opened[0].toLocalFile()) == path.parent == runlog.folder()
    finally:
        release.set()
        wait()
    assert "작업 완료" in path.read_text(encoding="utf-8-sig") and not errors


def test_log_creation_failure_does_not_prevent_measurement(desk):
    window, wait, errors = desk
    runlog.folder().parent.mkdir(parents=True, exist_ok=True)
    runlog.folder().write_text("untouched")
    window.demo.click()
    wait()
    window.calc.click()
    wait()
    assert window.report and not errors and "로그 기록 실패" in window.status.text()
    assert runlog.folder().read_text() == "untouched"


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


def test_temperature_kept_for_a_drawing_is_not_the_default_of_the_others(desk, tmp_path):
    window, _, _ = desk
    text = DEMO.read_text(encoding="utf8")
    hot = tmp_path / "Hot.spd"
    hot.write_text(text.replace(".Package $Demo", ".Temp 60\n.Package $Demo"), encoding="utf8")
    plain = tmp_path / "Plain.spd"
    plain.write_text(text, encoding="utf8")
    window.loaded(scan(hot))
    window.apply_settings(replace(window.options, temperature=85.0), window.performance)
    window.close()
    # Another temperature is entered later, with no drawing open.
    between = Window()
    try:
        assert not between.board and between.options.temperature == 85
        between.apply_settings(replace(between.options, temperature=30.0), between.performance)
    finally:
        between.close()
    again = Window()
    try:
        again.loaded(scan(hot))
        # What was entered in place of the .Temp of this drawing comes back with the drawing,
        assert again.options.temperature == 85 and ".Temp" not in again.status.text()
        again.loaded(scan(plain))
        # and the temperature that was entered last is still the one for every other drawing.
        assert again.options.temperature == 30
    finally:
        again.close()
    assert preferences.read()["temperature"] == 30


WORKS = gpu.Verdict(True, "GPU 분해 확인 · NVIDIA RTX A6000", gpu.READY, "NVIDIA RTX A6000", "1.0.0")
LACKS = gpu.Verdict(
    False, "NVIDIA 연산 라이브러리를 불러올 수 없습니다", gpu.LIBRARY, "NVIDIA RTX A6000"
)
NO_GPU = "GPU 패키지 없음 · CPU로 계산"  # what the status bar says about the GPU of the tests


def test_restart_restores_settings_and_matching_drawing_only(desk, tmp_path):
    window, _, _ = desk
    path = tmp_path / "기판.spd"
    text = DEMO.read_text(encoding="utf8").replace(".Package $Demo", ".Temp 60\n.Package $Demo")
    path.write_text(text, encoding="utf8")
    window.loaded(scan(path))
    conditions = Settings(85, pitch_mm=0.175)
    performance = Performance(workers=1, gpu=False)
    window.apply_settings(conditions, performance)
    window.mode.setCurrentIndex(3)
    window.unit.setCurrentText("Ohm")
    window.src.set_pins(["3", "4"])
    window.dst.set_pins(["B2"])
    window.search.setText("vd")
    window.kind.setCurrentText("PWR")
    window.result_filter.setCurrentText("OK")
    window.common.setChecked(False)
    window.select_visible()
    window.close()

    again = Window()
    try:
        assert again.options == conditions and again.performance == performance
        assert again.mode.currentIndex() == 3 and again.unit.currentText() == "Ohm"
        assert not again.board and not again.report and not again.use_gpu.isChecked()
        again.loaded(scan(path))
        assert again.options == conditions
        assert again.src.value() == Port("DUT", "U1", ("3", "4"))
        assert again.dst.value() == Port("LGA", "J1", ("B2",))
        assert again.search.text() == "vd" and again.kind.currentText() == "PWR"
        assert not again.common.isChecked() and again.nets.checked == {"VDD"}
        assert again.result_filter.currentText() == "OK"
        assert again.counts["VDD"] == 2 and again.calc.isEnabled()
        # Same name but a different drawing. Trust its .Temp, and start with fresh terminals.
        path.write_text(text.replace(".Temp 60", ".Temp 105"), encoding="utf8")
        again.loaded(scan(path))
        assert again.options == replace(conditions, temperature=105)
        assert not again.src.pins and not again.dst.pins and not again.nets.checked
        assert not again.search.text() and not again.kind.currentIndex() and again.common.isChecked()
        assert not again.result_filter.currentIndex()
        again.apply_settings(replace(again.options, pitch_mm=0.2), performance)
        again.loaded(scan(DEMO))
        assert again.options == replace(conditions, pitch_mm=0.2)
    finally:
        again.close()


@pytest.mark.parametrize("ref,combine", [("U2", False), ("", False), ("", True)])
def test_restart_distinguishes_grouped_and_individual_refs(desk, ref, combine):
    window, _, _ = desk
    board = scan(DEMO)
    board.components["DUT"]["U2"] = board.components["DUT"]["U1"]
    window.loaded(board)
    window.src.ref.setCurrentIndex(3 if ref else int(combine))
    window.clear()
    window.close()
    again = Window()
    try:
        again.loaded(board)
        assert again.src.value() == Port("DUT", ref, (), combine)
        assert not again.nets.checked and not again.calc.isEnabled()
    finally:
        again.close()


def test_invalid_saved_settings_cannot_broaden_pin_selection(desk, tmp_path):
    window, _, _ = desk
    path = tmp_path / "test.spd"
    path.write_bytes(DEMO.read_bytes())
    board = scan(path)
    window.loaded(board)
    window.src.set_pins(["3"])
    window.select_visible()
    assert window.nets.checked == {"VDD"}
    window.close()
    saved = preferences.read()["drawing"]
    saved["source"]["pins"] = ["unknown"]
    preferences.write(drawing=saved, mode={}, unit=["Ohm"], pitch_mm=0, temperature="70", offered=True)
    again = Window()
    try:
        again.loaded(board)
        assert again.mode.currentIndex() == 0 and again.unit.currentText() == "mOhm"
        assert again.options == Settings() and not again.src.pins
        assert "복원" not in again.status.text()
        assert not again.nets.checked and not again.calc.isEnabled()
    finally:
        again.close()
    assert preferences.read()["offered"] is True


def test_reload_keeps_live_selection_and_last_closing_window_owns_the_saved_settings(desk, tmp_path):
    window, _, _ = desk
    path = tmp_path / "hot.spd"
    text = DEMO.read_text(encoding="utf8")
    path.write_text(text.replace(".Package $Demo", ".Temp 37.12345\n.Package $Demo"), encoding="utf8")
    window.loaded(scan(path))
    dlg, entered = window.settings_dialog()
    window.apply_settings(*entered())
    dlg.deleteLater()
    assert window.options.temperature == 37.12345
    window.loaded(scan(DEMO))
    assert window.options.temperature == Settings().temperature
    window.loaded(scan(path))
    window.apply_settings(Settings(85, pitch_mm=0.175), window.performance)
    window.src.set_pins(["1"])
    window.select_visible()
    window.loaded(scan(path))
    assert window.nets.checked == {"DATA"} and window.src.pins == ("1",)
    other = Window()
    other.apply_settings(Settings(105), other.performance)
    other.close()
    window.close()
    again = Window()
    try:
        again.loaded(scan(path))
        assert again.options == Settings(85, pitch_mm=0.175)
        assert again.src.pins == ("1",) and again.nets.checked == {"DATA"}
    finally:
        again.close()


def test_conditions_dialog_and_performance_settings(desk, monkeypatch):
    window, wait, errors = desk
    window.demo.click()
    wait()
    window.calc.click()
    wait()
    assert window.report and "소요 0:0" in window.status.text() and "GPU" not in window.status.text()
    assert window.machine.text() == f"병렬 작업 자동 {cores():,}개   ·   {NO_GPU}"
    dlg, entered = window.settings_dialog()
    count = dlg.findChild(QSpinBox)
    device = next(w for w in dlg.findChildren(QCheckBox) if "GPU" in w.text())
    trial = next(w for w in dlg.findChildren(QPushButton) if w.text() == "GPU 확인")
    assert count.accessibleName() == "병렬 작업 수" and count.text() == "자동"
    assert (count.minimum(), count.maximum()) == (0, cores())
    # The GPU is used unless it is turned off, whatever this computer has.
    assert device.isEnabled() and device.isChecked() and trial.isEnabled()
    assert entered() == (window.options, Performance())
    count.setValue(1)
    options, performance = entered()
    assert performance == Performance(workers=1)
    # Performance settings keep the results, other conditions do not.
    window.apply_settings(options, performance)
    assert window.report and window.machine.text() == f"병렬 작업 1개   ·   {NO_GPU}"
    assert preferences.load() == Performance(workers=1)
    boxes = dlg.findChildren(QDoubleSpinBox)
    assert [box.accessibleName() for box in boxes] == ["도체 온도 (°C)", "평면 메시 간격 (mm)"]
    boxes[0].setValue(70.0)
    window.apply_settings(*entered())
    assert window.report is None and window.options.temperature == 70 and not window.save.isEnabled()
    # The check runs in a process of its own, and what it finds is shown everywhere.
    monkeypatch.setattr(gpu, "examine", lambda **given: WORKS)
    trial.click()
    assert any(w.text() == WORKS.text for w in dlg.findChildren(type(window.status)))
    assert window.device.text() == "GPU 준비 · NVIDIA RTX A6000" and gpu.verdict() is WORKS
    device.setChecked(False)
    window.apply_settings(*entered())
    assert window.performance == Performance(workers=1, gpu=False)
    assert window.machine.text() == "병렬 작업 1개   ·   GPU 사용 안 함"
    assert not window.use_gpu.isChecked() and preferences.load() == window.performance
    dlg.deleteLater()


def test_gpu_is_used_unless_the_menu_turns_it_off(desk):
    window, wait, errors = desk
    assert window.performance == Performance() and window.performance.gpu
    menus = window.menuBar().actions()
    assert [menu.text() for menu in menus] == ["파일(&F)", "설정(&S)", "도움말(&H)"]
    choice = menus[1].menu().actions()[0]
    del menus  # The settings actions must outlive the temporary list of top-level actions.
    assert choice is window.use_gpu and choice.text() == "GPU 연산 사용(&G)"
    assert choice.isCheckable() and choice.isChecked()
    choice.trigger()
    assert not window.performance.gpu and not choice.isChecked()
    assert window.device.text() == "GPU 사용 안 함" and window.machine.text().endswith("GPU 사용 안 함")
    # The choice is kept for the next start.
    assert preferences.load() == Performance(gpu=False)
    other = application.Window()
    assert not other.performance.gpu and not other.use_gpu.isChecked()
    other.close()
    choice.trigger()
    assert window.performance.gpu and choice.isChecked() and preferences.load() == Performance()
    assert window.device.text() == NO_GPU and not errors


def test_menus_do_what_the_buttons_do(desk, monkeypatch, tmp_path):
    window, wait, errors = desk
    named = {
        action.text(): action
        for menu in window.menuBar().actions()
        for action in menu.menu().actions()
        if action.text()
    }
    assert list(named) == [
        "SPD 열기(&O)…",
        "예제 열기(&D)",
        "전체 경로 예제 열기",
        "스위치 조합 예제 열기",
        "Excel 저장(&S)…",
        "끝내기(&X)",
        "GPU 연산 사용(&G)",
        "GPU 상태(&T)…",
        "GPU 구성 요소 설치(&I)…",
        "GPU 구성 요소 제거(&R)…",
        "해석 조건 및 성능(&C)…",
        "SPICE 모델 및 스위치(&M)…",
        "연산 로그 폴더 열기(&L)",
        "SPD DC Calculator 정보(&A)",
    ]
    assert named["SPD 열기(&O)…"].shortcut().toString() == "Ctrl+O"
    assert named["Excel 저장(&S)…"].shortcut().toString() == "Ctrl+S"
    named["전체 경로 예제 열기"].trigger()
    wait()
    assert window.nets.checked == {"POGO_PAD → LGA_PAD"}
    window.calc.click()
    wait()
    assert window.report.rows[0].ohm == pytest.approx(0.0667683882565766)
    named["예제 열기(&D)"].trigger()
    wait()
    assert window.board and len(window.nets.checked) == 3
    # While a task runs, the menu starts nothing, as the buttons start nothing.
    offer(monkeypatch)
    window.refresh_settings()
    opened = []
    monkeypatch.setattr(window, "settings_dialog", lambda: opened.append(1) or (FakeDialog(), None))
    held = ("GPU 구성 요소 설치(&I)…", "해석 조건 및 성능(&C)…")
    assert all(named[text].isEnabled() for text in held)
    release = threading.Event()
    window.start("작업", lambda worker: release.wait(30), lambda value: None)
    named["예제 열기(&D)"].trigger()
    # What would change the conditions or the libraries under a task is not offered meanwhile:
    # its results would be shown under conditions they were not measured with.
    assert not any(named[text].isEnabled() for text in (*held, "GPU 구성 요소 제거(&R)…"))
    assert not window.conditions.isEnabled()
    for text in held:
        named[text].trigger()
    window.edit_settings()
    assert opened == [] and window.status.text() == "작업"
    window.install_runtime()
    assert window.status.text() == "진행 중인 작업이 끝난 뒤 설치할 수 있습니다."
    window.remove_runtime()
    assert window.status.text() == "진행 중인 작업이 끝난 뒤 제거할 수 있습니다."
    # The choice of the GPU is read when a task starts, and can be made for the next one.
    assert named["GPU 연산 사용(&G)"].isEnabled()
    release.set()
    wait()
    assert all(named[text].isEnabled() for text in held) and window.conditions.isEnabled()
    shown = []
    monkeypatch.setattr(QMessageBox, "about", lambda *args: shown.append(args[-1]))
    named["SPD DC Calculator 정보(&A)"].trigger()
    assert __version__ in shown[0] and str(preferences.home()) in shown[0] and NO_GPU in shown[0]
    named["해석 조건 및 성능(&C)…"].trigger()
    assert opened == [1]
    named["끝내기(&X)"].trigger()
    assert not window.isVisible() and not errors


class FakeDialog:
    def exec(self):
        return 0

    def deleteLater(self):
        pass


@pytest.mark.parametrize(
    "found, short",
    [
        (WORKS, "GPU 준비 · NVIDIA RTX A6000"),
        (gpu.Verdict(True, "GPU 분해 확인", gpu.READY), "GPU 준비"),
        (LACKS, "GPU 구성 요소 필요"),
        (gpu.Verdict(False, "드라이버를 찾지 못했습니다", gpu.DRIVER), "GPU 없음 · CPU로 계산"),
        (gpu.Verdict(False, "GPU 분해 실패", gpu.BROKEN), "GPU 사용 불가 · CPU로 계산"),
        (gpu.Verdict(False, "GPU 확인 시간 초과"), "GPU 사용 불가 · CPU로 계산"),
        (None, "GPU 확인 중"),
    ],
)
def test_status_bar_tells_about_the_gpu(desk, found, short):
    window, wait, errors = desk
    gpu.settle(found)
    window.refresh_settings()
    assert window.device.text() == short and window.device.isVisible()
    assert window.device.accessibleName() == "GPU 상태"
    assert window.machine.text() == f"병렬 작업 자동 {cores():,}개   ·   {short}"
    if found:
        assert window.device.toolTip() == found.text == window.machine.toolTip()
    gpu.settle(WORKS)


def test_gpu_is_checked_in_the_background(desk, monkeypatch):
    window, wait, errors = desk
    release = threading.Event()
    asked = []

    def examine(timeout=180.0, check=lambda: None):
        asked.append(threading.current_thread() is threading.main_thread())
        while not release.wait(0.01):
            check()
        return WORKS

    monkeypatch.setattr(gpu, "examine", examine)
    gpu.settle(None)
    window.watch_gpu()
    window.watch_gpu()
    wait(lambda: asked)
    # The window stays in use meanwhile, and the check is not made in its thread.
    assert asked == [False] and window.device.text() == "GPU 확인 중" and window.open.isEnabled()
    release.set()
    wait(lambda: window.examiner is None)
    assert window.device.text() == "GPU 준비 · NVIDIA RTX A6000" and gpu.verdict() is WORKS
    # What was found is kept for the session, and asking again asks again.
    window.watch_gpu()
    assert window.examiner is None and len(asked) == 1
    window.watch_gpu(again=True)
    wait(lambda: window.examiner is None)
    assert len(asked) == 2
    # Turned off, the GPU is not looked for, and turning it on looks for it.
    gpu.settle(None)
    window.use_gpu.trigger()
    assert window.examiner is None and window.device.text() == "GPU 사용 안 함" and len(asked) == 2
    window.use_gpu.trigger()
    wait(lambda: window.examiner is None)
    assert len(asked) == 3 and window.device.text() == "GPU 준비 · NVIDIA RTX A6000" and not errors


def test_closing_the_window_gives_up_the_check(desk, monkeypatch):
    window, wait, errors = desk
    state = []

    def examine(timeout=180.0, check=lambda: None):
        state.append("asked")
        try:
            while True:
                check()
                time.sleep(0.01)
        finally:
            state.append("given up")

    monkeypatch.setattr(gpu, "examine", examine)
    gpu.settle(None)
    window.watch_gpu()
    wait(lambda: state)
    thread = window.examiner[0]
    assert window.close()
    thread.join(10)
    assert state == ["asked", "given up"] and not thread.is_alive() and gpu.verdict() is None


def test_first_calculation_of_a_session_waits_for_the_check(desk, monkeypatch):
    window, wait, errors = desk
    window.demo.click()
    wait()
    seen = []
    monkeypatch.setattr(gpu, "check", lambda **given: seen.append(sorted(given)) or WORKS)
    monkeypatch.setattr(application, "calculate", fake_report(window, seen))
    window.calc.click()
    wait()
    assert seen[0] == window.performance and "GPU 연산 2 NET" in window.status.text()


def fake_report(window, seen):
    def calculated(*args, performance=None, **given):
        seen.append(performance)
        report = calculate(*args, performance=Performance(workers=1, gpu=False))
        return replace(report, gpu=2)

    return calculated


def offer(monkeypatch):
    """Take this system for one that the libraries can be fetched for."""
    monkeypatch.setattr(runtime, "SYSTEM", "win32")
    assert runtime.offered() and not runtime.installed()


def test_libraries_of_nvidia_are_offered_once(desk, monkeypatch):
    window, wait, errors = desk
    asked = []
    monkeypatch.setattr(application, "ask_install", lambda parent, found=None: asked.append(found))
    monkeypatch.setattr(gpu, "examine", lambda **given: LACKS)
    # Where the libraries cannot be fetched, nothing is offered.
    gpu.settle(None)
    window.watch_gpu()
    wait(lambda: window.examiner is None)
    assert not asked and window.device.text() == "GPU 구성 요소 필요"
    assert not window.fetch.isEnabled() and not window.drop.isEnabled()
    offer(monkeypatch)
    window.watch_gpu(again=True)
    wait(lambda: window.examiner is None)
    assert asked == [LACKS] and preferences.read()["offered"] is True
    assert window.fetch.isEnabled() and window.fetch.text() == "GPU 구성 요소 설치(&I)…"
    # The answer was no, and the question does not come back by itself.
    window.watch_gpu(again=True)
    wait(lambda: window.examiner is None)
    other = application.Window()
    other.watch_gpu(again=True)
    wait(lambda: other.examiner is None)
    other.close()
    assert asked == [LACKS] and window.worker is None and not errors
    # From the menu it is asked whenever it is chosen.
    window.fetch.trigger()
    assert asked == [LACKS, LACKS]


def test_libraries_are_not_offered_without_a_gpu(desk, monkeypatch):
    window, wait, errors = desk
    offer(monkeypatch)
    asked = []
    monkeypatch.setattr(application, "ask_install", lambda parent, found=None: asked.append(found))
    for found in (gpu.Verdict(False, "드라이버 없음", gpu.DRIVER), WORKS, gpu.Verdict(False, "실패")):
        monkeypatch.setattr(gpu, "examine", lambda found=found, **given: found)
        window.watch_gpu(again=True)
        wait(lambda: window.examiner is None)
    # Nor while the GPU is turned off, or while something else is going on.
    monkeypatch.setattr(gpu, "examine", lambda **given: LACKS)
    window.use_gpu.trigger()
    window.watch_gpu(again=True)
    wait(lambda: window.examiner is None)
    window.use_gpu.trigger()
    wait(lambda: window.examiner is None)
    release = threading.Event()
    window.start("작업", lambda worker: release.wait(30), lambda value: None)
    window.watch_gpu(again=True)
    wait(lambda: window.examiner is None)
    release.set()
    wait()
    assert not asked and "offered" not in preferences.read()


def test_question_before_the_libraries_are_fetched(desk, monkeypatch):
    window, wait, errors = desk
    offer(monkeypatch)
    shown = []

    def exec(box):
        shown.append((box.text(), box.informativeText(), box.detailedText()))
        wanted = ("내려받아 설치", "받아 둔 파일로 설치…", "나중에")[len(shown) - 1]
        next(b for b in box.buttons() if b.text() == wanted).click()

    monkeypatch.setattr(QMessageBox, "exec", exec)
    assert application.ask_install(window, LACKS) == "fetch"
    assert application.ask_install(window) == "files"
    assert application.ask_install(window) is None
    text, more, details = shown[0]
    assert text.startswith("이 컴퓨터에서 NVIDIA RTX A6000을(를) 찾았습니다.")
    assert not shown[1][0].startswith("이 컴퓨터에서")
    # What is fetched, from where, how large it is, where it goes and whose terms apply.
    assert "내려받기 848 MB" in more and "설치 후 1.17 GB" in more and str(runtime.folder()) in more
    assert "files.pythonhosted.org" in more and "NVIDIA의 라이선스 조건" in more
    for wheel in runtime.wheels():
        assert wheel.title in more and wheel.terms in more
        assert wheel.url in details and wheel.sha256 in details


def test_libraries_are_installed_with_the_progress_in_the_status_bar(desk, monkeypatch, tmp_path):
    window, wait, errors = desk
    offer(monkeypatch)
    answers = ["fetch"]
    monkeypatch.setattr(application, "ask_install", lambda parent, found=None: answers.pop(0))
    monkeypatch.setattr(gpu, "examine", lambda **given: WORKS)
    steps = [threading.Event(), threading.Event()]
    calls = []

    def install(report, check, source=None):
        calls.append(source)
        steps[0].wait(30)
        report(0.25, "GPU 구성 요소 1 / 3   ·   cuBLAS 12.9.2.10")
        steps[1].wait(30)
        check()
        return tmp_path / "gpu"

    monkeypatch.setattr(runtime, "install", install)
    gpu.settle(LACKS)
    window.refresh_settings()
    window.fetch.trigger()
    assert window.worker and window.progress.isVisible() and window.cancel.isVisible()
    steps[0].set()
    wait(lambda: window.percent == 25)
    assert window.status.text() == "GPU 구성 요소 1 / 3   ·   cuBLAS 12.9.2.10"
    steps[1].set()
    wait()
    # Once the libraries are there, the GPU is checked again.
    wait(lambda: window.examiner is None)
    assert calls == [None] and window.status.text().startswith("GPU 구성 요소 설치 완료")
    assert window.device.text() == "GPU 준비 · NVIDIA RTX A6000" and gpu.verdict() is WORKS
    # From files that were fetched elsewhere, for a computer without a connection.
    answers += ["files", "files", None]
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(tmp_path / "받은 파일"))
    window.fetch.trigger()
    wait()
    assert calls == [None, tmp_path / "받은 파일"]
    wait(lambda: window.examiner is None)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: "")
    window.fetch.trigger()
    window.fetch.trigger()
    assert window.worker is None and len(calls) == 2 and not answers and not errors

    def failing(report, check, source=None):
        raise RuntimeError("내려받기 실패 · 연결이 끊겼습니다")

    monkeypatch.setattr(runtime, "install", failing)
    answers.append("fetch")
    window.fetch.trigger()
    wait()
    assert errors == ["내려받기 실패 · 연결이 끊겼습니다"] and window.status.text() == "작업 실패"


def test_installation_can_be_stopped(desk, monkeypatch):
    window, wait, errors = desk
    offer(monkeypatch)
    monkeypatch.setattr(application, "ask_install", lambda parent, found=None: "fetch")

    def install(report, check, source=None):
        report(0.125, "GPU 구성 요소 1 / 3")
        while True:
            check()
            time.sleep(0.005)

    monkeypatch.setattr(runtime, "install", install)
    window.refresh_settings()
    assert window.fetch.isEnabled()
    window.fetch.trigger()
    wait(lambda: window.percent == 12.5)
    window.cancel.click()
    wait()
    assert window.status.text().startswith("작업 중지됨") and not errors and window.examiner is None


def test_libraries_are_removed_from_the_menu(desk, monkeypatch):
    window, wait, errors = desk
    offer(monkeypatch)
    folder = runtime.folder()
    folder.mkdir(parents=True)
    (folder / "cudss64_1.dll").write_bytes(b"library")
    window.refresh_settings()
    assert window.drop.isEnabled() and runtime.present()
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: asked.append(args[-1]) or answers.pop(0))
    monkeypatch.setattr(gpu, "examine", lambda **given: LACKS)
    monkeypatch.setattr(application, "ask_install", lambda parent, found=None: None)
    window.drop.trigger()
    assert folder.exists() and str(folder.parent) in asked[0]
    window.drop.trigger()
    wait(lambda: window.examiner is None)
    assert not runtime.present() and window.status.text() == "GPU 구성 요소를 제거했습니다."
    assert not window.drop.isEnabled() and window.device.text() == "GPU 구성 요소 필요"

    def busy():
        raise RuntimeError(runtime.BUSY)

    monkeypatch.setattr(runtime, "remove", busy)
    answers.append(QMessageBox.StandardButton.Yes)
    window.remove_runtime()
    assert errors == [runtime.BUSY]


def carried(monkeypatch, tmp_path):
    """Take this application for one that came with the libraries, in the folder of the program."""
    wheel = runtime.Wheel(
        "cuDSS 1.0",
        "Terms",
        "nvidia_cudss_cu12-1.0-py3-none-win_amd64.whl",
        "aa/bb/cc",
        "0" * 64,
        10,
        (("nvidia/cu12/bin/cudss64_1.dll", 7),),
        "LICENSE.txt",
    )
    monkeypatch.setattr(runtime, "SYSTEM", "win32")
    monkeypatch.setitem(runtime.WHEELS, "win32", (wheel,))
    base = tmp_path / "Program Files" / "SPD DC Calculator" / "_internal"
    monkeypatch.setattr(runtime, "_program", lambda: str(base))
    where = runtime.shipped()
    where.mkdir(parents=True)
    (where / "cudss64_1.dll").write_bytes(b"library")
    manifest = {"set": runtime.SET, "wheels": [wheel.name], "files": {"cudss64_1.dll": 7}}
    (where / runtime.MANIFEST).write_text(json.dumps(manifest), encoding="utf8")
    assert runtime.bundled() and runtime.installed() and runtime.folder() == where
    return where


def test_application_that_came_with_the_libraries_offers_none(desk, monkeypatch, tmp_path):
    window, wait, errors = desk
    where = carried(monkeypatch, tmp_path)
    asked = []
    monkeypatch.setattr(application, "ask_install", lambda parent, found=None: asked.append(found))
    # Libraries that cannot be loaded are not a reason to fetch others: nothing is asked.
    monkeypatch.setattr(gpu, "examine", lambda **given: LACKS)
    window.watch_gpu(again=True)
    wait(lambda: window.examiner is None)
    assert not asked and "offered" not in preferences.read()
    assert window.device.text() == "GPU 구성 요소 오류 · CPU로 계산"
    # The menu has nothing to install and, with nothing fetched before, nothing to remove.
    assert not window.fetch.isVisible() and not window.drop.isVisible()
    told = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: told.append(args[-1]))
    window.install_runtime()
    assert not asked and window.worker is None
    assert told == [f"GPU 구성 요소는 이 프로그램에 들어 있습니다.\n{where}"]
    # The dialog and the information tell where they are.
    monkeypatch.setattr(gpu, "examine", lambda **given: WORKS)
    window.watch_gpu(again=True)
    wait(lambda: window.examiner is None)
    dlg = window.gpu_panel()
    named = {w.text(): w for w in dlg.findChildren(QPushButton)}
    texts = [w.text() for w in dlg.findChildren(type(window.status))]
    assert texts[1] == f"NVIDIA 구성 요소 포함됨 (프로그램과 함께 설치)   ·   {where}"
    assert named["구성 요소 설치…"].isHidden() and named["내려받은 구성 요소 제거…"].isHidden()
    assert not named["성능 비교…"].isHidden() and named["성능 비교…"].isEnabled()
    dlg.reject()
    shown = []
    monkeypatch.setattr(QMessageBox, "about", lambda *args: shown.append(args[-1]))
    window.about()
    assert f"설정 폴더   ·   {preferences.home()}" in shown[0]
    assert f"GPU 구성 요소   ·   {where}" in shown[0] and not errors


def test_what_a_version_before_fetched_is_removed_from_the_menu(desk, monkeypatch, tmp_path):
    window, wait, errors = desk
    where = carried(monkeypatch, tmp_path)
    gpu.settle(WORKS)
    kept = runtime.fetched()
    kept.mkdir(parents=True)
    (kept / "cudss64_1.dll").write_bytes(b"what version 0.3.0 fetched")
    window.refresh_settings()
    assert not window.fetch.isVisible() and window.drop.isVisible() and window.drop.isEnabled()
    assert window.drop.text() == "내려받은 GPU 구성 요소 제거(&R)…"
    dlg = window.gpu_panel()
    named = {w.text(): w for w in dlg.findChildren(QPushButton)}
    assert not named["내려받은 구성 요소 제거…"].isHidden() and named["구성 요소 설치…"].isHidden()
    dlg.reject()
    asked = []
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    monkeypatch.setattr(QMessageBox, "question", lambda *args: asked.append(args[-1]) or answers.pop(0))
    examined = []
    monkeypatch.setattr(gpu, "examine", lambda **given: examined.append(1) or WORKS)
    window.drop.trigger()
    # The question names the folder of the user, and tells that the GPU stays in use.
    assert kept.exists() and str(kept.parent) in asked[0] and str(where) not in asked[0]
    assert "GPU 연산은 그대로" in asked[0]
    window.drop.trigger()
    assert not kept.parent.exists() and not runtime.present()
    assert window.status.text() == "내려받은 GPU 구성 요소를 제거했습니다."
    # The libraries of the program are where they were, and nothing is checked again for it.
    assert runtime.bundled() and window.examiner is None and not examined
    assert window.device.text() == "GPU 준비 · NVIDIA RTX A6000"
    assert not window.drop.isVisible() and not errors


def test_dialog_about_the_gpu(desk, monkeypatch):
    window, wait, errors = desk
    gpu.settle(WORKS)
    dlg = window.gpu_panel()
    use = dlg.findChild(QCheckBox)
    named = {w.text(): w for w in dlg.findChildren(QPushButton)}
    assert list(named) == ["다시 확인", "성능 비교…", "구성 요소 설치…", "구성 요소 제거…", "닫기"]
    texts = [w.text() for w in dlg.findChildren(type(window.status))]
    assert use.text() == "GPU 연산 사용" and use.isChecked()
    assert texts[0] == f"GPU 준비 · NVIDIA RTX A6000\n{WORKS.text}"
    assert texts[1].endswith(gpu.INSTALL) or "설치되어 있지 않습니다" in texts[1]
    assert f"{gpu.MINIMUM:,}" in texts[2]
    assert not named["구성 요소 제거…"].isEnabled() and named["성능 비교…"].isEnabled()
    # The choice in the dialog is the one of the menu.
    use.setChecked(False)
    assert not window.performance.gpu and not window.use_gpu.isChecked()
    window.use_gpu.trigger()
    wait(lambda: use.isChecked(), 5)
    asked = []
    monkeypatch.setattr(gpu, "examine", lambda **given: asked.append(1) or LACKS)
    named["다시 확인"].click()
    wait(lambda: window.examiner is None)
    wait(lambda: dlg.findChildren(type(window.status))[0].text().startswith("GPU 구성 요소 필요"), 5)
    # Only a GPU that works is compared with the CPU.
    assert asked == [1] and not named["성능 비교…"].isEnabled()
    dlg.reject()


def test_closed_dialog_about_the_gpu_asks_nothing_more(desk, monkeypatch):
    window, wait, errors = desk
    dlg = window.gpu_panel()
    timer = dlg.findChild(QTimer)
    asked = []
    timer.timeout.connect(lambda: asked.append(1))
    dlg.show()
    # An open dialog follows what happens to the libraries and to the check.
    wait(lambda: len(asked) >= 2, 10)
    for close in (dlg.accept, dlg.reject):
        assert timer.isActive()
        close()
        # A closed one is only hidden until it is deleted, and once went on looking at the disk.
        assert not timer.isActive() and not dlg.isVisible()
        timer.start()
        dlg.show()
    dlg.reject()


def test_check_under_way_when_the_libraries_arrive_is_made_again(desk, monkeypatch, tmp_path):
    window, wait, errors = desk
    offer(monkeypatch)
    monkeypatch.setattr(application, "ask_install", lambda parent, found=None: "fetch")
    preferences.write(offered=True)
    arrived, release = threading.Event(), threading.Event()
    answers = [LACKS, WORKS]

    def examine(timeout=180.0, check=lambda: None):
        found = answers.pop(0)
        # The first check started before the libraries were there, and ends after they arrived.
        while found is LACKS and not release.wait(0.01):
            check()
        return found

    monkeypatch.setattr(gpu, "examine", examine)
    monkeypatch.setattr(runtime, "install", lambda *given: arrived.wait(30) and tmp_path / "gpu")
    gpu.settle(LACKS)
    window.refresh_settings()
    window.fetch.trigger()
    assert window.worker
    window.watch_gpu(again=True)
    wait(lambda: answers == [WORKS])
    arrived.set()
    wait()
    assert window.status.text().startswith("GPU 구성 요소 설치 완료") and window.examiner
    release.set()
    wait(lambda: window.examiner is None and not answers)
    # What the earlier check found is not what the status bar ends with.
    assert gpu.verdict() is WORKS and window.device.text() == "GPU 준비 · NVIDIA RTX A6000"
    assert not errors


def test_cpu_and_gpu_are_compared_from_the_dialog(desk, monkeypatch):
    window, wait, errors = desk
    gpu.settle(WORKS)
    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: shown.append(args[1:]))
    release = threading.Event()

    def compare(report, check):
        report(0.5, "GPU 성능 비교   ·   미지수 250,000개   ·   GPU")
        release.wait(30)
        check()
        return 2.5, [(250_000, 3.0, 1.5), (1_000_000, 4.0, 16.0)]

    monkeypatch.setattr(gpu, "compare", compare)
    dlg = window.gpu_panel()
    dlg.show()
    next(w for w in dlg.findChildren(QPushButton) if w.text() == "성능 비교…").click()
    assert not dlg.isVisible() and window.worker and window.cancel.isVisible()
    wait(lambda: window.percent == 50)
    assert window.status.text() == "GPU 성능 비교   ·   미지수 250,000개   ·   GPU"
    # Nothing else is started beside it.
    window.compare_gpu()
    window.install_runtime()
    release.set()
    wait()
    title, text = shown[0]
    assert title == "GPU 성능 비교" and len(shown) == 1
    assert "미지수 250,000개   ·   CPU 3.0초   ·   GPU 1.5초   ·   GPU가 2.0배 빠름\n" in text
    assert "미지수 1,000,000개   ·   CPU 4.0초   ·   GPU 16.0초   ·   GPU가 4.0배 느림\n" in text
    assert "GPU 첫 사용 준비 2.5초" in text and "'GPU 연산 사용'" in text
    assert "반복 풀이는 이 비교에서 제외" in text
    assert window.status.text().startswith("GPU 성능 비교   ·   미지수 1,000,000개")

    def failing(report, check):
        raise RuntimeError("GPU 성능 비교 실패 · 시간 초과")

    monkeypatch.setattr(gpu, "compare", failing)
    window.compare_gpu()
    wait()
    assert errors == ["GPU 성능 비교 실패 · 시간 초과"] and len(shown) == 1
    dlg.reject()


def test_nothing_is_installed_or_removed_while_the_gpu_is_checked(desk, monkeypatch):
    window, wait, errors = desk
    offer(monkeypatch)
    release = threading.Event()

    def examine(timeout=180.0, check=lambda: None):
        while not release.wait(0.01):
            check()
        return LACKS

    monkeypatch.setattr(gpu, "examine", examine)
    asked = []
    monkeypatch.setattr(application, "ask_install", lambda parent, found=None: asked.append(found))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: asked.append(args[-1]))
    preferences.write(offered=True)
    window.watch_gpu(again=True)
    # The process that checks may hold the libraries, which then can neither go nor be replaced.
    window.install_runtime()
    assert window.status.text() == "진행 중인 작업이 끝난 뒤 설치할 수 있습니다."
    window.remove_runtime()
    assert window.status.text() == "진행 중인 작업이 끝난 뒤 제거할 수 있습니다."
    window.compare_gpu()
    assert window.status.text() == "진행 중인 작업이 끝난 뒤 비교할 수 있습니다."
    dlg = window.gpu_panel()
    named = {w.text(): w for w in dlg.findChildren(QPushButton)}
    assert not any(named[name].isEnabled() for name in ("다시 확인", "성능 비교…", "구성 요소 설치…"))
    release.set()
    wait(lambda: window.examiner is None)
    assert not asked and window.worker is None
    wait(lambda: named["구성 요소 설치…"].isEnabled(), 5)
    window.install_runtime()
    assert asked == [LACKS]
    dlg.reject()


def test_check_that_fails_in_an_unforeseen_way(desk, monkeypatch):
    window, wait, errors = desk

    def examine(timeout=180.0, check=lambda: None):
        raise ZeroDivisionError("division by zero")

    monkeypatch.setattr(gpu, "examine", examine)
    gpu.settle(None)
    window.watch_gpu()
    wait(lambda: window.examiner is None)
    # The status bar does not go on saying that the check is under way.
    assert window.device.text() == "GPU 사용 불가 · CPU로 계산"
    assert window.device.toolTip() == "GPU 확인 실패 · ZeroDivisionError: division by zero"


def test_status_bar_follows_a_check_that_a_calculation_makes(desk, monkeypatch):
    window, wait, errors = desk
    window.demo.click()
    wait()
    gpu.settle(None)
    window.refresh_settings()
    assert window.device.text() == "GPU 확인 중"
    release = threading.Event()

    def calculated(*args, performance=None, **given):
        gpu.settle(WORKS)
        release.wait(30)
        return calculate(*args, performance=Performance(workers=1, gpu=False))

    monkeypatch.setattr(application, "calculate", calculated)
    window.calc.click()
    wait(lambda: window.device.text() == "GPU 준비 · NVIDIA RTX A6000", 10)
    assert window.worker and window.machine.text().endswith("GPU 준비 · NVIDIA RTX A6000")
    release.set()
    wait()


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
