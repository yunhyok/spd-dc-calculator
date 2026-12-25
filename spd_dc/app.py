"""Desktop UI for SPD DC Calculator."""

import multiprocessing
import sys
import threading
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEventLoop, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QIcon, QKeySequence, QShortcut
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
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from spd_dc import __version__, gpu
from spd_dc.export import UNITS, export
from spd_dc.measure import MODES, Settings, calculate, plan
from spd_dc.progress import Pace, about, arrival, clock
from spd_dc.resources import GIB, Performance, cores, limits, memory
from spd_dc.spd import scan
from spd_dc.theme import ICON, apply_theme
from spd_dc.views import Grid, Rows, Terminal, label, panel, row

DEMO = Path(__file__).resolve().with_name("Demo.spd")


class Cancelled(Exception):
    pass


class Worker(QThread):
    progress = Signal(float, str)  # percent of the task that is done, and what it is doing

    def __init__(self, task):
        super().__init__()
        self.task = task
        self.last = 0.0
        self.value = None
        self.error = ""
        self.halt = threading.Event()

    def check(self):
        # The helper threads of a calculation ask as well.
        if self.halt.is_set():
            raise Cancelled()

    def update(self, value, text):
        self.check()
        now = time.monotonic()
        if now - self.last > 0.08 or value >= 100:
            self.last = now
            self.progress.emit(value, text)

    def run(self):
        try:
            self.value = self.task(self)
        except Cancelled:
            pass
        except Exception as err:
            self.error = str(err) or type(err).__name__


def button(text, on_click, primary=False):
    widget = QPushButton(text)
    if primary:
        widget.setObjectName("primary")
    widget.clicked.connect(on_click)
    return widget


