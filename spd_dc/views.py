"""Qt views shared by NET selection, pin filtering, and measurement output."""

from PySide6.QtCore import QAbstractTableModel, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableView,
    QVBoxLayout,
)

from .measure import Port

Role = Qt.ItemDataRole
Check = Qt.CheckState


def label(text, style="muted"):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    item.setObjectName(style)
    return item


def panel():
    item = QFrame()
    item.setObjectName("panel")
    return item


def row(*items):
    layout = QHBoxLayout()
    for widget in items:
        if widget is None:
            layout.addStretch()
        else:
            layout.addWidget(widget)
    return layout


class Rows(QAbstractTableModel):
    changed = Signal()

    def __init__(self, headers, selectable=False):
        super().__init__()
        self.headers = headers
        self.selectable = selectable
        self.rows = []
        self.checked = set()
        self.disabled = set()
        self.notes = {}

    def reset(self, data):
        self.beginResetModel()
        self.rows = data
        self.endResetModel()

    def rowCount(self, parent=None):
        return len(self.rows)

    def columnCount(self, parent=None):
        return len(self.headers)

    def headerData(self, section, orientation, role=Role.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Role.DisplayRole:
            return self.headers[section]

    def data(self, index, role=Role.DisplayRole):
        if not index.isValid():
            return
        cells = self.rows[index.row()]
        key, col = cells[0], index.column()
        if role == Role.DisplayRole:
            v = cells[col]
            if isinstance(v, float):
                return f"{v:.10g}"
            return v
        if role == Role.CheckStateRole and self.selectable and col == 0 and key not in self.disabled:
            return Check.Checked if key in self.checked else Check.Unchecked
        if role == Role.TextAlignmentRole:
            return int(
                Qt.AlignmentFlag.AlignCenter
                if col
                else Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
            )
        if role == Role.ToolTipRole:
            return self.notes.get(key) or str(cells[col])
        if role == Role.ForegroundRole:
            if key in self.disabled:
                return QColor("#99a3b0")
            if cells[col] in ("ERROR", "OPEN"):
                return QColor("#ff9e91")
            if cells[col] == "OK":
                return QColor("#82d4ab")
            if isinstance(cells[col], float) or cells[col] == "PWR":
                return QColor("#a6ceff")

    def flags(self, index):
        flags = super().flags(index)
        if self.selectable and index.column() == 0 and self.rows[index.row()][0] not in self.disabled:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Role.EditRole):
        if role != Role.CheckStateRole or index.column() or not self.selectable:
            return False
        self.mark([index.row()], Check(value) == Check.Checked)
        return True

    def mark(self, indices, enabled):
        keys = {self.rows[i][0] for i in indices} - self.disabled
        if enabled:
            self.checked.update(keys)
        else:
            self.checked.difference_update(keys)
        self.refresh()

    def refresh(self):
        if self.rows:
            self.dataChanged.emit(
                self.index(0, 0), self.index(len(self.rows) - 1, 0), [Role.CheckStateRole]
            )
        self.changed.emit()


class Grid(QTableView):
    def __init__(self, model, widths):
        super().__init__()
        self.setModel(model)
        self.setShowGrid(False)
        self.setAlternatingRowColors(True)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(30)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setWordWrap(False)
        head = self.horizontalHeader()
        head.setMinimumSectionSize(48)
        head.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self.detail_width = sum(widths)
        for j, w in enumerate(widths, 1):
            self.setColumnWidth(j, w)
        self.doubleClicked.connect(self.toggle)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setColumnWidth(0, max(176, self.viewport().width() - self.detail_width))

    def toggle(self, index):
        model = self.model()
        if model.selectable and index.isValid():
            model.mark([index.row()], model.rows[index.row()][0] not in model.checked)

    def keyPressEvent(self, event):
        model = self.model()
        if event.key() == Qt.Key.Key_Space and model.selectable:
            selected = [i.row() for i in self.selectionModel().selectedRows()]
            # Rows that cannot be checked must not keep the others from being unchecked.
            keys = {model.rows[i][0] for i in selected} - model.disabled
            model.mark(selected, not keys <= model.checked)
        else:
            super().keyPressEvent(event)


