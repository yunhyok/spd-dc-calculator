"""Desktop UI for SPD DC Calculator."""

import multiprocessing
import sys
import threading
import time
import traceback
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path

from PySide6.QtCore import QEventLoop, QSignalBlocker, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from spd_dc import __version__, gpu, preferences, profiles, runlog, runtime
from spd_dc.export import UNITS, analysis_summary, export
from spd_dc.measure import MODES, calculate, plan
from spd_dc.model import ANALYSIS_MODES, DEFAULT_PITCH, Settings
from spd_dc.progress import Pace, about, arrival, clock
from spd_dc.resources import GIB, Performance, cores, limits, memory
from spd_dc.route import mm
from spd_dc.spd import scan
from spd_dc.theme import ICON, apply_theme
from spd_dc.views import FinishDialog, Grid, Rows, Terminal, label, panel, row

DEMO = Path(__file__).resolve().with_name("Demo.spd")
FULL_DEMO = DEMO.with_name("FullPath.spd")
TITLE = "SPD DC Calculator"
PITCH_RANGE = (0.001, 10)
CONDITIONS = (
    ("temperature", "도체 온도 (°C)", -273, 1999),
    ("pitch_mm", "평면 메시 간격 (mm)", *PITCH_RANGE),
)


# Of the window on a screen that has the room: the terminals of several components fit beside
# the resistance, the length and the whole of a NET's name without a scroll bar.
SIZE = 1374, 785


class Cancelled(Exception):
    pass


class Worker(QThread):
    progress = Signal(float, str)  # percent of the task that is done, and what it is doing

    def __init__(self, task, title):
        super().__init__()
        self.task = task
        self.log = runlog.RunLog(title)
        self.next_log = 0.0
        self.last = 0.0
        self.latest = None
        self.value = None
        self.error = ""
        self.halt = threading.Event()

    def check(self):
        # The helper threads of a calculation ask as well.
        if self.halt.is_set():
            raise Cancelled()

    def update(self, value, text):
        self.check()
        self.latest = (value, text)
        now = time.monotonic()
        if now - self.last > 0.08 or value >= 100:
            self.last = now
            if now >= self.next_log or value >= 100:
                self.next_log = now + 2.0
                self.log(f"진행 {value:.2f}% · {text}")
            self.progress.emit(value, text)

    def run(self):
        with self.log:
            try:
                self.value = self.task(self)
            except Cancelled:
                self.log("작업 중지됨")
            except Exception as err:
                self.error = str(err) or type(err).__name__
                self.log(f"작업 실패 · {traceback.format_exc()}")
            else:
                self.log("작업 완료" if self.value is not None else "작업 중지됨")


def button(text, on_click, primary=False):
    widget = QPushButton(text)
    if primary:
        widget.setObjectName("primary")
    widget.clicked.connect(on_click)
    return widget


def analysis_choice(current):
    combo = QComboBox()
    combo.setAccessibleName("해석 방식")
    for key, title in ANALYSIS_MODES.items():
        combo.addItem(title, key)
    combo.setCurrentIndex(combo.findData(current))
    combo.setToolTip(
        "일반 해석은 4단자 구간을 평면으로, 정밀 해석은 두께 방향까지 계산합니다.\n"
        "해석 방식별로 마지막 메시 간격을 사용합니다. 해석 조건에서 조정할 수 있습니다."
    )
    return combo