class ResultRows:
    """Format just the visible viewport, including million-row measurements."""

    def __init__(self, rows, scale):
        self.rows, self.scale = rows, scale

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, index):
        r = self.rows[index]
        return (
            r.net,
            r.ohm * self.scale if r.ohm is not None else "–",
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
        self.options = Settings()
        self.performance = Performance()
        self.drawn = False  # the temperature is the one the drawing states
        self.closing = False
        self.percent = 0.0
        self.nets = Rows(["NET", "유형", "입력 핀", "출력 핀", "결과 수", "평면", "SPD"], True)
        self.values = Rows(["NET", "DCR (mOhm)", "상태", "입력", "핀 (+)", "출력", "핀 (−)"])
        self.net_rows = []
        self.counts = {}
        self.setWindowTitle(f"SPD DC Calculator   {__version__}")
        self.setAcceptDrops(True)
        screen = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1230, screen.width() - 48), min(785, screen.height() - 86))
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
        layout.addLayout(row(None, self.cancel, self.save, self.calc))
        # The status bar tells what is going on, how far it is and how long it will take.
        self.status = label("시작하려면 예제 열기 또는 SPD 열기   ·   Ctrl+O")
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.progress = QProgressBar()
        self.progress.setAccessibleName("전체 진행률")
        self.progress.setFixedSize(260, 18)
        self.elapsed, self.remaining, self.arrival = label(""), label(""), label("")
        bar = self.statusBar()
        bar.addWidget(self.status, 1)
        for widget in (self.progress, self.elapsed, self.remaining, self.arrival):
            bar.addPermanentWidget(widget)
            widget.hide()
        self.clock = QTimer(self)
        self.clock.setInterval(500)
        self.clock.timeout.connect(self.tick)
        self.split.setEnabled(False)
        self.save.setEnabled(False)
        self.calc.setEnabled(False)
        self.nets.changed.connect(self.summary)
        QShortcut(QKeySequence.StandardKey.Open, self, activated=self.open.click)
        QShortcut(QKeySequence.StandardKey.Save, self, activated=self.save.click)
        QShortcut(QKeySequence.StandardKey.Find, self, activated=self.focus_search)

    def focus_search(self):
        self.tabs.setCurrentIndex(0)
        self.search.setFocus()
        self.search.selectAll()
        self.refresh_settings()

    def left_panel(self):
        form = QWidget()
        stack = QVBoxLayout(form)
        stack.setContentsMargins(0, 0, 2, 0)
        stack.setSpacing(9)
        self.src, self.dst = Terminal("입력   Source (+)"), Terminal("출력   Destination (−)")
        for port in (self.src, self.dst):
            port.changed.connect(self.replan)
            stack.addWidget(port)
        box = panel()
        controls = QVBoxLayout(box)
        controls.addWidget(label("측정 설정", "heading"))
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
        self.conditions = button("", self.edit_settings)
        controls.addWidget(self.conditions)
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
        self.tabs = QTabWidget()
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
        content.addLayout(row(self.search, self.kind, self.common))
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
        content.addWidget(self.net_table)
        hint = label("같은 NET의 두 단자 사이를 계산합니다. SPD 비활성 NET도 선택할 수 있습니다.")
        hint.setWordWrap(True)
        content.addWidget(hint)
        self.tabs.addTab(page, "NET 선택")
        page = QWidget()
        content = QVBoxLayout(page)
        content.setContentsMargins(0, 10, 0, 0)
        self.result_summary = label("NET을 선택한 후 DCR 계산을 실행하세요.")
        self.result_filter = QComboBox()
        self.result_filter.addItems(["모든 상태", "OK", "OPEN", "ERROR"])
        self.result_filter.currentIndexChanged.connect(self.show_results)
        content.addLayout(row(self.result_summary, None, self.result_filter))
        self.result_table = Grid(self.values, [134, 72, 86, 90, 86, 90])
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
        self.start("도면 읽는 중", lambda w: scan(path, w.update), self.loaded)

    def loaded(self, board):
        self.board = None
        self.file.setText(board.path.name)
        self.file.setToolTip(str(board.path))
        self.info.setText(
            f"{len(board.layers):,}개 도체층   ·   {len(board.nets):,} NET   ·   {len(board.components):,} Component   ·   읽기 전용"
        )
        ordered = sorted(
            board.components,
            key=lambda k: -sum(len(p) for r in board.components[k].values() for p in r.values()),
        )
        self.src.load(board, next((k for k in ordered if k.upper() == "DUT"), ordered[0]))
        other = [k for k in ordered if k != self.src.component.currentText()] or ordered
        self.dst.load(board, next((k for k in other if k.upper().startswith("LGA")), other[0]))
        self.search.clear()
        self.kind.setCurrentIndex(0)
        self.common.setChecked(True)
        self.board = board
        self.nets.checked.clear()
        note = ""
        if board.temperature is not None:
            self.options = replace(self.options, temperature=board.temperature)
            self.drawn = True
            note = f"   ·   도면 온도(.Temp) {board.temperature:g} °C 적용"
        elif self.drawn:
            self.options = replace(self.options, temperature=Settings().temperature)
            self.drawn = False
        self.replan()
        if board.path == DEMO.resolve():
            self.select_visible()
        self.status.setText(f"도면 로드 완료{note}   ·   NET 체크 또는 여러 행 선택 후 Space")

    def replan(self):
        self.refresh_settings()
        if not self.board:
            return
        plans = plan(self.board, self.src.value(), self.dst.value(), self.mode.currentText())
        self.net_rows = []
        self.counts = {}
        self.nets.disabled.clear()
        self.nets.notes.clear()
        for p in plans:
            n = p.net
            count = p.count()
            self.counts[n] = count
            if not count:
                self.nets.disabled.add(n)
                self.nets.notes[n] = "다른 RefDes에 연결된 공통 핀이 없습니다."
            self.net_rows.append(
                (
                    n,
                    self.board.nets[n],
                    sum(map(len, p.source.values())),
                    sum(map(len, p.destination.values())),
                    f"{count:,}",
                    "●" if n in self.board.shapes else "–",
                    "비활성" if n in self.board.inactive else "활성",
                )
            )
        if not any(self.counts.values()):
            self.status.setText(
                "두 단자 사이의 공통 NET 없음   ·   서로 다른 RefDes와 핀을 선택하세요."
            )
        else:
            self.status.setText("NET 체크 또는 여러 행 선택 후 Space")
        self.nets.checked.difference_update(self.nets.disabled)
        self.invalidate()
        self.filter_nets()

    def invalidate(self):
        self.report = None
        self.values.reset([])
        self.result_summary.setText("NET을 선택한 후 DCR 계산을 실행하세요.")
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
                and (not self.common.isChecked() or r[0] not in self.nets.disabled)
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
        self.info_count.setText(
            f"표시 {len(self.nets.rows):,}   ·   선택 {len(checked):,}   ·   결과 {count:,}건"
        )
        self.calc.setEnabled(bool(checked) and not self.worker)
        if self.report and set(self.report.stats) != checked:
            self.invalidate()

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
        self.conditions.setText(f"해석 조건…    {s.temperature:g} °C   ·   {s.pitch_mm:g} mm")
        used = self.performance.workers or cores()
        text = f"병렬 작업 {'자동 ' if not self.performance.workers else ''}{min(used, cores()):,}개"
        self.machine.setText(text + ("   ·   GPU 분해 사용" if self.performance.gpu else ""))

    def settings_dialog(self):
        """The dialog of conditions, and a function that returns what is entered in it."""
        dlg = QDialog(self)
        dlg.setWindowTitle("해석 조건")
        layout = QFormLayout(dlg)
        s = self.options
        fields = []
        for name, v, lo, hi in [
            ("도체 온도 (°C)", s.temperature, -273, 1999),
            ("기본 배선 폭 (µm)", s.width_um, 0.01, 10000),
            ("평면 메시 간격 (mm)", s.pitch_mm, 0.001, 10),
        ]:
            box = QDoubleSpinBox()
            box.setDecimals(3)
            box.setRange(lo, hi)
            box.setValue(v)
            box.setSingleStep(0.05 if v < 1 else 1)
            layout.addRow(name, box)
            fields.append(box)
        layout.addRow(
            label(
                "배선과 레이어 모두 폭이 없을 때만 기본 폭 적용\n메시 간격이 작을수록 계산 시간과 메모리 사용량 증가\n재료 온도표 범위를 벗어나면 가까운 끝값 적용"
            )
        )
        layout.addRow(label("성능", "heading"))
        count = QSpinBox()
        count.setAccessibleName("병렬 작업 수")
        count.setRange(0, cores())
        count.setSpecialValueText("자동")
        count.setValue(min(self.performance.workers, cores()))
        layout.addRow("병렬 작업 수", count)
        device = QCheckBox("큰 구리면의 행렬 분해에 NVIDIA GPU 사용 (실험적)")
        device.setChecked(self.performance.gpu and gpu.installed())
        layout.addRow(device)
        verdict = label("선택하기 전에 GPU 확인으로 이 컴퓨터에서 계산되는지 확인하세요.")
        verdict.setWordWrap(True)
        trial = button("GPU 확인", lambda: self.try_gpu(dlg, verdict))
        layout.addRow(trial, verdict)
        if not gpu.installed():
            device.setEnabled(False)
            trial.setEnabled(False)
            verdict.setText(
                "GPU 구성 요소(nvmath-python, CUDA 12)가 없습니다. 설치본에는 들어 있지 않으며, "
                f"Python 환경에서 {gpu.INSTALL} 후 실행하면 선택할 수 있습니다."
            )
        total = memory()[0]
        layout.addRow(
            label(
                f"논리 코어 {cores():,}개   ·   메모리 {total / GIB:,.0f} GB   ·   "
                f"NET당 메시 정점 한도 {limits().vertices:,}개\n"
                "NET은 작업 프로세스에 나누어 계산하고, 남는 코어는 구리면 메시와 대입 계산에 사용\n"
                "병렬 작업 수는 결과를 바꾸지 않으며, 메모리가 부족하면 수를 줄이세요.\n"
                f"GPU 분해는 미지수 {gpu.MINIMUM:,}개 이상인 구리면에 쓰이고, 해를 CPU에서 검산해 "
                "어긋나면 CPU로 다시 계산합니다. 결과는 CPU와 반올림 수준에서 다를 수 있습니다."
            )
        )
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addRow(buttons)
        return dlg, lambda: (
            Settings(*(field.value() for field in fields)),
            Performance(count.value(), device.isChecked()),
        )

    def edit_settings(self):
        dlg, entered = self.settings_dialog()
        if dlg.exec():
            self.apply_settings(*entered())

    def apply_settings(self, options, performance):
        previous = self.options
        self.options, self.performance = options, performance
        if options.temperature != previous.temperature:
            self.drawn = False
        self.refresh_settings()
        if options != previous:
            # The performance settings leave the results as they are.
            self.invalidate()

    def try_gpu(self, dlg, verdict):
        """Solve a small sheet on the GPU in a process of its own, and say how it went."""
        verdict.setText("GPU 확인 중입니다. 처음에는 수십 초가 걸릴 수 있습니다.")
        answer = []
        thread = threading.Thread(target=lambda: answer.append(gpu.examine()), daemon=True)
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
        verdict.setText(answer[0][1] if answer else "GPU 확인 실패")

    def run_calculation(self):
        args = (
            self.board,
            self.src.value(),
            self.dst.value(),
            self.mode.currentText(),
            self.nets.checked.copy(),
            self.options,
        )
        performance = self.performance
        self.start(
            "DCR 계산 중",
            lambda w: calculate(*args, progress=w.update, check=w.check, performance=performance),
            self.finished,
        )

    def finished(self, report):
        self.report = report
        self.result_filter.setCurrentIndex(0)
        self.show_results()
        self.tabs.setCurrentIndex(1)
        self.save.setEnabled(True)
        took = f"   ·   소요 {clock(report.seconds)}"
        if report.workers > 1:
            took += f"   ·   병렬 {report.workers:,}"
        self.status.setText(
            f"도면 기준 추정값   ·   {len(report.stats):,} NET   ·   {report.mode}{took}"
        )
        if self.values.rows:
            self.result_table.setCurrentIndex(self.values.index(0, 0))

    def show_results(self):
        if not self.report:
            return
        unit = self.unit.currentText()
        self.values.headers[1] = f"DCR ({unit})"
        state = self.result_filter.currentText()
        stats = Counter(r.status for r in self.report.rows)
        self.values.notes = {n: v[1] for n, v in self.report.stats.items()}
        visible = self.report.rows
        if self.result_filter.currentIndex():
            visible = [r for r in visible if r.status == state]
        self.values.reset(ResultRows(visible, UNITS[unit]))
        self.result_summary.setText(
            "    ·    ".join(f"{s}  {stats[s]:,}" for s in ("OK", "OPEN", "ERROR"))
        )
        self.note.setText("행을 선택하면 도면 정보와 해석 조건이 표시됩니다.")

    def result_note(self, index):
        if self.report and index.isValid():
            n = self.values.rows[index.row()][0]
            stats, notes = self.report.stats[n]
            counts = (
                f"Trace {stats['traces']:,}   ·   Via {stats['vias']:,}   ·   삼각 요소 {stats['triangles']:,}"
                if stats
                else ""
            )
            self.note.setText(f"{counts}   {notes}".strip()[:280])
            self.note.setToolTip(f"{n}    {counts}    {notes}")

    def save_dialog(self):
        src = self.report.board.path
        proposed = (Path.home() / "Documents" if src == DEMO.resolve() else src.parent) / (
            src.stem + "_DCR.xlsx"
        )
        path, _ = QFileDialog.getSaveFileName(
            self, "전체 결과 저장", str(proposed), "Excel 통합 문서 (*.xlsx)"
        )
        if path:
            self.save_to(path)

    def save_to(self, path):
        report, unit = self.report, self.unit.currentText()
        self.start("Excel 저장 중", lambda w: export(report, path, unit, w.check, w.update), self.saved)

    def saved(self, path):
        self.status.setText(f"저장 완료   ·   {path}")
        self.status.setToolTip(str(path))

    def start(self, text, task, callback):
        if self.worker:
            return
        self.status.setText(text)
        self.status.setToolTip("")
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
        self.worker = Worker(task)
        self.worker.progress.connect(self.update_progress)
        self.worker.finished.connect(self.done)
        self.callback = callback
        self.tick()
        self.clock.start()
        self.worker.start()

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

    def tick(self):
        """Elapsed time, and the remaining time and the end once they can be told."""
        if not self.worker:
            return
        self.elapsed.setText(f"경과 {clock(self.pace.elapsed())}")
        left = self.pace.remaining()
        known = left is not None and not self.worker.halt.is_set()
        if known:
            self.remaining.setText(f"남은 시간 {about(left)}")
            self.arrival.setText(f"완료 예상 {arrival(left)}")
        self.remaining.setVisible(known)
        self.arrival.setVisible(known)
        if self.progress.maximum():
            self.setWindowTitle(f"{self.percent:.0f} %   ·   SPD DC Calculator   {__version__}")

    def stop(self):
        self.worker.halt.set()
        self.cancel.setEnabled(False)
        self.status.setText("진행 중인 단계를 멈추는 중입니다.")

    def done(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        self.clock.stop()
        for widget in (self.progress, self.elapsed, self.remaining, self.arrival, self.cancel):
            widget.hide()
        self.setWindowTitle(f"SPD DC Calculator   {__version__}")
        self.open.setEnabled(True)
        self.demo.setEnabled(True)
        if worker.error:
            self.status.setText("작업 실패")
            if not self.closing:
                QMessageBox.warning(self, "SPD DC Calculator", worker.error)
        elif worker.value is None:
            self.status.setText(f"작업 중지됨   ·   경과 {clock(self.pace.elapsed())}")
        else:
            self.callback(worker.value)
        self.save.setEnabled(bool(self.report))
        self.split.setEnabled(bool(self.board))
        self.summary()
        if self.closing:
            self.close()

    def closeEvent(self, event):
        if self.worker:
            # The window closes by itself once the task has stopped.
            self.closing = True
            self.stop()
            event.ignore()
        else:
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
