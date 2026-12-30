"""Choose, edit and validate per-drawing SPICE models and independent relay states."""

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QInputDialog,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
)

from . import library, preferences, profiles, spice
from .app import Worker, button
from .profiles import ROLES, Device, State
from .views import Grid, Rows, label, panel, row

ORIGINAL = Device("일반", (State("기본", source="spd"),))


def field(title):
    edit = QLineEdit()
    edit.setPlaceholderText(title)
    edit.setAccessibleName(title)
    edit.setClearButtonEnabled(True)
    return edit


def combo(title):
    box = QComboBox()
    box.setAccessibleName(title)
    box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    box.setMinimumContentsLength(6)
    return box


def slim(text="", style="muted"):
    item = label(text, style)
    item.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return item


def card():
    box = panel()
    layout = QVBoxLayout(box)
    layout.setContentsMargins(10, 6, 10, 6)
    layout.setSpacing(4)
    return box, layout


def embedded(lines):
    blocks = {}
    current = None
    for line in lines:
        fields = line.split(None, 2)
        key = fields[0].casefold() if fields else ""
        if key == ".partialckt" and len(fields) > 1:
            current = blocks[fields[1].casefold()] = []
        if current is not None:
            current.append(line)
        if key in (".endpartialckt", ".endp"):
            current = None
    return blocks