class Pins(QDialog):
    def __init__(self, parent, nets, chosen):
        super().__init__(parent)
        self.setWindowTitle("측정 핀 선택")
        self.resize(510, 510)
        layout = QVBoxLayout(self)
        search = QLineEdit()
        search.setPlaceholderText("핀 또는 NET 검색")
        search.setClearButtonEnabled(True)
        model = self.model = Rows(["핀", "NET"], True)
        model.checked = set(chosen)
        data = [(pin.name, n) for n, pins in nets.items() for pin in pins]
        model.reset(data)
        search.textChanged.connect(
            lambda s: model.reset([r for r in data if s.casefold() in " ".join(r).casefold()])
        )
        select = QPushButton("표시 핀 선택")
        select.clicked.connect(lambda: model.mark(range(len(model.rows)), True))
        clear = QPushButton("선택 해제")
        clear.clicked.connect(lambda: (model.checked.clear(), model.refresh()))
        status = label("")
        model.changed.connect(
            lambda: status.setText(
                f"{len(model.checked):,}개 선택" if model.checked else "전체 핀 사용"
            )
        )
        model.refresh()
        layout.addLayout(row(search, select, clear))
        layout.addWidget(Grid(model, [290]))
        layout.addWidget(status)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class Terminal(QFrame):
    changed = Signal()

    def __init__(self, title):
        super().__init__()
        self.setObjectName("panel")
        self.board = None
        self.pins = ()
        layout = QGridLayout(self)
        layout.addWidget(label(title, "heading"), 0, 0, 1, 2)
        self.component, self.ref = QComboBox(), QComboBox()
        self.select = QPushButton("전체 핀")
        self.select.clicked.connect(self.choose)
        for i, (key, widget) in enumerate(
            [("Component", self.component), ("RefDes", self.ref), ("Pins", self.select)], 1
        ):
            layout.addWidget(label(key), i, 0)
            layout.addWidget(widget, i, 1)
            if isinstance(widget, QComboBox):
                widget.setSizeAdjustPolicy(
                    QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
                )
                widget.setMinimumContentsLength(10)
        layout.setColumnStretch(1, 1)
        self.component.setAccessibleName(f"{title} Component")
        self.ref.setAccessibleName(f"{title} RefDes")
        self.component.currentIndexChanged.connect(self.refs)
        self.ref.currentIndexChanged.connect(self.update_pins)

    def load(self, board, component):
        self.board = board
        self.component.blockSignals(True)
        self.component.clear()
        self.component.addItems(sorted(board.components))
        self.component.setCurrentText(component)
        self.component.blockSignals(False)
        self.refs()

    def restore(self, board, saved):
        if not isinstance(saved, dict):
            return False
        component, ref = saved.get("component"), saved.get("ref")
        pins, combine = saved.get("pins"), saved.get("combine")
        if not isinstance(component, str) or component not in board.components:
            return False
        refs = board.components[component]
        if not isinstance(pins, (list, tuple)) or not all(isinstance(pin, str) for pin in pins):
            return False
        if not isinstance(ref, str) or not isinstance(combine, bool):
            return False
        if ref:
            if combine or ref not in refs:
                return False
            if pins and not set(pins) <= {p.name for group in refs[ref].values() for p in group}:
                return False
        elif len(refs) < 2 or pins:
            return False
        self.load(board, component)
        self.ref.setCurrentIndex(self.ref.findData(ref) if ref else int(combine))
        if pins:
            self.set_pins(pins)
        return True

    def refs(self):
        refs = self.board.components[self.component.currentText()]
        self.component.setToolTip(self.component.currentText())
        self.ref.blockSignals(True)
        self.ref.clear()
        if len(refs) > 1:
            self.ref.addItem(f"전체 · RefDes별 ({len(refs):,})", "")
            self.ref.addItem("전체 · 하나로 묶기", None)
        for ref in sorted(refs):
            self.ref.addItem(ref, ref)
        self.ref.blockSignals(False)
        self.update_pins()

    def update_pins(self):
        self.pins = ()
        self.ref.setToolTip(self.ref.currentText())
        self.select.setText("전체 핀 · 선택…" if self.ref.currentData() else "전체 연결 핀")
        self.select.setEnabled(bool(self.ref.currentData()))
        self.select.setToolTip("RefDes 한 개를 지정하면 개별 핀 선택 가능")
        self.changed.emit()

    def choose(self):
        component, ref = self.component.currentText(), self.ref.currentData()
        dialog = Pins(self, self.board.components[component][ref], self.pins)
        if dialog.exec():
            self.set_pins(dialog.model.checked)

    def set_pins(self, pins):
        self.pins = tuple(sorted(pins))
        self.select.setText(f"{len(self.pins):,}개 선택 · 변경…" if self.pins else "전체 핀 · 선택…")
        self.changed.emit()

    def value(self):
        key = self.ref.currentData()
        return Port(self.component.currentText(), key or "", self.pins, key is None)
