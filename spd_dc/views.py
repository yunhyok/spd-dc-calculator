"""Qt views shared by NET selection, pin filtering, and measurement output."""

from math import isfinite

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
    QInputDialog,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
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


class FinishDialog(QDialog):
    def __init__(self, parent, widths, layers, settings):
        super().__init__(parent)
        self.setWindowTitle("정밀 해석  ·  배선 단면 설정")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 16)
        layout.setSpacing(10)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.fields = self._tab(
            "Finish 선폭",
            "같은 도면 선폭에는 모든 층에서 같은 값을 적용합니다.\n"
            "빈칸은 도면값을 사용합니다. 사다리꼴은 넓은 면 기준입니다.",
            ["도면 선폭 (µm)", "Finish 선폭 (µm)"],
            {w: [f"{w:.12g}"] for w in widths},
            dict(settings.finish_um),
        )
        self.angle_fields = self._tab(
            "단면 각도  ·  Trapezoidal Angle",
            "배선에만 적용합니다. 수직 단면은 90°입니다.\n"
            "빈칸은 도면 각도를 사용합니다. 도면에 각도가 없으면 90°를 씁니다.",
            ["도체층", "도면 각도 (°)", "적용 각도 (°)"],
            {
                name: [name, f"{layer.trace_angle:g}" if layer.trace_angle is not None else "90 (기본)"]
                for name, layer in layers.items()
            },
            dict(settings.angles_deg),
        )
        self.error = label("")
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #ffaaa5")
        self.error.hide()
        layout.addWidget(self.error)
        clear = QPushButton("이 탭 초기화")
        clear.setAutoDefault(False)
        clear.clicked.connect(self.clear_tab)
        fill = QPushButton("전체 층에 입력…")
        fill.setAutoDefault(False)
        fill.clicked.connect(self.fill_angles)
        fill.hide()
        self.tabs.currentChanged.connect(lambda index: fill.setVisible(index == 1))
        buttons = QDialogButtonBox()
        apply = buttons.addButton("적용", QDialogButtonBox.ButtonRole.AcceptRole)
        apply.setObjectName("primary")
        buttons.addButton("취소", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addLayout(row(clear, fill, None, buttons))
        # Only once the button is in the dialog, as in Picker: Enter stopped applying after a click.
        apply.setDefault(True)
        first = self.fields[widths[0]]
        first.setFocus()
        height = 194 + (first.sizeHint().height() + 4) * min(12, max(len(widths), len(layers)))
        screen = self.screen().availableGeometry()
        self.resize(min(540, screen.width() - 32), min(height, screen.height() - 80))

    def _tab(self, title, hint, headers, rows, previous):
        page = QWidget()
        self.tabs.addTab(page, title)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 10, 0, 0)
        text = label(hint)
        text.setWordWrap(True)
        layout.addWidget(text)
        table = QTableWidget(len(rows), len(headers))
        table.setAccessibleName(title)
        table.setHorizontalHeaderLabels(headers)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        if len(headers) == 3:
            # Leave most of the row for layer names, which can include the stackup description.
            table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
            table.setColumnWidth(2, 144)
        table.setWordWrap(False)
        table.verticalHeader().hide()
        table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        # Tab goes to the next field. The table would take it and the value typed next would be lost.
        table.setTabKeyNavigation(False)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setShowGrid(False)
        table.setAlternatingRowColors(True)
        layout.addWidget(table, 1)
        fields = {}
        for i, (key, values) in enumerate(rows.items()):
            for j, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                item.setToolTip(value)
                table.setItem(i, j, item)
            edit = QLineEdit()
            edit.setAccessibleName(f"{values[0]} · {headers[-1]}")
            edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
            edit.setPlaceholderText("도면값 사용")
            edit.setClearButtonEnabled(True)
            if key in previous:
                edit.setText(str(previous[key]).removesuffix(".0"))
            table.setCellWidget(i, len(headers) - 1, edit)
            if not i:
                table.verticalHeader().setDefaultSectionSize(edit.sizeHint().height() + 4)
            fields[key] = edit
        return fields

    def clear_tab(self):
        fields = self.angle_fields if self.tabs.currentIndex() else self.fields
        for edit in fields.values():
            edit.clear()
        self.error.hide()

    def fill_angles(self):
        value, ok = QInputDialog.getDouble(
            self, "전체 층에 입력", "배선 단면 각도 (°)", 90, 0.001, 179.999, 3
        )
        if ok:
            for edit in self.angle_fields.values():
                edit.setText(f"{value:g}")
            self.error.hide()

    def accept(self):
        pairs = []
        for tab, fields in enumerate((self.fields, self.angle_fields)):
            values = []
            for key, edit in fields.items():
                text = edit.text().strip()
                if not text:
                    continue
                try:
                    value = float(text)
                    if not isfinite(value) or value <= 0 or "_" in text or (tab and value >= 180):
                        raise ValueError
                except ValueError:
                    self.tabs.setCurrentIndex(tab)
                    self.error.setText(
                        f"{key}  ·  0°보다 크고 180°보다 작은 각도를 입력하거나 비워 주세요."
                        if tab
                        else f"{key:.12g} µm 행에 0보다 큰 선폭을 입력하거나 비워 주세요."
                    )
                    self.error.show()
                    edit.setFocus()
                    edit.selectAll()
                    return
                if tab or value != key:
                    values.append((key, value))
            pairs.append(tuple(values))
        self.finish_um, self.angles_deg = pairs
        super().accept()