def ask_install(parent, found=None):
    """Ask before the libraries of NVIDIA are fetched. Returns "fetch", "files" or None."""
    download, unpacked = runtime.sizes()
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle("GPU 구성 요소 설치")
    lead = f"이 컴퓨터에서 {found.device}을(를) 찾았습니다.\n" if found and found.device else ""
    box.setText(
        lead + "GPU 연산에는 NVIDIA의 연산 라이브러리(cuDSS, cuBLAS, NVRTC)가 필요합니다. "
        "지금 내려받아 설치할까요?"
    )
    box.setInformativeText(
        f"내려받기 {download / 1e6:,.0f} MB   ·   설치 후 {unpacked / 1e9:.2f} GB\n"
        "NVIDIA가 PyPI(files.pythonhosted.org)에 게시한 파일을 받아 해시를 확인한 뒤 "
        f"사용자 폴더에 풉니다.\n{runtime.fetched()}\n\n"
        "이 라이브러리는 이 프로그램의 일부가 아니며 NVIDIA의 라이선스 조건을 따릅니다. "
        "설치하면 그 조건에 동의하는 것으로 봅니다. 라이선스 전문은 설치 폴더의 licenses에 "
        "함께 저장됩니다.\n"
        + "\n".join(f"·  {wheel.title}   —   {wheel.terms}" for wheel in runtime.wheels())
    )
    box.setDetailedText(
        "인터넷에 연결되지 않은 컴퓨터에서는 아래 파일을 다른 곳에서 받아 한 폴더에 두고 "
        "'받아 둔 파일로 설치'를 선택하세요.\n\n"
        + "\n\n".join(f"{wheel.url}\nSHA-256 {wheel.sha256}" for wheel in runtime.wheels())
    )
    fetch = box.addButton("내려받아 설치", QMessageBox.ButtonRole.AcceptRole)
    files = box.addButton("받아 둔 파일로 설치…", QMessageBox.ButtonRole.ActionRole)
    box.addButton("나중에", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(fetch)
    box.exec()
    return {fetch: "fetch", files: "files"}.get(box.clickedButton())


class ResultRows:
    """Format just the visible viewport, including million-row measurements."""

    def __init__(self, rows, scale, devices=None, cases=None):
        self.rows, self.scale = rows, scale
        self.devices = devices
        self.cases = cases

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, index):
        r = self.rows[index]
        detail = mm(r.length.total) if r.length is not None else "–"
        if self.cases:
            detail = self.cases[r.net].condition or "–"
        elif self.devices:
            detail = self.devices[r.net][0].get("parts", "–")
        return (
            self.cases[r.net].label if self.cases else r.net,
            r.ohm * self.scale if r.ohm is not None else "–",
            detail,
            round(r.impedance.ohm, 2) if r.impedance is not None else "–",
            r.status,
            r.src,
            r.src_pin,
            r.dst,
            r.dst_pin,
        )


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.board = self.report = self.worker = self.pace = None
        self.library = None
        self.switch_demo = False
        kept = preferences.read()
        analysis = kept.get("analysis")
        if not isinstance(analysis, str) or analysis not in ANALYSIS_MODES:
            analysis = "standard"
        # v0.4.1 saved one pitch. Keep it as the standard pitch, including custom values.
        self.pitches = DEFAULT_PITCH.copy()
        saved = kept.get("analysis_pitches")
        if isinstance(saved, dict):
            for key, value in saved.items():
                if (
                    key in self.pitches
                    and type(value) in (int, float)
                    and PITCH_RANGE[0] <= value <= PITCH_RANGE[1]
                ):
                    self.pitches[key] = value
        conditions = {
            key: kept[key]
            for key, _, lo, hi in CONDITIONS
            if type(kept.get(key)) in (int, float) and lo <= kept[key] <= hi
        }
        conditions.setdefault("pitch_mm", self.pitches[analysis])
        self.options = Settings(
            analysis=analysis, adaptive=kept.get("adaptive") is not False, **conditions
        )
        self.pitches[analysis] = self.options.pitch_mm
        self.user_temperature = self.options.temperature
        self.performance = preferences.load()
        self.examiner = None  # the thread that checks the GPU, and the event that stops it
        self.again = False  # whether the GPU is checked once more after the check under way
        self.closing = False
        self.percent = 0.0
        self.nets = Rows(["NET", "유형", "입력 핀", "출력 핀", "결과 수", "평면", "SPD"], True)
        self.values = Rows(
            ["NET", "DCR (mOhm)", "길이 (mm)", "Z0 (Ω)", "상태", "입력", "핀 (+)", "출력", "핀 (-)"],
            note_key=lambda i: self.values.rows.rows[i].net,
        )
        self.net_rows = []
        self.counts = {}
        self.setWindowTitle(f"{TITLE}   {__version__}")
        self.setAcceptDrops(True)
        screen = QApplication.primaryScreen().availableGeometry()
        self.resize(min(SIZE[0], screen.width() - 48), min(SIZE[1], screen.height() - 86))
        self.setMinimumSize(790, 480)
        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setSpacing(10)
        layout.setContentsMargins(14, 12, 14, 12)
        head = panel()
        bar = QHBoxLayout(head)
        logo = QLabel()
        logo.setPixmap(QIcon(str(ICON)).pixmap(40, 40))
        bar.addWidget(logo)
        texts = QVBoxLayout()
        texts.setSpacing(1)
        self.file = label("SPD DC Calculator", "heading")
        self.info = label("PowerSI / PowerDC 텍스트 도면을 열거나 이곳에 끌어 놓으세요.")
        self.info.setWordWrap(True)
        for w in (self.file, self.info):
            w.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            texts.addWidget(w)
        bar.addLayout(texts, 1)
        self.demo = button("예제 열기", lambda: self.load(DEMO))
        self.open = button("SPD 열기…", self.browse, True)
        bar.addWidget(self.demo)
        bar.addWidget(self.open)
        layout.addWidget(head)
        self.split = QSplitter()
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(10)
        self.split.addWidget(self.left_panel())
        self.split.addWidget(self.workspace())
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([338, 840])
        layout.addWidget(self.split, 1)
        self.cancel = button("중지", self.stop)
        self.cancel.hide()
        self.save = button("Excel 저장…", self.save_dialog)
        self.calc = button("DCR 계산", self.run_calculation, True)
        self.save.setMinimumWidth(126)
        self.calc.setMinimumWidth(138)
        self.analysis = analysis_choice(self.options.analysis)
        self.analysis.currentIndexChanged.connect(self.change_analysis)
        title = label("해석 방식(&A)")
        title.setBuddy(self.analysis)
        self.conditions = button("", self.edit_settings)
        actions = row(title, self.analysis, self.conditions, None, self.cancel, self.save, self.calc)
        actions.setSpacing(6)
        layout.addLayout(actions)
        # Give the current NET and stage room even with the ETA and GPU chip visible.
        self.status = label("시작하려면 예제 열기 또는 SPD 열기   ·   Ctrl+O")
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.progress = QProgressBar()
        self.progress.setAccessibleName("전체 진행률")
        self.progress.setFixedHeight(18)
        self.elapsed, self.remaining, self.arrival = label(""), label(""), label("")
        meters = (self.progress, self.elapsed, self.remaining, self.arrival)
        layout.addLayout(row(*meters))
        bar = self.statusBar()
        bar.setMaximumHeight(2 * self.status.fontMetrics().lineSpacing() + 12)
        bar.addWidget(self.status, 1)
        for widget in meters:
            widget.hide()
        # What is known about the GPU stays at the end of the status bar.
        self.device = QToolButton()
        self.device.setObjectName("chip")
        self.device.setAccessibleName("GPU 상태")
        self.device.clicked.connect(self.gpu_dialog)
        bar.addPermanentWidget(self.device)
        self.clock = QTimer(self)
        self.clock.setInterval(500)
        self.clock.timeout.connect(self.tick)
        self.watch = QTimer(self)
        self.watch.setInterval(150)
        self.watch.timeout.connect(self.gpu_watched)
        self.split.setEnabled(False)
        self.save.setEnabled(False)
        self.calc.setEnabled(False)
        self.nets.changed.connect(self.summary)
        self.menus()
        for combo, key in ((self.mode, "mode"), (self.unit, "unit")):
            if isinstance(kept.get(key), str):
                combo.setCurrentText(kept[key])
        QShortcut(QKeySequence.StandardKey.Find, self, activated=self.focus_search)
        self.refresh_settings()
        QTimer.singleShot(0, self.watch_gpu)

    def menus(self):
        bar = self.menuBar()

        def submenu(title):
            # PySide 6.11 can invalidate the actions of addMenu(title) after menuBar().actions() expires.
            menu = QMenu(title, bar)
            bar.addMenu(menu)
            return menu

        def item(menu, text, call, shortcut=None):
            action = menu.addAction(text)
            if shortcut is not None:
                action.setShortcut(shortcut)
            action.triggered.connect(lambda checked=False: call())
            return action

        menu = submenu("파일(&F)")
        item(menu, "SPD 열기(&O)…", self.open.click, QKeySequence.StandardKey.Open)
        item(menu, "예제 열기(&D)", self.demo.click)
        item(menu, "전체 경로 예제 열기", lambda: self.load(FULL_DEMO))
        item(menu, "스위치 조합 예제 열기", self.load_switches)
        menu.addSeparator()
        item(menu, "Excel 저장(&S)…", self.save.click, QKeySequence.StandardKey.Save)
        menu.addSeparator()
        item(menu, "끝내기(&X)", self.close)
        menu = submenu("설정(&S)")
        self.use_gpu = menu.addAction("GPU 연산 사용(&G)")
        self.use_gpu.setCheckable(True)
        self.use_gpu.setChecked(self.performance.gpu)
        self.use_gpu.toggled.connect(self.set_gpu)
        item(menu, "GPU 상태(&T)…", self.gpu_dialog)
        self.fetch = item(menu, "GPU 구성 요소 설치(&I)…", self.install_runtime)
        self.drop = item(menu, "GPU 구성 요소 제거(&R)…", self.remove_runtime)
        menu.addSeparator()
        self.adjust = item(menu, "해석 조건 및 성능(&C)…", self.edit_settings)
        self.manage = item(menu, "SPICE 모델 및 스위치(&M)…", self.edit_models, "Ctrl+M")
        menu = submenu("도움말(&H)")
        item(menu, "연산 로그 폴더 열기(&L)", self.open_logs, QKeySequence("Ctrl+L"))
        item(menu, "SPD DC Calculator 정보(&A)", self.about)

    def open_logs(self):
        folder = runlog.folder()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                return
        except (OSError, ValueError):
            pass
        QMessageBox.warning(self, TITLE, f"로그 폴더를 열 수 없습니다.\n{folder}")

    def focus_search(self):
        self.tabs.setCurrentIndex(0)
        self.search.setFocus()
        self.search.selectAll()

    def left_panel(self):
        form = QWidget()
        stack = QVBoxLayout(form)
        stack.setContentsMargins(0, 0, 2, 0)
        stack.setSpacing(9)
        self.src, self.dst = Terminal("입력   Source (+)"), Terminal("출력   Destination (-)")
        for port in (self.src, self.dst):
            port.changed.connect(self.replan)
            stack.addWidget(port)
        box = panel()
        controls = QVBoxLayout(box)
        self.models = button("SPICE 모델…", self.edit_models)
        self.models.setToolTip("라이브러리 검색 · 부품 모델 편집 · 릴레이/스위치 상태 지정   Ctrl+M")
        controls.addLayout(row(label("측정 설정", "heading"), None, self.models))
        self.mode = QComboBox()
        self.mode.setAccessibleName("측정 모드")
        self.mode.addItems(MODES)
        self.mode.currentTextChanged.connect(self.replan)
        controls.addWidget(self.mode)
        self.explain = label("")
        self.explain.setWordWrap(True)
        controls.addWidget(self.explain)
        self.unit = QComboBox()
        self.unit.setAccessibleName("저항 단위")
        self.unit.addItems(UNITS)
        self.unit.currentTextChanged.connect(self.show_results)
        controls.addLayout(row(label("저항 단위"), None, self.unit))
        self.finish = button("Finish 선폭 · 단면 각도…", self.edit_finish)
        self.finish.setToolTip(
            "선폭별 Finish 값과 층별 Trapezoidal Angle을 입력합니다. 빈칸은 도면값을 사용합니다."
        )
        controls.addWidget(self.finish)
        self.machine = label("")
        self.machine.setWordWrap(True)
        controls.addWidget(self.machine)
        stack.addWidget(box)
        stack.addStretch()
        area = QScrollArea()
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setMinimumWidth(296)
        area.setWidgetResizable(True)
        area.setWidget(form)
        return area

    def workspace(self):
        box = panel()
        layout = QVBoxLayout(box)
        self.scope = QComboBox()
        self.scope.setAccessibleName("계산 범위")
        self.scope.addItems(["동일 NET · 도체만", "PCB 전체 경로 · SPICE"])
        self.scope.setToolTip(
            "계산 범위 선택 · 전체 경로는 도면의 부품 모델과 배선·비아·구리면을 함께 계산합니다."
        )
        self.scope.currentIndexChanged.connect(self.replan)
        self.all_pairs = QCheckBox("모든 NET 조합")
        self.all_pairs.setToolTip("연결 모델이 없거나 개방된 조합도 표시합니다. 핀을 좁혀 선택하세요.")
        self.all_pairs.toggled.connect(self.replan)
        self.all_pairs.hide()
        self.tabs = QTabWidget()
        self.tabs.setCornerWidget(self.scope)
        page = QWidget()
        content = QVBoxLayout(page)
        content.setContentsMargins(0, 10, 0, 0)
        self.search = QLineEdit()
        self.search.setPlaceholderText("NET 검색   ·   Ctrl+F")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.filter_nets)
        self.kind = QComboBox()
        self.kind.addItems(["모든 유형", "Signal", "PWR", "GND"])
        self.kind.currentIndexChanged.connect(self.filter_nets)
        self.common = QCheckBox("공통 NET만")
        self.common.setChecked(True)
        self.common.toggled.connect(self.filter_nets)
        content.addLayout(row(self.search, self.kind, self.common, self.all_pairs))
        self.info_count = label("")
        self.info_count.setWordWrap(True)
        actions = row(
            self.info_count,
            button("표시 NET 선택", self.select_visible),
            button("모두 해제", self.clear),
        )
        actions.setStretch(0, 1)
        content.addLayout(actions)
        self.net_table = Grid(self.nets, [73, 78, 78, 82, 60, 76])
        self.net_table.setMinimumHeight(90)
        content.addWidget(self.net_table)
        self.net_hint = label("")
        self.net_hint.setWordWrap(True)
        content.addWidget(self.net_hint)
        self.tabs.addTab(page, "NET 선택")
        page = QWidget()
        content = QVBoxLayout(page)
        content.setContentsMargins(0, 10, 0, 0)
        self.result_summary = label("NET을 선택한 후 DCR 계산을 실행하세요.")
        self.result_summary.setWordWrap(True)
        self.analysis_info = label("", "accent")
        self.analysis_info.setWordWrap(True)
        self.analysis_info.hide()
        self.result_filter = QComboBox()
        self.result_filter.addItems(["모든 상태", "OK", "OPEN", "ERROR"])
        self.result_filter.currentIndexChanged.connect(self.show_results)
        self.case_search = QLineEdit()
        self.case_search.setPlaceholderText("NET · K1=ON 등 상태 검색")
        self.case_search.setAccessibleName("스위치 상태 결과 검색")
        self.case_search.setClearButtonEnabled(True)
        self.case_search.setMaximumWidth(260)
        self.case_search.textChanged.connect(self.show_results)
        self.case_search.hide()
        summary = row(self.result_summary, self.case_search, self.result_filter)
        summary.setStretch(0, 1)
        summary.setStretch(1, 1)
        content.addLayout(summary)
        content.addWidget(self.analysis_info)
        # In a window too narrow for all of it, the names of the NETs give the column of the
        # length its room, so that whatever was in view without it still is.
        self.result_table = Grid(self.values, [134, 80, 64, 72, 86, 90, 86, 90], least=96)
        self.result_table.setMinimumHeight(90)
        self.result_table.selectionModel().currentChanged.connect(self.result_note)
        content.addWidget(self.result_table)
        self.note = label("OPEN  연결 경로 없음   ·   ERROR  해석 불가")
        self.note.setWordWrap(True)
        content.addWidget(self.note)
        self.tabs.addTab(page, "계산 결과")
        layout.addWidget(self.tabs)
        return box

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "SPD 열기", "", "PowerSI / PowerDC (*.spd)")
        if path:
            self.load(path)

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if not self.worker and len(urls) == 1 and urls[0].toLocalFile().lower().endswith(".spd"):
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.load(event.mimeData().urls()[0].toLocalFile())

    def load(self, path):
        def read(worker):
            board = scan(path, worker.update)
            try:
                return profiles.restore(board), ""
            except (ValueError, OSError) as exc:
                return board, str(exc)

        def open_board(result):
            board, error = result
            if (
                error
                and QMessageBox.question(
                    self,
                    "저장한 모델 적용 실패",
                    f"{error}\n\n저장한 설정을 적용하지 않고 SPD 원본으로 열까요?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                != QMessageBox.StandardButton.Yes
            ):
                return
            self.loaded(board)

        self.start("도면 읽는 중", read, open_board, Path(path).name)

    def load_switches(self):
        self.start(
            "스위치 조합 예제",
            lambda w: profiles.example(scan(FULL_DEMO, w.update)),
            lambda board: self.loaded(board, example=True),
        )

    def edit_models(self):
        if self.worker or not self.board:
            return
        from spd_dc.model_dialog import ModelDialog

        dialog = ModelDialog(self, self.board, self.library, example=self.switch_demo)
        accepted = dialog.exec()
        self.library = dialog.library
        if accepted:
            self.board = dialog.result_board
            with QSignalBlocker(self.scope):
                self.scope.setCurrentIndex(1)
            self.replan()
            self.status.setText(
                f"SPICE 모델 설정 적용 · Component {len(self.board.assignments):,}개 · NET 선택 확인"
            )
        dialog.deleteLater()

    def selection(self):
        board = self.board
        return {
            "file": [str(board.path), *board.stamp],
            "source": asdict(self.src.value()),
            "destination": asdict(self.dst.value()),
            "nets": sorted(self.nets.checked),
            "kind": self.kind.currentText(),
            "result_filter": self.result_filter.currentText(),
            "common": self.common.isChecked(),
            "full": self.scope.currentIndex() == 1,
            "all_pairs": self.all_pairs.isChecked(),
            "search": self.search.text(),
            "finish_um": self.options.finish_um,
            "angles_deg": self.options.angles_deg,
            "override": self.options.temperature
            if board.temperature != self.options.temperature
            else None,
        }

    def remember(self):
        values = dict(
            mode=self.mode.currentText(),
            unit=self.unit.currentText(),
            analysis_pitches=self.pitches,
            temperature=self.user_temperature,
            analysis=self.options.analysis,
            pitch_mm=self.options.pitch_mm,
            adaptive=self.options.adaptive,
        )
        if self.board and not self.switch_demo:
            values["drawing"] = self.selection()
        return preferences.save(self.performance, **values)

    def restore_selection(self, board, last):
        if not isinstance(last, dict) or last.get("file") != [str(board.path), *board.stamp]:
            return {}
        nets = last.get("nets")
        if not isinstance(nets, list) or not all(isinstance(n, str) for n in nets):
            return {}
        if last.get("full") is not True and not all(n in board.nets for n in nets):
            return {}
        if not self.src.restore(board, last.get("source")) or not self.dst.restore(
            board, last.get("destination")
        ):
            return {}
        return last

    def loaded(self, board, example=False):
        if self.board and not self.switch_demo and self.board.path == board.path:
            previous = self.selection()
        else:
            previous = preferences.read().get("drawing")
        self.switch_demo = example
        self.board = self.report = None
        self.file.setText(board.path.name)
        self.file.setToolTip(str(board.path))
        self.info.setText(
            f"{len(board.layers):,}개 도체층   ·   {len(board.nets):,} NET   ·   {len(board.components):,} Component   ·   읽기 전용"
            f"   ·   원본 SPD {board.angle_summary}"
        )
        angles = [
            f"{name}   {layer.trace_angle:g}°"
            for name, layer in board.layers.items()
            if layer.trace_angle not in (None, 90)
        ]
        hint = ["원본 도면의 단면 각도입니다. 각도 미지정 시 90°를 사용합니다."]
        hint.extend(angles[:8])
        if len(angles) > 8:
            hint.append(f"외 {len(angles) - 8}층 · 전체 각도는 Excel의 Stackup 시트에서 확인하세요.")
        self.info.setToolTip("\n".join(hint))
        last = {} if example else self.restore_selection(board, previous)
        if not last:
            ordered = sorted(
                board.components,
                key=lambda k: -sum(len(p) for r in board.components[k].values() for p in r.values()),
            )
            default = "POGO" if board.path == FULL_DEMO else "DUT"
            self.src.load(board, next((k for k in ordered if k.upper() == default), ordered[0]))
            other = [k for k in ordered if k != self.src.component.currentText()] or ordered
            self.dst.load(board, next((k for k in other if k.upper().startswith("LGA")), other[0]))
        self.nets.checked.clear()
        self.search.setText(last["search"] if isinstance(last.get("search"), str) else "")
        for combo, key in ((self.kind, "kind"), (self.result_filter, "result_filter")):
            combo.setCurrentIndex(0)
            if isinstance(last.get(key), str):
                combo.setCurrentText(last[key])
        self.common.setChecked(last.get("common") is not False)
        full = board.path == FULL_DEMO or bool(board.assignments)
        self.scope.setCurrentIndex(int(last.get("full", full) is True))
        self.all_pairs.setChecked(last.get("all_pairs") is True)
        self.board = board
        self.nets.checked.update(last.get("nets", []))
        note = "   ·   이전 포트와 NET 선택 복원" if last else ""
        if board.assignments:
            note += f"   ·   사용자 SPICE 모델 {len(board.assignments):,}개"
        temperature = self.user_temperature
        if board.temperature is not None:
            override = last.get("override")
            if type(override) in (float, int) and -273 <= override <= 1999:
                # For this drawing alone. The temperature for the others may have been entered later.
                temperature = override
            else:
                temperature = board.temperature
                note += f"   ·   도면 온도(.Temp) {temperature:g} °C 적용"
        self.widths = None
        try:
            finish = tuple(tuple(pair) for pair in last.get("finish_um", ()))
            angles = tuple(tuple(pair) for pair in last.get("angles_deg", ()))
            if any(name not in board.layers for name, angle in angles):
                raise ValueError
            self.options = replace(
                self.options, temperature=temperature, finish_um=finish, angles_deg=angles
            )
        except (TypeError, ValueError, OverflowError):
            self.options = replace(self.options, temperature=temperature, finish_um=(), angles_deg=())
            note += "   ·   저장한 배선 단면 설정 오류로 도면값 적용"
        self.replan()
        if not last and board.path in (DEMO.resolve(), FULL_DEMO):
            self.select_visible()
        self.status.setText(f"도면 로드 완료{note}   ·   NET 체크 또는 여러 행 선택 후 Space")
        if example:
            self.status.setText(
                "스위치 조합 예제 · K1 릴레이와 R1 우회 분기의 ON/OFF 4가지 조합 · DCR 계산"
            )

    def replan(self):
        self.refresh_settings()
        if not self.board:
            return
        source, destination = self.src.value(), self.dst.value()
        full = self.scope.currentIndex() == 1
        self.sweeping = full and any(d.role != "일반" for d in self.board.assignments.values())
        self.all_pairs.setVisible(full)
        self.common.setVisible(not full)
        self.nets.headers[0] = self.values.headers[0] = "입력 NET → 출력 NET" if full else "NET"
        self.values.headers[2] = (
            "릴레이·스위치 상태" if self.sweeping else "부품 수" if full else "길이 (mm)"
        )
        self.values.headers[4] = "판정" if self.sweeping else "상태"
        self.result_table.least = 150 if full else 96
        self.nets.headers[1] = "입력 유형" if full else "유형"
        self.nets.headers[4] = "핀 조합" if self.sweeping else "결과 수"
        self.search.setPlaceholderText(
            "입력·출력 NET 검색   ·   Ctrl+F" if full else "NET 검색   ·   Ctrl+F"
        )
        self.pairs = {}
        error = ""
        try:
            plans = plan(
                self.board,
                source,
                destination,
                self.mode.currentText(),
                full=full,
                all_pairs=self.all_pairs.isChecked(),
            )
        except ValueError as exc:
            error, plans = str(exc), []
        multiple = source.multiple or destination.multiple
        self.net_rows = []
        self.counts = {}
        self.nets.disabled.clear()
        self.nets.notes.clear()
        for p in plans:
            n = p.net
            src = p.path.start if full else n
            ends = (src, p.path.end) if full else (n,)
            if full:
                self.pairs[n] = ends
            count = p.count()
            self.counts[n] = count
            if not count:
                self.nets.disabled.add(n)
                self.nets.notes[n] = p.conflict or "서로 다른 RefDes를 선택하세요."
            elif full or multiple:
                self.nets.notes[n] = p.terminals()
            self.net_rows.append(
                (
                    n,
                    self.board.nets[src],
                    sum(map(len, p.source.values())),
                    sum(map(len, p.destination.values())),
                    f"{count:,}",
                    "●" if any(net in self.board.shapes for net in ends) else "–",
                    "비활성" if any(net in self.board.inactive for net in ends) else "활성",
                )
            )
        conflicts = sum(bool(p.conflict) for p in plans)
        if full:
            self.net_hint.setText(
                error
                or (
                    "각 NET 쌍에 관련된 릴레이·스위치의 상태를 조합합니다. SPICE 모델에서 RefDes별 상태를 고정할 수 있습니다."
                    if self.sweeping
                    else ""
                )
                or (
                    "입출력 NET 조합별로 중간 NET과 부품을 자동 포함합니다. "
                    "연결 후보에 없는 조합은 핀을 지정하고 ‘모든 NET 조합’을 선택하세요."
                )
            )
        elif conflicts:
            self.net_hint.setText(
                f"입력과 출력에 같은 핀이 포함된 NET {conflicts:,}개 제외 · 양쪽 Component를 확인하세요."
            )
        elif multiple:
            self.net_hint.setText(
                "복수 선택한 쪽은 NET별로 연결된 Component만 사용합니다. 행에 마우스를 올려 단자를 확인하세요."
            )
        else:
            self.net_hint.setText(
                "같은 NET의 두 단자 사이를 계산합니다. SPD 비활성 NET도 선택할 수 있습니다."
            )
        if not any(self.counts.values()):
            self.status.setText(
                error
                or (
                    "연결 후보 없음 · 핀을 지정하고 모든 NET 조합을 확인하세요."
                    if full
                    else "두 단자 사이의 공통 NET 없음   ·   서로 다른 RefDes와 핀을 선택하세요."
                )
            )
        else:
            self.status.setText("NET 체크 또는 여러 행 선택 후 Space")
        self.nets.checked.intersection_update(self.counts)
        self.nets.checked.difference_update(self.nets.disabled)
        self.invalidate()
        self.filter_nets()

    def invalidate(self):
        self.report = None
        self.case_search.clear()
        self.case_search.hide()
        self.values.reset([])
        self.values.notes.clear()
        self.result_summary.setText("NET을 선택한 후 DCR 계산을 실행하세요.")
        self.analysis_info.clear()
        self.analysis_info.hide()
        self.note.setToolTip("")
        self.note.setText("OPEN  연결 경로 없음   ·   ERROR  해석 불가")
        self.tabs.setCurrentIndex(0)
        self.save.setEnabled(False)

    def filter_nets(self):
        s = self.search.text().strip().casefold()
        kind = self.kind.currentText()
        self.nets.reset(
            [
                r
                for r in self.net_rows
                if (self.kind.currentIndex() == 0 or kind == r[1])
                and (
                    self.scope.currentIndex()
                    or not self.common.isChecked()
                    or r[0] not in self.nets.disabled
                )
                and s in r[0].casefold()
            ]
        )
        self.summary()

    def select_visible(self):
        self.nets.mark(range(len(self.nets.rows)), True)

    def clear(self):
        self.nets.checked.clear()
        self.nets.refresh()

    def summary(self):
        checked = self.nets.checked
        count = sum(self.counts[n] for n in checked)
        detail = (
            f"핀 조합 {count:,}건 × 관련 상태"
            if getattr(self, "sweeping", False)
            else f"결과 {count:,}건"
        )
        self.info_count.setText(
            f"표시 {len(self.nets.rows):,}   ·   선택 {len(checked):,}   ·   {detail}"
        )
        self.calc.setEnabled(bool(checked) and not self.worker)
        if self.report:
            measured = (
                {p.label for p in self.report.paths.values()}
                if self.report.paths
                else set(self.report.stats)
            )
            if measured != checked:
                self.invalidate()

    def change_analysis(self):
        key = self.analysis.currentData()
        if not self.worker and key in self.pitches:
            options = replace(self.options, analysis=key, pitch_mm=self.pitches[key])
            self.apply_settings(options, self.performance)
        else:
            self.refresh_settings()

    def edit_finish(self):
        if self.worker or not self.board or self.options.analysis != "precision":
            return
        if self.widths is None:
            board = self.board
            self.start("도면 선폭 확인 중", lambda w: board.trace_widths_um(w.update), self.show_finish)
        else:
            self.show_finish(self.widths)

    def show_finish(self, widths):
        if self.closing:
            return
        self.widths = widths
        if not widths:
            self.status.setText("도면에 선폭을 지정할 수 있는 Trace가 없습니다.")
            return
        self.status.setText(f"도면 선폭 {len(widths):,}종   ·   도체층 {len(self.board.layers):,}개")
        dlg = FinishDialog(self, widths, self.board.layers, self.options)
        if dlg.exec():
            opts = replace(self.options, finish_um=dlg.finish_um, angles_deg=dlg.angles_deg)
            self.apply_settings(opts, self.performance)
        dlg.deleteLater()

    def refresh_settings(self):
        self.explain.setText(
            [
                "입력과 출력을 각각 묶어 저항 1개 계산",
                "입력을 묶고 출력 핀별 저항 계산",
                "입력 핀별로 묶인 출력까지 저항 계산",
                "입력과 출력의 모든 핀 조합별 저항 계산",
            ][self.mode.currentIndex()]
        )
        s = self.options
        with QSignalBlocker(self.analysis):
            self.analysis.setCurrentIndex(self.analysis.findData(s.analysis))
        self.conditions.setText(f"해석 조건…  {s.temperature:g} °C · {s.pitch_mm:g} mm")
        self.finish.setVisible(s.analysis == "precision")
        widths = f" {len(s.finish_um):,}종" if s.finish_um else ""
        angles = f" {len(s.angles_deg):,}층" if s.angles_deg else ""
        self.finish.setText(f"Finish 선폭{widths} · 단면 각도{angles}…")
        adaptive = "켬" if s.adaptive else "끔"
        self.conditions.setToolTip(
            f"넓은 구리면의 적응형 메시 {adaptive}\n도체 온도, 메시 간격 및 성능 설정"
        )
        self.show_gpu()
        # A task that runs keeps the conditions and the libraries it started with.
        idle = self.worker is None
        self.manage.setEnabled(idle and bool(self.board))
        n = len(self.board.assignments) if self.board else 0
        self.models.setText(f"SPICE 모델  {n}개…" if n else "SPICE 모델…")
        self.adjust.setEnabled(idle)
        self.analysis.setEnabled(idle)
        self.conditions.setEnabled(idle)
        # An application that came with the libraries has none to fetch. What a version before
        # it fetched for this user may still be on the disk, and can go from here.
        packed = runtime.bundled()
        self.fetch.setVisible(not packed)
        self.fetch.setEnabled(idle and runtime.offered())
        self.fetch.setText(
            "GPU 구성 요소 다시 설치(&I)…" if runtime.installed() else "GPU 구성 요소 설치(&I)…"
        )
        self.drop.setVisible(not packed or runtime.present())
        self.drop.setText("내려받은 GPU 구성 요소 제거(&R)…" if packed else "GPU 구성 요소 제거(&R)…")
        self.drop.setEnabled(idle and runtime.present())

    def show_gpu(self):
        """What is known about the GPU, in the status bar and beside the number of processes."""
        used = self.performance.workers or cores()
        text = f"병렬 작업 {'자동 ' if not self.performance.workers else ''}{min(used, cores()):,}개"
        short, detail = self.gpu_state()
        self.machine.setText(f"{text}   ·   {short}")
        self.machine.setToolTip(detail)
        self.device.setText(short)
        self.device.setToolTip(detail)

    def gpu_state(self):
        """A few words about the GPU for the status bar, and a line that tells more."""
        if not self.performance.gpu:
            return "GPU 사용 안 함", "설정 메뉴의 'GPU 연산 사용'으로 켤 수 있습니다."
        found = gpu.verdict()
        if self.examiner or found is None:
            return "GPU 확인 중", "별도 프로세스에서 GPU로 작은 계산을 해 보는 중입니다."
        short = {
            gpu.READY: f"GPU 준비 · {found.device}" if found.device else "GPU 준비",
            gpu.LIBRARY: "GPU 구성 요소 오류 · CPU로 계산"
            if runtime.bundled()
            else "GPU 구성 요소 필요",
            gpu.DRIVER: "GPU 없음 · CPU로 계산",
            gpu.ABSENT: "GPU 패키지 없음 · CPU로 계산",
        }.get(found.kind, "GPU 사용 불가 · CPU로 계산")
        return short, found.text

    def set_gpu(self, on):
        """Use the GPU from here on, or leave it alone. The choice is kept for the next run."""
        self.apply_settings(self.options, replace(self.performance, gpu=bool(on)))

    def watch_gpu(self, again=False):
        """Check the GPU in a thread, once in a session unless asked again, and show what it found."""
        if self.closing or not (self.performance.gpu or again):
            return
        if self.examiner:
            # What the check under way finds may be out of date by now, so it is made once more.
            self.again = self.again or again
            return
        if again or gpu.verdict() is None:
            halt = threading.Event()

            def wait():
                if halt.is_set():
                    raise Cancelled()

            def ask():
                try:
                    gpu.check(again, wait)
                except Cancelled:
                    pass  # given up: what was known stays
                except Exception as error:
                    gpu.settle(gpu.Verdict(False, f"GPU 확인 실패 · {type(error).__name__}: {error}"))

            thread = threading.Thread(target=ask, daemon=True)
            self.examiner = (thread, halt)
            thread.start()
            self.watch.start()
        self.refresh_settings()

    def gpu_watched(self):
        if self.examiner and self.examiner[0].is_alive():
            return
        self.watch.stop()
        self.examiner = None
        if self.again:
            self.again = False
            self.watch_gpu(again=True)
            return
        self.refresh_settings()
        # The libraries are offered once, where a GPU was found that only lacks them.
        found = gpu.verdict()
        if (
            found
            and found.kind == gpu.LIBRARY
            and self.performance.gpu
            and runtime.offered()
            and not self.worker
            and not self.closing
            and QApplication.activeModalWidget() is None
            and not preferences.read().get("offered")
        ):
            preferences.write(offered=True)
            self.install_runtime()

    def install_runtime(self):
        """Ask, then fetch the libraries of NVIDIA and unpack them, with the progress in the status bar."""
        if self.worker or self.examiner:
            self.status.setText("진행 중인 작업이 끝난 뒤 설치할 수 있습니다.")
            return
        if runtime.bundled():
            QMessageBox.information(
                self, TITLE, f"GPU 구성 요소는 이 프로그램에 들어 있습니다.\n{runtime.folder()}"
            )
            return
        if not runtime.offered():
            QMessageBox.information(
                self, TITLE, f"이 운영체제에서는 Python 환경에 직접 설치합니다.\n{gpu.INSTALL}"
            )
            return
        choice = ask_install(self, gpu.verdict())
        source = None
        if choice == "files":
            chosen = QFileDialog.getExistingDirectory(self, "받아 둔 파일이 있는 폴더")
            if not chosen:
                return
            source = Path(chosen)
        elif choice != "fetch":
            return
        self.start(
            "GPU 구성 요소 설치 준비 중",
            lambda w: runtime.install(lambda part, text: w.update(100 * part, text), w.check, source),
            self.runtime_installed,
        )

    def runtime_installed(self, folder):
        self.status.setText(f"GPU 구성 요소 설치 완료   ·   {folder}")
        self.status.setToolTip(str(folder))
        self.watch_gpu(again=True)

    def remove_runtime(self):
        if self.worker or self.examiner:
            self.status.setText("진행 중인 작업이 끝난 뒤 제거할 수 있습니다.")
            return
        packed = runtime.bundled()
        after = (
            "이 프로그램은 함께 설치된 구성 요소를 쓰므로, 지워도 GPU 연산은 그대로입니다."
            if packed
            else "지운 뒤에는 CPU로 계산하며, 설정 메뉴에서 다시 설치할 수 있습니다."
        )
        asked = QMessageBox.question(
            self,
            TITLE,
            f"내려받은 GPU 구성 요소를 지울까요?\n{runtime.fetched().parent}\n\n{after}",
        )
        if asked != QMessageBox.StandardButton.Yes:
            return
        try:
            runtime.remove()
        except RuntimeError as error:
            QMessageBox.warning(self, TITLE, str(error))
            return
        if packed:
            # The libraries that are used came with the application, and are where they were.
            self.status.setText("내려받은 GPU 구성 요소를 제거했습니다.")
            self.refresh_settings()
            return
        self.status.setText("GPU 구성 요소를 제거했습니다.")
        self.watch_gpu(again=True)

    def compare_gpu(self):
        """Time the CPU and the GPU on two sheets, and show both."""
        if self.worker or self.examiner:
            self.status.setText("진행 중인 작업이 끝난 뒤 비교할 수 있습니다.")
            return
        self.start(
            "GPU 성능 비교 준비 중",
            lambda w: gpu.compare(lambda part, text: w.update(100 * part, text), w.check),
            self.compared,
        )

    def compared(self, found):
        start, rows = found
        lines = []
        for size, cpu, device in rows:
            ratio = cpu / max(device, 1e-9)
            pace = f"{ratio:,.1f}배 빠름" if ratio >= 1 else f"{1 / max(ratio, 1e-9):,.1f}배 느림"
            lines.append(
                f"미지수 {size:,}개   ·   CPU {cpu:,.1f}초   ·   GPU {device:,.1f}초   ·   GPU가 {pace}"
            )
        self.status.setText("GPU 성능 비교   ·   " + lines[-1] if lines else "GPU 성능 비교 완료")
        QMessageBox.information(
            self,
            "GPU 성능 비교",
            "\n".join(lines)
            + f"\nGPU 첫 사용 준비 {start:,.1f}초   ·   GPU를 쓰는 작업 프로세스마다 한 번\n\n"
            "구리면 하나의 행렬 분해와 대입 2회를 잰 시간이며, CPU는 작업 프로세스와 같이 "
            "스레드 하나로 잰 값입니다. 대형 도체의 반복 풀이는 이 비교에서 제외됩니다.\n"
            f"직접 풀이는 미지수 {gpu.MINIMUM:,}개 이상일 때 GPU를 사용합니다.\n"
            "설정 메뉴의 'GPU 연산 사용'에서 직접 풀이와 반복 풀이의 GPU 사용을 함께 켜거나 끌 수 있습니다.",
        )

    def gpu_panel(self):
        """The dialog that tells what is known about the GPU, with what can be done about it."""
        dlg = QDialog(self)
        dlg.setWindowTitle("GPU 상태")
        layout = QVBoxLayout(dlg)
        layout.setSpacing(10)
        use = QCheckBox("GPU 연산 사용")
        use.setChecked(self.performance.gpu)
        use.toggled.connect(self.set_gpu)
        layout.addWidget(use)
        state, parts = label(""), label("")
        for text in (state, parts):
            text.setWordWrap(True)
            text.setMinimumWidth(560)
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(text)
        note = label(
            f"GPU는 미지수 {gpu.MINIMUM:,}개 이상의 직접 풀이와 대형 도체의 반복 풀이에 씁니다. "
            "쓰기 전에 별도 프로세스에서 작은 계산으로 확인하고, 해는 CPU에서 검산해 어긋나면 "
            "CPU로 다시 계산합니다. GPU를 쓸 수 없으면 알리지 않고 CPU로 계산합니다."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        again = button("다시 확인", lambda: self.watch_gpu(again=True))
        race = button("성능 비교…", lambda: (dlg.accept(), self.compare_gpu()))
        fetch = button("구성 요소 설치…", lambda: (dlg.accept(), self.install_runtime()))
        drop = button("구성 요소 제거…", lambda: (dlg.accept(), self.remove_runtime()))
        close = button("닫기", dlg.accept, True)
        layout.addLayout(row(again, race, fetch, drop, None, close))

        def show():
            short, detail = self.gpu_state()
            use.blockSignals(True)
            use.setChecked(self.performance.gpu)
            use.blockSignals(False)
            state.setText(f"{short}\n{detail}")
            packed = runtime.bundled()
            if packed:
                where = f"NVIDIA 구성 요소 포함됨 (프로그램과 함께 설치)   ·   {runtime.folder()}"
            elif runtime.installed():
                where = f"NVIDIA 구성 요소 설치됨   ·   {runtime.folder()}"
            elif runtime.offered():
                where = "NVIDIA 구성 요소가 이 프로그램의 폴더에 설치되어 있지 않습니다."
            else:
                where = (
                    f"이 운영체제에서는 NVIDIA 구성 요소를 Python 환경에 설치합니다   ·   {gpu.INSTALL}"
                )
            parts.setText(where)
            idle = self.examiner is None and not self.worker
            found = gpu.verdict()
            again.setEnabled(self.examiner is None)
            race.setEnabled(idle and bool(found and found.ok))
            fetch.setVisible(not packed)
            fetch.setEnabled(idle and runtime.offered())
            drop.setVisible(not packed or runtime.present())
            drop.setText("내려받은 구성 요소 제거…" if packed else "구성 요소 제거…")
            drop.setEnabled(idle and runtime.present())

        timer = QTimer(dlg)
        timer.setInterval(200)
        timer.timeout.connect(show)
        timer.start()
        # A dialog that was closed is hidden, and would go on asking about the libraries.
        dlg.finished.connect(timer.stop)
        dlg.finished.connect(dlg.deleteLater)
        show()
        return dlg

    def gpu_dialog(self):
        self.gpu_panel().exec()

    def about(self):
        kept = (
            f"설정 폴더   ·   {preferences.home()}\nGPU 구성 요소   ·   {runtime.folder()}"
            if runtime.bundled()
            else f"설정과 GPU 구성 요소 폴더   ·   {preferences.home()}"
        )
        QMessageBox.about(
            self,
            TITLE,
            f"{TITLE} {__version__}\n"
            "Cadence PowerSI / PowerDC 텍스트 도면(SPD)의 DC 저항 계산기\n\n"
            f"{self.gpu_state()[0]}\n{kept}\n\n"
            "함께 배포되는 구성 요소의 고지 사항은 설치 폴더의 notices에 있습니다.",
        )

    def settings_dialog(self):
        """The dialog of conditions, and a function that returns what is entered in it."""
        dlg = QDialog(self)
        dlg.setWindowTitle("해석 조건")
        outer = QVBoxLayout(dlg)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        form = QWidget()
        layout = QFormLayout(form)
        layout.setContentsMargins(0, 0, 4, 0)
        area.setWidget(form)
        outer.addWidget(area)

        def hint(text):
            widget = label(text)
            widget.setWordWrap(True)
            layout.addRow(widget)

        s = self.options
        analysis = analysis_choice(s.analysis)
        layout.addRow("해석 방식(&A)", analysis)
        hint(
            "일반 해석은 비아 4개를 잇는 구리판의 전류 분포를 평면에서 계산합니다.\n정밀 해석은 이 구간의 두께 방향 전류까지 계산합니다."
        )
        fields = {}
        for key, name, lo, hi in CONDITIONS:
            box = QDoubleSpinBox()
            box.setAccessibleName(name)
            box.setDecimals(3)
            box.setRange(lo, hi)
            box.setValue(getattr(s, key))
            box.setSingleStep(0.05 if box.value() < 1 else 1)
            fields[key] = (box, box.value())
            if key != "pitch_mm":
                layout.addRow(name, box)

        # Edit each mode independently. Cancel must discard changes to both pitches.
        pitches = self.pitches.copy()
        pitch, _ = fields.pop("pitch_mm")
        pitch.setSingleStep(0.005)
        reset = button("", lambda: pitch.setValue(DEFAULT_PITCH[analysis.currentData()]))
        reset.setToolTip("현재 해석 방식의 권장 메시 간격으로 되돌리기")
        layout.addRow(pitch.accessibleName(), row(pitch, reset))

        def select_pitch():
            key = analysis.currentData()
            with QSignalBlocker(pitch):
                pitch.setValue(pitches[key])
            reset.setText(f"권장 {DEFAULT_PITCH[key]:g} mm")

        def set_pitch(value):
            pitches[analysis.currentData()] = value

        pitch.valueChanged.connect(set_pitch)
        analysis.currentIndexChanged.connect(select_pitch)
        select_pitch()
        dlg.accepted.connect(lambda: self.pitches.update(pitches))
        adaptive = QCheckBox("넓은 구리면에 적응형 메시 사용")
        adaptive.setChecked(s.adaptive)
        layout.addRow(adaptive)
        hint(
            "접점과 구리면 경계는 촘촘하게, 멀리 떨어진 내부는 성기게 나눕니다.\n"
            "방식별로 간격을 기억합니다. 간격이 작을수록 시간과 메모리가 더 필요합니다.\n"
            "배선과 층에 선폭이 없으면 도면 선폭은 100 µm입니다.\n"
            "정밀 해석에서는 측정 설정에서 Finish 선폭과 단면 각도를 바꿀 수 있습니다.\n"
            "재료 온도표 범위를 벗어나면 가장 가까운 온도의 값을 사용합니다."
        )
        layout.addRow(label("성능", "heading"))
        count = QSpinBox()
        count.setAccessibleName("병렬 작업 수")
        count.setRange(0, cores())
        count.setSpecialValueText("자동")
        count.setValue(min(self.performance.workers, cores()))
        layout.addRow("병렬 작업 수", count)
        device = QCheckBox("큰 구리면의 직접·반복 풀이에 NVIDIA GPU 사용")
        device.setChecked(self.performance.gpu)
        layout.addRow(device)
        verdict = label("   ·   ".join(self.gpu_state()))
        verdict.setWordWrap(True)
        trial = button("GPU 확인", lambda: self.try_gpu(dlg, verdict))
        layout.addRow(trial, verdict)
        total = memory()[0]
        hint(
            f"논리 코어 {cores():,}개   ·   메모리 {total / GIB:,.0f} GB   ·   "
            f"직접 풀이 한도 {limits().vertices:,}정점\n"
            "대형 도체는 적응형 메시와 Lumped to Lumped를 함께 쓰면 반복 풀이를 지원합니다.\n"
            "메모리가 부족하면 병렬 작업 수를 줄이세요. GPU 결과는 CPU로 검산합니다."
            + ("" if runtime.bundled() else " GPU 구성 요소는 설정 메뉴에서 설치합니다.")
        )
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setText("확인")
        ok.setObjectName("primary")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("취소")
        outer.addLayout(row(label("확인한 설정은 다음 실행에도 유지됩니다."), None, buttons))
        screen = self.screen().availableGeometry()
        dlg.resize(min(600, screen.width() - 32), min(620, screen.height() - 72))

        def entered():
            # An unchanged spin box must not round a higher precision .Temp into a user override.
            changes = {k: box.value() for k, (box, shown) in fields.items() if box.value() != shown}
            changes["analysis"] = analysis.currentData()
            changes["pitch_mm"] = pitches[analysis.currentData()]
            changes["adaptive"] = adaptive.isChecked()
            return replace(s, **changes), Performance(count.value(), device.isChecked())

        return dlg, entered

    def edit_settings(self):
        if self.worker:
            # What is being measured keeps its conditions, and its results would be shown under others.
            return
        dlg, entered = self.settings_dialog()
        if dlg.exec():
            self.apply_settings(*entered())
        dlg.deleteLater()

    def apply_settings(self, options, performance):
        previous = self.options
        if self.worker and options != previous:
            return
        if options.temperature != previous.temperature:
            self.user_temperature = options.temperature
        self.options, self.performance = options, performance
        self.pitches[options.analysis] = options.pitch_mm
        # The dialog may have changed only the other mode's pitch.
        if not self.remember():
            self.status.setText("설정을 저장할 수 없어 이번 실행에만 적용합니다.")
        elif options != previous and self.report:
            self.status.setText("해석 조건이 변경되었습니다. DCR을 다시 계산하세요.")
        self.use_gpu.blockSignals(True)
        self.use_gpu.setChecked(performance.gpu)
        self.use_gpu.blockSignals(False)
        self.refresh_settings()
        if options != previous:
            # The performance settings leave the results as they are.
            self.invalidate()
        self.watch_gpu()

    def try_gpu(self, dlg, verdict):
        """Solve a small sheet on the GPU in a process of its own, and say how it went."""
        verdict.setText("GPU 확인 중입니다. 처음에는 수십 초가 걸릴 수 있습니다.")
        answer = []
        thread = threading.Thread(target=lambda: answer.append(gpu.check(True)), daemon=True)
        dlg.setEnabled(False)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            thread.start()
            # The window stays drawn while the other process works.
            while thread.is_alive():
                QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
                thread.join(0.03)
        finally:
            QApplication.restoreOverrideCursor()
            dlg.setEnabled(True)
        verdict.setText(answer[0].text if answer else "GPU 확인 실패")
        self.refresh_settings()

    def run_calculation(self):
        full = self.scope.currentIndex() == 1
        selected = {self.pairs[n] for n in self.nets.checked} if full else self.nets.checked.copy()
        args = (
            self.board,
            self.src.value(),
            self.dst.value(),
            self.mode.currentText(),
            selected,
            self.options,
        )
        performance = self.performance
        self.start(
            "DCR 계산 중",
            lambda w: calculate(
                *args,
                progress=w.update,
                check=w.check,
                performance=performance,
                log=w.log,
                full=full,
            ),
            self.finished,
        )

    def finished(self, report):
        self.report = report
        self.board = report.board  # Reuse the contact check for other NETs at the same widths.
        # A filter that was kept from an earlier result or run must not leave a new table empty.
        hidden = self.result_filter.currentText() if self.result_filter.currentIndex() else ""
        if hidden and any(row.status == hidden for row in report.rows):
            hidden = ""
        if hidden:
            with QSignalBlocker(self.result_filter):
                self.result_filter.setCurrentIndex(0)
        self.analysis_info.setText(analysis_summary(report))
        self.analysis_info.show()
        with QSignalBlocker(self.case_search):
            self.case_search.clear()
        self.case_search.setVisible(report.switching)
        self.show_results()
        self.tabs.setCurrentIndex(1)
        # A whole path has no length, and so no impedance of the traces along one.
        widths = [116, 56, 0, 54] if report.paths else [126, 80, 64, 62]
        self.result_table.setColumnHidden(3, bool(report.paths))
        if report.switching:
            widths[1] = 208
        for column, port in ((5, report.source), (7, report.destination)):
            name_width = 86
            if port.multiple:
                hint = self.result_table.sizeHintForColumn(column)
                name_width = min(220, max(150, hint + 6))
            pins = self.result_table.sizeHintForColumn(column + 1)
            widths.extend([name_width, min(120, max(74, pins + 6))])
        self.result_table.set_widths(widths)
        self.save.setEnabled(True)
        took = f"   ·   소요 {clock(report.seconds)}"
        if report.workers > 1:
            took += f"   ·   병렬 {report.workers:,}"
        if report.gpu:
            took += f"   ·   GPU 연산 {report.gpu:,} NET"
        if hidden:
            took += f"   ·   {hidden} 결과가 없어 상태 필터 해제"
        # A calculation can end the use of the GPU, which the status bar then tells.
        self.refresh_settings()
        basis = (
            "배선 단면 설정 반영"
            if report.settings.finish or report.settings.angles
            else "도면 기준 추정값"
        )
        kind = "NET·상태 조합" if report.switching else "NET 쌍" if report.paths else "NET"
        self.status.setText(f"{basis}   ·   {len(report.stats):,} {kind}   ·   {report.mode}{took}")
        if self.values.rows:
            self.result_table.setCurrentIndex(self.values.index(0, 0))

    def show_results(self):
        if not self.report:
            return
        unit = self.unit.currentText()
        self.values.headers[1] = f"DCR ({unit})"
        cases = self.report.paths if self.report.switching else None
        self.values.headers[2] = (
            "릴레이·스위치 상태" if cases else "부품 수" if self.report.paths else "길이 (mm)"
        )
        self.values.headers[4] = "판정" if cases else "상태"
        state = self.result_filter.currentText()
        stats = Counter(r.status for r in self.report.rows)
        self.values.notes = {n: v[1] for n, v in self.report.stats.items()}
        visible = self.report.rows
        if self.result_filter.currentIndex():
            visible = [r for r in visible if r.status == state]
        if cases and (terms := self.case_search.text().casefold().split()):
            keys = {key for key in cases if all(t in key.casefold() for t in terms)}
            visible = [r for r in visible if r.net in keys]
        self.values.reset(
            ResultRows(visible, UNITS[unit], self.report.stats if self.report.paths else None, cases)
        )
        totals = "    ·    ".join(f"{s}  {stats[s]:,}" for s in ("OK", "OPEN", "ERROR"))
        if cases and len(visible) != len(self.report.rows):
            totals += f"    ·    표시 {len(visible):,}건"
        self.result_summary.setText(totals)
        self.note.setToolTip("")
        self.note.setText("행을 선택하면 도면 정보와 해석 조건이 표시됩니다.")

    def result_note(self, index):
        if self.report and index.isValid():
            row = self.values.rows.rows[index.row()]
            n = row.net
            stats, notes = self.report.stats[n]
            counts = (
                f"Trace {stats['traces']:,}   ·   Via {stats['vias']:,}   ·   삼각 요소 {stats['triangles']:,}"
                f"   ·   적응형 적용 {stats.get('adaptive_sheets', 0):,}면"
                f"   ·   4단자 구간 {stats.get('local_cells', 0):,}개"
                f"   ·   경사층 Trace {stats.get('angled_traces', 0):,}개"
                if stats
                else ""
            )
            length = ""
            if row.length is not None:
                length = (
                    f"길이 {mm(row.length.total):.10g} mm   ·   배선 {mm(row.length.traces):.10g} mm"
                    f"   ·   비아 {mm(row.length.vias):.10g} mm\n"
                )
                if row.impedance is not None:
                    z = row.impedance
                    length += (
                        f"특성 임피던스 {z.ohm:.4g} Ω   ·   최소 {z.low:.4g} Ω   ·   최대 {z.high:.4g} Ω"
                        f"   ·   산출 구간 {mm(z.metres):.10g} mm\n"
                    )
            counts = length + counts
            if self.report.paths and stats:
                path = self.report.paths[n]
                refs = list(dict.fromkeys(p.ref for p in path.parts))
                devices = ", ".join(refs[:5]) + (" 외" if len(refs) > 5 else "")
                counts = f"{len(path.nets):,} NET · 부품 {len(refs):,}개  {devices}\n{counts}"
            if self.report.source.multiple or self.report.destination.multiple:
                if row.src and row.dst:
                    counts = f"{row.src} · {row.src_pin}  →  {row.dst} · {row.dst_pin}\n{counts}"
            # The line of the length takes none of the room that the remarks had.
            text = f"{counts}   {notes}".strip()[: 280 + len(length)]
            if self.report.paths:
                text = text.partition("\n")[0]
                if condition := self.report.paths[n].condition:
                    text = f"{condition}   ·   {text}"
                if stats and notes:
                    text += "  ·  참고 사항은 마우스를 올려 확인"
                text = self.note.fontMetrics().elidedText(
                    text, Qt.TextElideMode.ElideRight, max(330, self.note.width())
                )
            self.note.setText(text)
            self.note.setToolTip(f"{n}    {counts}    {notes}")
            # A longer note can shrink the viewport below the selected row.
            self.note.parentWidget().layout().activate()
            self.result_table.scrollTo(index)

    def save_dialog(self):
        src = self.report.board.path
        proposed = (Path.home() / "Documents" if src in (DEMO.resolve(), FULL_DEMO) else src.parent) / (
            src.stem + ("_DCR_Full.xlsx" if self.report.paths else "_DCR.xlsx")
        )
        path, _ = QFileDialog.getSaveFileName(
            self, "전체 결과 저장", str(proposed), "Excel 통합 문서 (*.xlsx)"
        )
        if path:
            self.save_to(path)

    def save_to(self, path):
        report, unit = self.report, self.unit.currentText()
        self.start(
            "Excel 저장 중",
            lambda w: export(report, path, unit, w.check, w.update),
            self.saved,
            f"{Path(path).name} · {unit} · {len(report.rows):,}건",
        )

    def saved(self, path):
        self.status.setText(f"저장 완료   ·   {path}")
        self.status.setToolTip(str(path))

    def start(self, text, task, callback, detail=""):
        if self.worker:
            return
        self.status.setText(text)
        self.status.setToolTip("")
        self.status.setWordWrap(True)
        self.pace = Pace()
        self.percent = 0.0
        # The bar runs to and fro until the task says how far it is.
        self.progress.setRange(0, 0)
        self.progress.show()
        self.elapsed.show()
        self.cancel.setEnabled(True)
        self.cancel.show()
        for widget in (self.demo, self.open, self.split, self.calc, self.save):
            widget.setEnabled(False)
        self.worker = Worker(task, f"{text} · {detail}" if detail else text)
        self.status.setToolTip(f"연산 로그 (Ctrl+L)\n{self.worker.log.path}")
        self.worker.progress.connect(self.update_progress)
        self.worker.finished.connect(self.done)
        self.callback = callback
        self.tick()
        self.clock.start()
        self.worker.start()
        # Only once the task runs: a task that is set and never started would never end.
        self.refresh_settings()

    def update_progress(self, percent, text):
        if not self.worker:
            return
        self.percent = max(self.percent, min(float(percent), 100.0))
        self.pace.update(self.percent / 100)
        self.progress.setRange(0, 1000)
        self.progress.setValue(int(10 * self.percent))
        self.progress.setFormat(f"{self.percent:.1f} %")
        if not self.worker.halt.is_set():
            self.status.setText(text)
            self.status.setToolTip(f"{text}\n연산 로그 (Ctrl+L)\n{self.worker.log.path}")

    def tick(self):
        """Elapsed time, and the remaining time and the end once they can be told."""
        if not self.worker:
            return
        # The stage immediately before a long native call may have missed the signal throttle.
        latest = self.worker.latest
        if latest and latest[0] >= self.percent and latest != (self.percent, self.status.text()):
            self.update_progress(*latest)
        error = self.worker.log.error
        self.elapsed.setText(
            f"경과 {clock(self.pace.elapsed())}" + (" · 로그 기록 실패" if error else "")
        )
        self.elapsed.setToolTip(error)
        # A calculation that checks the GPU on its way changes what the status bar says of it.
        self.show_gpu()
        left = self.pace.remaining()
        known = left is not None and not self.worker.halt.is_set()
        paused = self.pace.paused() and not self.worker.halt.is_set()
        if known:
            self.remaining.setText(f"남은 시간 {about(left)}")
            self.arrival.setText(f"완료 예상 {arrival(left)}")
        elif paused:
            self.remaining.setText("남은 시간 추정 보류")
        self.remaining.setVisible(known or paused)
        self.arrival.setVisible(known)
        if self.progress.maximum():
            self.setWindowTitle(f"{int(self.percent)} %   ·   {TITLE}   {__version__}")

    def stop(self):
        self.worker.halt.set()
        self.worker.log("작업 중지 요청")
        self.cancel.setEnabled(False)
        self.status.setText("진행 중인 단계를 멈추는 중입니다.")

    def done(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        self.clock.stop()
        self.status.setWordWrap(False)
        for widget in (self.progress, self.elapsed, self.remaining, self.arrival, self.cancel):
            widget.hide()
        self.setWindowTitle(f"{TITLE}   {__version__}")
        self.open.setEnabled(True)
        self.demo.setEnabled(True)
        if worker.error:
            self.status.setText("작업 실패")
            if not self.closing:
                QMessageBox.warning(self, TITLE, worker.error)
        elif worker.value is None:
            self.status.setText(f"작업 중지됨   ·   경과 {clock(self.pace.elapsed())}")
        else:
            self.callback(worker.value)
        self.save.setEnabled(bool(self.report))
        self.split.setEnabled(bool(self.board))
        self.refresh_settings()
        self.summary()
        if worker.log.error:
            self.status.setText(self.status.text() + "   ·   로그 기록 실패")
            self.status.setToolTip(worker.log.error)
        if self.closing:
            self.close()

    def closeEvent(self, event):
        if self.worker:
            # The window closes by itself once the task has stopped.
            self.closing = True
            self.stop()
            event.ignore()
        else:
            if not self.remember():
                QMessageBox.warning(
                    self, TITLE, f"설정을 저장할 수 없습니다. 폴더를 확인하세요.\n{preferences.home()}"
                )
            # A check of the GPU that is still under way is given up.
            self.closing = True
            self.watch.stop()
            if self.examiner:
                self.examiner[1].set()
            event.accept()


def main():
    # A worker process of a packaged application starts here as well, and goes no further.
    multiprocessing.freeze_support()
    app = QApplication(sys.argv)
    apply_theme(app)
    window = Window()
    window.show()
    if len(sys.argv) > 1 and sys.argv[1].lower().endswith(".spd"):
        window.load(sys.argv[1])
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