class ModelDialog(QDialog):
    def __init__(self, parent, board, cache=None, *, example=False):
        super().__init__(parent)
        self.setWindowTitle(f"SPICE 모델 및 스위치   ·   {board.path.name}")
        self.board = board
        self.example = example
        self.result_board = None
        self.changes = board.assignments.copy()
        self.originals = board.topology.models
        self.blocks = embedded(board.spice_lines)
        self.target = None
        self.worker = None
        self.closing = False
        self.library = cache
        self.folder = cache[0] if cache else preferences.read().get("library_folder", "")
        if not isinstance(self.folder, str):
            self.folder = ""
        self.names = sorted(
            board.components, key=lambda name: (name not in self.changes, name.casefold())
        )
        self.index = {k: (k + " " + " ".join(board.components[k])).casefold() for k in self.names}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(9)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        split = QSplitter()
        split.setHandleWidth(9)
        split.setChildrenCollapsible(False)
        split.addWidget(self.targets())
        right = QSplitter(Qt.Orientation.Vertical)
        right.setChildrenCollapsible(False)
        right.setHandleWidth(9)
        right.addWidget(self.catalog())
        right.addWidget(self.model_editor())
        right.setSizes([235, 390])
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        split.setSizes([340, 756])
        scroll.setWidget(split)
        outer.addWidget(scroll)
        self.note = slim()
        self.apply = button("예제에만 적용" if example else "계산에 적용", self.accept, True)
        actions = row(self.note, button("취소", self.reject), self.apply)
        actions.setStretch(0, 1)
        outer.addLayout(actions)
        for b in self.findChildren(QPushButton):
            b.setAutoDefault(False)
        self.setMinimumSize(700, 420)
        screen = self.screen().availableGeometry()
        self.resize(min(1140, screen.width() - 32), min(766, screen.height() - 64))
        self.filter_components()
        self.refresh_library()
        self.message(
            "스위치 조합 예제는 다시 열면 기본 상태로 돌아갑니다."
            if example
            else "변경 내용은 이 도면의 계산 설정에만 저장됩니다. 원본 SPD와 라이브러리는 유지됩니다."
        )
        if self.folder and cache is None:
            self.scan_folder(self.folder)

    def message(self, text, error=False):
        self.note.setStyleSheet("color:#ffab9d" if error else "")
        self.note.setText(text)
        self.note.setToolTip(text)

    def targets(self):
        box, layout = card()
        box.setMinimumWidth(278)
        layout.addLayout(
            row(label("대상 부품", "heading"), None, label(f"Component {len(self.names):,}개"))
        )
        self.find_part = field("Component 또는 RefDes 검색")
        self.find_part.textChanged.connect(self.filter_components)
        layout.addWidget(self.find_part)
        self.parts = Rows(["Component", "역할", "모델"])
        self.components = Grid(self.parts, [63, 66], least=100)
        self.components.setAccessibleName("대상 부품")
        self.components.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.components.selectionModel().currentRowChanged.connect(self.choose)
        layout.addWidget(self.components, 3)
        self.ref_title = label("RefDes", "heading")
        layout.addWidget(self.ref_title)
        self.find_ref = field("RefDes 검색")
        self.find_ref.textChanged.connect(self.refresh_refs)
        layout.addWidget(self.find_ref)
        self.refs = Rows(["RefDes", "계산 상태"])
        self.refs_view = Grid(self.refs, [110], least=108)
        self.refs_view.setAccessibleName("실장 부품별 상태")
        layout.addWidget(self.refs_view, 2)
        self.choice = combo("선택한 RefDes에 지정할 상태")
        self.set_fixed = button("선택에 지정", self.fix_refs)
        controls = row(self.choice, self.set_fixed)
        controls.setStretch(0, 1)
        layout.addLayout(controls)
        tip = label("Ctrl·Shift로 여러 행 선택. ‘모든 조합’은 RefDes마다 독립적으로 계산합니다.")
        tip.setWordWrap(True)
        layout.addWidget(tip)
        return box

    def catalog(self):
        box, layout = card()
        box.setMinimumWidth(452)
        self.browse = button("폴더 지정…", self.pick_folder)
        self.refresh = button("새로고침", self.rescan)
        self.folder_text = slim()
        header = row(label("모델 라이브러리", "heading"), self.folder_text, self.browse, self.refresh)
        header.setStretch(1, 1)
        layout.addLayout(header)
        self.query = field("모델명 · 폴더 · 파일명 · 주석 검색")
        self.query.textChanged.connect(self.filter_library)
        self.query.returnPressed.connect(self.use_entry)
        self.found = label("")
        self.use = button("선택 불러오기", self.use_entry)
        layout.addLayout(row(self.query, self.found, self.use))
        self.files = Rows(["모델명", "핀", "파일"], note_key=lambda i: i)
        self.results = Grid(self.files, [48, 232], least=120)
        self.results.setAccessibleName("SPICE 라이브러리 검색 결과")
        self.results.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.results.setMinimumHeight(66)
        self.results.doubleClicked.connect(self.use_entry)
        layout.addWidget(self.results)
        return box

    def model_editor(self):
        self.editor_box, layout = card()
        self.title = slim("", "heading")
        self.role = combo("부품 역할")
        self.role.addItems(ROLES)
        self.role.currentIndexChanged.connect(self.change_role)
        heading = row(self.title, label("역할"), self.role, button("부품 초기화", self.reset_device))
        heading.setStretch(0, 1)
        layout.addLayout(heading)
        self.states = combo("상태별 모델")
        self.states.currentIndexChanged.connect(self.choose_state)
        self.add = button("+ 상태", self.add_state)
        self.rename = button("이름 변경", self.rename_state)
        self.remove = button("상태 삭제", self.remove_state)
        switches = row(label("상태"), self.states, self.add, self.rename, self.remove)
        switches.setStretch(1, 1)
        layout.addLayout(switches)
        self.pin_info = slim("", "accent")
        layout.addWidget(self.pin_info)
        self.definition = combo("파일 안의 회로 선택")
        self.definition.currentIndexChanged.connect(self.show_ports)
        self.order = field("도면 핀 순서")
        self.order.setToolTip(
            "모델의 외부 핀 순서에 대응하는 도면 핀을 입력하세요. 지우면 ExtNode 순서를 따릅니다."
        )
        self.order.textChanged.connect(self.show_ports)
        defs = row(label("회로"), self.definition, label("도면 핀 순서"), self.order)
        defs.setStretch(1, 2)
        defs.setStretch(3, 3)
        layout.addLayout(defs)
        self.editor = QPlainTextEdit()
        self.editor.setAccessibleName("SPICE 모델 편집기")
        self.editor.setPlaceholderText(
            "소자 본문 또는 .SUBCKT 회로를 입력하세요.\n예) Rcontact 1 2 40m"
        )
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.editor.setFont(QFont("Consolas", 11))
        self.editor.setTabChangesFocus(True)
        self.editor.setMinimumHeight(72)
        self.editor.textChanged.connect(self.edited)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.update_definitions)
        layout.addWidget(self.editor, 1)
        self.opened = QCheckBox("전체 개방")
        self.opened.setToolTip(
            "이 상태에서는 코일을 포함한 모든 핀을 분리합니다. 누설 저항이나 코일이 있으면 모델로 입력하세요."
        )
        self.opened.toggled.connect(self.show_open)
        self.source = slim()
        footer = row(
            self.opened,
            self.source,
            button("파일 열기…", self.open_file),
            button("모델 삭제", self.clear_model),
            button("검사", self.validate),
        )
        footer.setStretch(1, 1)
        layout.addLayout(footer)
        return self.editor_box

    def description(self, name):
        if device := self.changes.get(name):
            if device.role != ROLES[0]:
                how = f"{len(device.states)}개"
            else:
                how = "개방" if device.states[0].opened else "입력"
            return (name, device.role, how)
        original = self.originals.get(name.casefold())
        return (
            name,
            "일반",
            "미입력" if not original or original.empty else "오류" if original.error else "SPD",
        )

    def filter_components(self):
        self.store()
        term = self.find_part.text().strip().casefold()
        rows = [self.description(k) for k in self.names if term in self.index[k]]
        self.target = None
        self.parts.reset(rows)
        self.editor_box.setEnabled(bool(rows))
        if rows:
            self.components.setCurrentIndex(self.parts.index(0, 0))
        else:
            self.title.setText("검색 결과 없음")
            self.ref_title.setText("RefDes  0개")
            self.refs.reset([])
            self.choice.setEnabled(False)
            self.set_fixed.setEnabled(False)
            self.use.setEnabled(False)

    def choose(self, index):
        if not index.isValid():
            return
        self.store()
        self.target = self.parts.rows[index.row()][0]
        self.target_row = index.row()
        self.original = self.originals.get(self.target.casefold())
        self.pins = profiles.pin_order(self.board.components[self.target], self.original)
        self.title.setText(self.target)
        self.title.setToolTip(self.target)
        self.device = self.changes.get(self.target, ORIGINAL)
        with QSignalBlocker(self.find_ref):
            self.find_ref.clear()
        self.use.setEnabled(bool(getattr(self, "matches", [])))
        self.display(0)

    def store(self):
        if not self.target:
            return
        self.flush()
        if self.device == ORIGINAL:
            self.changes.pop(self.target, None)
        else:
            self.changes[self.target] = self.device
        self.parts.rows[self.target_row] = self.description(self.target)
        self.parts.dataChanged.emit(
            self.parts.index(self.target_row, 0), self.parts.index(self.target_row, 2)
        )

    def display(self, index):
        switching = self.device.role != ROLES[0]
        with QSignalBlocker(self.role), QSignalBlocker(self.states):
            self.role.setCurrentText(self.device.role)
            self.states.clear()
            self.choice.clear()
            self.choice.addItem("모든 조합", None)
            for state in self.device.states:
                self.states.addItem(state.label)
                self.choice.addItem(state.label, state.label)
            self.states.setCurrentIndex(index)
        for w in (self.add, self.rename, self.choice, self.set_fixed, self.states):
            w.setEnabled(switching)
        self.remove.setEnabled(switching and len(self.device.states) > 1)
        self.refresh_refs()
        self.current = index
        self.set_model(self.device.states[index])

    def refresh_refs(self):
        if not self.target:
            return
        term = self.find_ref.text().strip().casefold()
        refs = self.board.components[self.target]
        default = "모든 조합" if self.device.role != ROLES[0] else "기본"
        rows = [(r, self.device.fixed.get(r, default)) for r in sorted(refs) if term in r.casefold()]
        self.refs.reset(rows)
        self.ref_title.setText(f"RefDes  {len(rows):,}개   ·   고정 {len(self.device.fixed):,}개")

    def fix_refs(self):
        selected = self.refs_view.selectionModel().selectedRows()
        if not selected:
            self.message("먼저 상태를 지정할 RefDes 행을 선택하세요.", True)
            return
        fixed = self.device.fixed.copy()
        for index in selected:
            ref = self.refs.rows[index.row()][0]
            if value := self.choice.currentData():
                fixed[ref] = value
            else:
                fixed.pop(ref, None)
        self.device = replace(self.device, fixed=fixed)
        self.refresh_refs()
        self.message(f"RefDes {len(selected):,}개에 {self.choice.currentText()} 지정")

    def reset_device(self):
        self.device = ORIGINAL
        self.display(0)
        self.store()
        self.message("선택한 부품의 모든 상태와 고정 조건을 지우고 원본 SPD 모델로 복원했습니다.")

    def change_role(self):
        self.flush()
        role = self.role.currentText()
        old = self.device
        if role == ROLES[0]:
            if (
                len(old.states) > 1
                and QMessageBox.question(
                    self,
                    "일반 부품으로 변경",
                    "현재 상태의 모델만 남기고 나머지 상태와 RefDes 고정을 해제할까요?",
                )
                != QMessageBox.StandardButton.Yes
            ):
                with QSignalBlocker(self.role):
                    self.role.setCurrentText(old.role)
                return
            self.device = Device(role, (replace(old.states[self.current], label="기본"),))
            self.display(0)
        elif old.role == ROLES[0]:
            self.device = Device(role, (replace(old.states[0], label="ON"), State("OFF")))
            self.display(0)
            self.message(
                "ON과 OFF의 모델을 각각 지정하세요. 접점이 모두 열리면 ‘전체 개방’을 선택하세요."
            )
        else:
            self.device = replace(old, role=role)
        self.store()

    def choose_state(self, index):
        if index >= 0:
            self.flush()
            self.current = index
            self.set_model(self.device.states[index])

    def add_state(self):
        name, ok = QInputDialog.getText(self, "상태 추가", "새 상태 이름")
        if ok:
            self.change_name(name, True)

    def rename_state(self):
        name, ok = QInputDialog.getText(
            self, "상태 이름 변경", "상태 이름", text=self.states.currentText()
        )
        if ok:
            self.change_name(name, False)

    def change_name(self, name, add):
        name = name.strip()
        self.flush()
        states = list(self.device.states)
        if name == "모든 조합":
            self.message("‘모든 조합’은 상태를 고정하지 않을 때 사용하는 이름입니다.", True)
            return
        if not name or any(
            s.label.casefold() == name.casefold()
            for i, s in enumerate(states)
            if add or i != self.current
        ):
            self.message("비어 있거나 이미 사용 중인 상태 이름입니다.", True)
            return
        fixed = self.device.fixed
        if add:
            states.append(State(name))
        else:
            old = states[self.current]
            states[self.current] = replace(old, label=name)
            fixed = {ref: name if v == old.label else v for ref, v in fixed.items()}
        self.device = replace(self.device, states=tuple(states), fixed=fixed)
        self.display(len(states) - 1 if add else self.current)
        self.store()

    def remove_state(self):
        name = self.device.states[self.current].label
        states = tuple(s for s in self.device.states if s.label != name)
        fixed = {r: v for r, v in self.device.fixed.items() if v != name}
        self.device = replace(self.device, states=states, fixed=fixed)
        self.display(min(len(states) - 1, self.current))
        self.store()
        self.message(
            f"{name} 상태와 해당 고정 조건을 삭제했습니다. Relay와 Switch에는 상태가 2개 이상 필요합니다."
        )

    def set_model(self, state):
        self.timer.stop()
        self.original_mode = state.source == "spd"
        text = state.text
        if self.original_mode:
            text = "\n".join(self.blocks.get(self.target.casefold(), ()))
        with QSignalBlocker(self.editor), QSignalBlocker(self.order), QSignalBlocker(self.opened):
            self.editor.setPlainText(text)
            self.order.setText(" ".join(state.order or self.pins))
            self.opened.setChecked(state.opened)
        self.update_definitions(state.name)
        self.show_open()

    def edited(self):
        self.original_mode = False
        self.source.setText("직접 입력")
        self.timer.start(350)

    def show_open(self):
        opened = self.opened.isChecked()
        self.source.setText(
            "모든 핀 분리" if opened else "SPD 원본" if self.original_mode else "직접 입력"
        )
        self.editor.setDisabled(opened)
        self.order.setDisabled(opened or not self.ports or self.original_mode)
        self.definition.setEnabled(not opened and self.definition.count() > 1)
        self.show_ports()

    def update_definitions(self, selected=None):
        self.timer.stop()
        if selected is None:
            selected = self.definition.currentData() or ""
        try:
            self.ports = dict(spice.headers(self.editor.toPlainText()))
            incomplete = False
        except ValueError:
            self.ports = {}
            incomplete = True
        with QSignalBlocker(self.definition):
            self.definition.clear()
            if incomplete:
                self.definition.addItem("회로 확인", selected)
            elif not self.ports:
                self.definition.addItem("소자 본문", "")
            elif selected and selected not in self.ports:
                self.definition.addItem(f"{selected} · 없음", selected)
            elif len(self.ports) > 1:
                self.definition.addItem("회로 선택", "")
            for name in self.ports:
                self.definition.addItem(name, name)
            self.definition.setCurrentIndex(max(0, self.definition.findData(selected)))
        self.show_open()

    def show_ports(self):
        pins = " ".join(self.pins)
        incoming = self.ports.get(self.definition.currentData(), ())
        if self.opened.isChecked():
            text = "이 상태에서는 코일을 포함한 모든 핀을 분리합니다."
        elif incoming:
            text = (
                f"모델 핀  {'  '.join(incoming)}    →    도면 핀  {self.order.text().strip() or pins}"
            )
        else:
            text = f"도면 핀  {pins}    ·    소자 본문에는 도면 핀 이름을 사용하세요."
        self.pin_info.setText(text)
        self.pin_info.setToolTip(text)

    def flush(self):
        if self.timer.isActive():
            self.update_definitions()
        states = list(self.device.states)
        name = states[self.current].label
        opened = self.opened.isChecked()
        if self.original_mode:
            current = State(name, source="spd", opened=opened)
        else:
            order = tuple(self.order.text().replace(",", " ").split())
            if order == self.pins:
                order = ()
            current = State(
                name,
                self.editor.toPlainText(),
                self.definition.currentData() or "",
                order,
                opened=opened,
            )
        states[self.current] = current
        self.device = replace(self.device, states=tuple(states))

    def clear_model(self):
        self.set_model(State(self.states.currentText(), opened=True))
        self.store()
        self.message(
            "계산에서 이 모델을 지웠습니다. ‘전체 개방’을 해제해 새 모델을 입력할 수 있습니다."
        )

    def validate(self):
        self.store()
        try:
            models = profiles.models(self.device, self.board.components[self.target], self.original)
        except ValueError as exc:
            self.message(str(exc), True)
            return
        summary = "  ·  ".join(f"{k} {len(v.edges)}소자" for k, v in models.items())
        self.message(f"{self.target}  ·  검사 통과  ·  {summary}")

    def pick_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "SPICE 모델 라이브러리 폴더", self.folder)
        if folder:
            self.scan_folder(folder)

    def rescan(self):
        if self.worker:
            self.worker.halt.set()
        elif self.folder:
            self.scan_folder(self.folder)
        else:
            self.pick_folder()

    def scan_folder(self, folder):
        if self.worker:
            return
        folder = str(Path(folder).absolute())
        self.browse.setEnabled(False)
        self.refresh.setText("검색 중지")
        self.apply.setEnabled(False)
        self.worker = Worker(
            lambda w: (folder, library.scan(folder, w.check, w.update)), "SPICE 라이브러리"
        )
        self.worker.progress.connect(self.scan_progress)
        self.worker.finished.connect(self.scan_finished)
        self.worker.start()

    def scan_progress(self, percent, text):
        self.folder_text.setText(f"{percent:.0f}%  {text}")

    def scan_finished(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        if self.closing:
            super().reject()
            return
        self.browse.setEnabled(True)
        self.apply.setEnabled(True)
        self.refresh.setText("새로고침")
        if worker.error:
            self.message(worker.error, True)
        elif worker.value is None or worker.halt.is_set():
            self.message("검색을 중지했습니다. 기존 목록은 유지됩니다.")
        else:
            self.library = worker.value
            self.folder = self.library[0]
            self.message(worker.latest[1])
            if not preferences.write(library_folder=self.folder):
                self.message("검색을 마쳤지만 폴더 위치를 저장하지 못했습니다.", True)
        self.refresh_library()

    def refresh_library(self):
        self.folder_text.setText(Path(self.folder).name or self.folder or "하위 폴더 포함")
        self.folder_text.setToolTip(self.folder)
        self.filter_library()

    def filter_library(self):
        entries = self.library[1] if self.library else []
        self.matches = library.search(entries, self.query.text(), limit=201)
        count = "200+" if len(self.matches) > 200 else str(len(self.matches))
        self.matches = self.matches[:200]
        self.found.setText(f"{count} / {len(entries):,}")
        self.found.setToolTip("표시 / 색인된 모델 수 · 200개를 넘으면 검색어를 추가하세요.")
        self.files.reset(
            [
                (e.name or e.path.stem, len(e.pins) or "–", str(e.path.relative_to(self.folder)))
                for e in self.matches
            ]
        )
        self.use.setEnabled(bool(self.target and self.matches))
        if self.matches:
            self.results.setCurrentIndex(self.files.index(0, 0))
        self.files.notes = {i: f"{e.path}\n{e.info}" for i, e in enumerate(self.matches)}

    def use_entry(self):
        index = self.results.currentIndex()
        if self.target and index.isValid():
            entry = self.matches[index.row()]
            try:
                self.load_text(entry.read(), entry.name)
            except (OSError, ValueError) as exc:
                self.message(str(exc), True)

    def open_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "SPICE 모델 열기",
            self.folder,
            "SPICE (*.mod *.lib *.cir *.sp *.spi *.spice *.ckt *.net *.txt *.inc *.sub);;모든 파일 (*)",
        )
        if path:
            try:
                text, _ = library.read(Path(path))
                self.load_text(text)
            except (OSError, ValueError) as exc:
                self.message(str(exc), True)

    def load_text(self, text, name=""):
        self.set_model(State(self.states.currentText(), text, name))
        self.store()
        self.message(
            f"{self.target} · {self.states.currentText()}에 불러왔습니다. 모델과 도면 핀 순서를 확인하세요."
        )

    def accept(self):
        if self.worker:
            return
        self.store()
        try:
            updated = profiles.applied(self.board, self.changes)
            if not self.example and self.changes != self.board.assignments:
                profiles.save(updated)
        except (OSError, ValueError) as exc:
            self.message(str(exc), True)
            QMessageBox.warning(self, "SPICE 모델 확인", str(exc))
            return
        self.result_board = updated
        super().accept()

    def reject(self):
        if self.worker:
            self.closing = True
            self.worker.halt.set()
        else:
            super().reject()

    def closeEvent(self, event):
        if self.worker:
            event.ignore()
            self.reject()
        else:
            super().closeEvent(event)