class Rows(QAbstractTableModel):
    changed = Signal()

    def __init__(self, headers, selectable=False, *, note_key=None):
        super().__init__()
        self.headers = headers
        self.selectable = selectable
        self.note_key = note_key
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
        if role in (Role.ToolTipRole, Role.AccessibleDescriptionRole):
            note = self.notes.get(self.note_key(index.row()) if self.note_key else key)
            return f"{cells[col]}\n{note}" if note else str(cells[col])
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
    def __init__(self, model, widths, least=176):
        super().__init__()
        self.least = least  # of the first column, which takes the room the others leave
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
        self.set_widths(widths)
        self.doubleClicked.connect(self.toggle)

    def set_widths(self, widths):
        self.detail_width = sum(widths)
        for j, w in enumerate(widths, 1):
            self.setColumnWidth(j, w)
        self.setColumnWidth(0, max(self.least, self.viewport().width() - self.detail_width))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setColumnWidth(0, max(self.least, self.viewport().width() - self.detail_width))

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


class Picker(QDialog):
    def __init__(self, parent, chosen, data, headers, widths, *, components=False):
        super().__init__(parent)
        self.setWindowTitle(f"{parent.title} · Component 선택" if components else "측정 핀 선택")
        self.resize(640 if components else 510, 490)
        layout = QVBoxLayout(self)
        if components:
            layout.addWidget(label("같은 쪽에 연결할 Component를 선택하세요.", "heading"))
            tip = label(
                "복수 선택 시 각 NET에 연결된 모든 RefDes와 핀을 사용합니다. "
                "Lumped는 한 단자로 묶고, Multiple은 핀별로 계산합니다."
            )
            tip.setWordWrap(True)
            layout.addWidget(tip)
        search = QLineEdit()
        search.setPlaceholderText("Component 또는 RefDes 검색" if components else "핀 또는 NET 검색")
        search.setAccessibleName(search.placeholderText())
        search.setClearButtonEnabled(True)
        model = self.model = Rows(headers, True)
        model.checked = set(chosen)

        def filter_rows(text):
            query = text.strip().casefold()
            if not components:
                model.reset([r for r in data if query in " ".join(r).casefold()])
                return
            rows = []
            for name, refs, nets, pins in data:
                # A single part type can have thousands of RefDes. Show the actual search hit.
                sample = refs[:2]
                if query not in name.casefold():
                    sample = [r for r in refs if query in r.casefold()][:2]
                    if not sample:
                        continue
                summary = ", ".join(sample)
                remaining = len(refs) - len(sample)
                if remaining:
                    summary += f" 외 {remaining:,}개"
                rows.append((name, summary, nets, pins))
            model.reset(rows)

        filter_rows("")
        search.textChanged.connect(filter_rows)
        select = QPushButton("표시 항목 선택" if components else "표시 핀 선택")
        select.clicked.connect(lambda: model.mark(range(len(model.rows)), True))
        clear = QPushButton("모두 해제")
        clear.clicked.connect(lambda: (model.checked.clear(), model.refresh()))
        status = label("")
        layout.addLayout(row(search, select, clear))
        layout.addWidget(Grid(model, widths))
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        apply = buttons.button(QDialogButtonBox.StandardButton.Ok)
        apply.setText("적용")
        apply.setObjectName("primary")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("취소")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addLayout(row(status, None, buttons))
        # Only once the button is in the dialog: one that was made the default before that is
        # unknown to the dialog, and Enter then presses the first button, which selects all rows.
        apply.setDefault(True)

        def update():
            count = len(model.checked)
            apply.setEnabled(bool(count) or not components)
            if components:
                hidden = count - sum(r[0] in model.checked for r in model.rows)
                status.setText(
                    f"선택 {count:,}개" + (f"  ·  검색 외 {hidden:,}개 포함" if hidden else "")
                )
            else:
                status.setText(f"{count:,}개 선택" if count else "전체 핀 사용")

        model.changed.connect(update)
        model.modelReset.connect(update)
        update()


