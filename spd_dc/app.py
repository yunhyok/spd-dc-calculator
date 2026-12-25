"""Desktop UI for SPD DC Calculator."""

import sys
import time
from collections import Counter
from pathlib import Path

from PySide6.QtCore import QThread, Signal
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
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from spd_dc import __version__
from spd_dc.export import UNITS, export
from spd_dc.measure import MODES, Settings, calculate, plan
from spd_dc.spd import scan
from spd_dc.theme import ICON, apply_theme
from spd_dc.views import Grid, Rows, Terminal, label, panel, row

DEMO = Path(__file__).resolve().with_name("Demo.spd")


class Cancelled(Exception):
    pass


class Worker(QThread):
    progress = Signal(int, str)

    def __init__(self, task):
        super().__init__()
        self.task = task
        self.last = 0.0
        self.value = None
        self.error = ""

    def check(self):
        if self.isInterruptionRequested():
            raise Cancelled()

    def update(self, value, text):
        self.check()
        if time.monotonic() - self.last > 0.08 or value == 100:
            self.progress.emit(value, text)
            self.last = time.monotonic()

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
        self.board = self.report = self.worker = None
        self.options = Settings()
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
        self.progress = QProgressBar()
        self.progress.setFixedHeight(5)
        self.progress.setTextVisible(False)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.status = label("시작하려면 예제 열기 또는 SPD 열기   ·   Ctrl+O")
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.cancel = button("중지", self.stop)
        self.cancel.hide()
        self.save = button("Excel 저장…", self.save_dialog)
        self.calc = button("DCR 계산", self.run_calculation, True)
        bottom = row(self.status, self.cancel, self.save, self.calc)
        bottom.setStretch(0, 1)
        self.save.setMinimumWidth(126)
        self.calc.setMinimumWidth(138)
        layout.addLayout(bottom)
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
        self.replan()
        if board.path == DEMO.resolve():
            self.select_visible()
        self.status.setText("도면 로드 완료   ·   NET 체크 또는 여러 행 선택 후 Space")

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

    def edit_settings(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("해석 조건")
        layout = QFormLayout(dlg)
        s = self.options
        fields = []
        for name, v, lo, hi in [
            ("도체 온도 (°C)", s.temperature, -100, 500),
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
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addRow(buttons)
        if dlg.exec():
            self.options = Settings(*(field.value() for field in fields))
            self.refresh_settings()
            if self.options != s:
                self.invalidate()

    def run_calculation(self):
        args = (
            self.board,
            self.src.value(),
            self.dst.value(),
            self.mode.currentText(),
            self.nets.checked.copy(),
            self.options,
        )
        self.start(
            "DCR 계산 중", lambda w: calculate(*args, progress=w.update, check=w.check), self.finished
        )

    def finished(self, report):
        self.report = report
        self.result_filter.setCurrentIndex(0)
        self.show_results()
        self.tabs.setCurrentIndex(1)
        self.save.setEnabled(True)
        self.status.setText(f"도면 기준 추정값   ·   {len(report.stats):,} NET   ·   {report.mode}")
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
        self.progress.setRange(0, 0)
        self.progress.show()
        self.cancel.setEnabled(True)
        self.cancel.show()
        for widget in (self.demo, self.open, self.split, self.calc, self.save):
            widget.setEnabled(False)
        self.worker = Worker(task)
        self.worker.progress.connect(self.update_progress)
        self.worker.finished.connect(self.done)
        self.callback = callback
        self.worker.start()

    def update_progress(self, percent, text):
        self.progress.setRange(0, 100)
        self.progress.setValue(percent)
        self.status.setText(text)

    def stop(self):
        self.worker.requestInterruption()
        self.cancel.setEnabled(False)
        self.status.setText("현재 계산 단계가 끝나면 중지합니다.")

    def done(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        self.progress.hide()
        self.cancel.hide()
        self.open.setEnabled(True)
        self.demo.setEnabled(True)
        if worker.error:
            self.status.setText("작업 실패")
            QMessageBox.warning(self, "SPD DC Calculator", worker.error)
        elif worker.value is None:
            self.status.setText("작업 중지됨")
        else:
            self.callback(worker.value)
        self.save.setEnabled(bool(self.report))
        self.split.setEnabled(bool(self.board))
        self.summary()

    def closeEvent(self, event):
        if self.worker:
            self.stop()
            event.ignore()
        else:
            event.accept()


def main():
    app = QApplication(sys.argv)
    apply_theme(app)
    window = Window()
    window.show()
    if len(sys.argv) > 1 and sys.argv[1].lower().endswith(".spd"):
        window.load(sys.argv[1])
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