class Terminal(QFrame):
    changed = Signal()

    def __init__(self, title):
        super().__init__()
        self.setObjectName("panel")
        self.board = None
        self.title = title
        self.pins = ()
        layout = QGridLayout(self)
        self.multi = QPushButton("복수 선택…")
        self.multi.setAccessibleName(f"{title} Component 복수 선택")
        self.multi.setToolTip("여러 Component의 연결 핀을 NET별로 함께 측정")
        self.multi.clicked.connect(self.choose_components)
        layout.addLayout(row(label(title, "heading"), None, self.multi), 0, 0, 1, 2)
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
        if isinstance(component, tuple):
            summary = f"{len(component):,}개 · {', '.join(component[:3])}"
            if len(component) > 3:
                summary += " …"
            self.component.insertItem(0, summary, component)
            self.component.setCurrentIndex(0)
        else:
            self.component.setCurrentText(component)
        self.component.blockSignals(False)
        self.refs()

    def restore(self, board, saved):
        if not isinstance(saved, dict):
            return False
        component, ref = saved.get("component"), saved.get("ref")
        pins, combine = saved.get("pins"), saved.get("combine")
        if isinstance(component, (list, tuple)):
            if ref != "" or pins not in ([], ()) or combine is not False:
                return False
            try:
                port = Port(tuple(component))
            except ValueError:
                return False
            if not all(name in board.components for name in port.names):
                return False
            self.load(board, port.names)
            return True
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
        names = self.component.currentData()
        refs = {} if names else self.board.components[self.component.currentText()]
        tip = "\n".join(names[:10]) if names else self.component.currentText()
        if names and len(names) > 10:
            tip += f"\n외 {len(names) - 10:,}개 · 복수 선택에서 전체 목록 확인"
        self.component.setToolTip(tip)
        self.ref.blockSignals(True)
        self.ref.clear()
        self.ref.setEnabled(not names)
        if names:
            self.ref.addItem("전체 · NET별 자동", "")
        elif len(refs) > 1:
            self.ref.addItem(f"전체 · RefDes별 ({len(refs):,})", "")
            self.ref.addItem("전체 · 하나로 묶기", None)
        for ref in sorted(refs):
            layer = self.board.placements.get(ref, "")
            side = layer.split("$")[-1]
            self.ref.addItem(f"{ref}  ·  {side}" if side else ref, ref)
            if layer:
                self.ref.setItemData(self.ref.count() - 1, f"{ref} · {layer}", Role.ToolTipRole)
        self.ref.blockSignals(False)
        self.update_pins()

    def update_pins(self):
        self.pins = ()
        self.ref.setToolTip(self.ref.currentText())
        self.select.setText("전체 핀 · 선택…" if self.ref.currentData() else "전체 연결 핀")
        self.select.setEnabled(bool(self.ref.currentData()))
        self.select.setToolTip(
            "각 NET에 연결된 전체 핀 사용"
            if self.component.currentData()
            else "RefDes 한 개를 지정하면 개별 핀 선택 가능"
        )
        self.changed.emit()

    def choose_components(self):
        selected = self.value().names
        data = []
        for name, refs in sorted(self.board.components.items()):
            nets = {net for group in refs.values() for net in group}
            pins = sum(len(p) for group in refs.values() for p in group.values())
            data.append((name, sorted(refs), f"{len(nets):,}", f"{pins:,}"))
        dialog = Picker(
            self,
            selected,
            data,
            ["Component", "RefDes", "NET 수", "핀 수"],
            [200, 76, 76],
            components=True,
        )
        if dialog.exec():
            names = tuple(sorted(dialog.model.checked))
            if names and names != selected:
                self.load(self.board, names if len(names) > 1 else names[0])
        dialog.deleteLater()

    def choose(self):
        component, ref = self.component.currentText(), self.ref.currentData()
        nets = self.board.components[component][ref]
        data = [(pin.name, n) for n, pins in nets.items() for pin in pins]
        dialog = Picker(self, self.pins, data, ["핀", "NET"], [290])
        if dialog.exec():
            self.set_pins(dialog.model.checked)
        dialog.deleteLater()

    def set_pins(self, pins):
        self.pins = tuple(sorted(pins))
        self.select.setText(f"{len(self.pins):,}개 선택 · 변경…" if self.pins else "전체 핀 · 선택…")
        self.changed.emit()

    def value(self):
        if names := self.component.currentData():
            return Port(tuple(names))
        key = self.ref.currentData()
        return Port(self.component.currentText(), key or "", self.pins, key is None)
