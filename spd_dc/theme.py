from pathlib import Path

from PySide6.QtGui import QColor, QFont, QIcon, QPalette

ICON = Path(__file__).with_name("icon.svg")


def apply_theme(app):
    app.setStyle("Fusion")
    app.setWindowIcon(QIcon(str(ICON)))
    app.setFont(QFont("Malgun Gothic", 10))
    palette = QPalette()
    for name, color in {
        "Window": "#202226",
        "WindowText": "#eceef1",
        "Base": "#191c21",
        "AlternateBase": "#22262c",
        "Text": "#eceef1",
        "Button": "#383e47",
        "ButtonText": "#eceef1",
        "Highlight": "#345d8c",
        "HighlightedText": "#ffffff",
        "PlaceholderText": "#a9b3c0",
        "Light": "#646b76",
        "Mid": "#535962",
        "Dark": "#15181d",
        "ToolTipBase": "#30343a",
        "ToolTipText": "#eceef1",
    }.items():
        palette.setColor(getattr(QPalette.ColorRole, name), QColor(color))
    for role in ("Text", "ButtonText", "WindowText"):
        palette.setColor(
            QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role), QColor("#939eac")
        )
    app.setPalette(palette)
    app.setStyleSheet("""
        QLabel { background: transparent; border: none; }
        QLabel#muted { color: #bbc4cf; }
        QLabel#heading { font-size: 15px; font-weight: 700; }
        QLabel#accent { color: #a4ccff; font-weight: 700; }
        QFrame#panel { background: #2b2e34; border: 1px solid #494e57; border-radius: 5px; }
        QLineEdit,QComboBox,QDoubleSpinBox,QSpinBox { background: #1d2025; border: 1px solid #5c6572;
            border-radius: 3px; padding: 4px 6px; min-height: 20px; }
        QPlainTextEdit { background: #15181d; border: 1px solid #5c6572; padding: 5px;
            selection-background-color: #345d8c; selection-color: #ffffff; }
        QPlainTextEdit:focus { border: 1px solid #8fc1ff; }
        QComboBox QAbstractItemView { background: #292d33; selection-background-color: #345d8c; }
        QPushButton,QToolButton { padding: 5px 11px; min-height: 18px;
            border-radius: 4px; font-weight: 600; border: 1px solid #5d6570; background: #383e47; }
        QPushButton:hover,QToolButton:hover { background: #454e59; border-color: #848e9b; }
        QPushButton:pressed { background: #202733; }
        QPushButton#primary { background: #386cb0; border: 1px solid #5184c5; color: white; }
        QPushButton#primary:hover { background: #4279c0; }
        QPushButton:disabled,QPushButton#primary:disabled,QComboBox:disabled {
            background: #2c3037; color: #98a1ae; border-color: #454d59; }
        QTableView,QListWidget { background: #15181d; alternate-background-color: #1d2025;
            border: 1px solid #4c5360; selection-background-color: #315681; }
        QTableView::item { border: none; padding: 0px 5px; }
        QTableView::indicator:unchecked,QListWidget::indicator:unchecked,QCheckBox::indicator:unchecked {
            background: #1d2025; border: 1px solid #98a6b8; border-radius: 2px; }
        QHeaderView::section { background: #323841; color: #e2e8f1; padding: 6px;
            font-weight: 600; border: none; border-right: 1px solid #49505b; }
        QComboBox:focus,QPushButton:focus,QLineEdit:focus,QTableView:focus,QDoubleSpinBox:focus,
        QSpinBox:focus { border: 1px solid #8fc1ff; }
        QTabBar::tab { padding: 9px 16px; color: #bac3cf; border-bottom: 2px solid #464c54; }
        QTabBar::tab:selected { color: #eaf4ff; border-bottom-color: #8fc1ff; font-weight: 700; }
        QTabWidget::pane { border: 0; }
        QProgressBar { border: 1px solid #4c5360; background: #171a1f; border-radius: 4px;
            text-align: center; color: #ffffff; font-weight: 600; }
        QProgressBar::chunk { background: #3f73b5; border-radius: 3px; }
        QStatusBar { background: #1b1d21; border-top: 1px solid #3a3f47; }
        QStatusBar::item { border: none; }
        QStatusBar QLabel { padding: 2px 6px; }
        QToolButton#chip { padding: 1px 9px; min-height: 16px; margin: 2px 6px 2px 2px;
            background: #262a31; border: 1px solid #4c5360; color: #d5dde8; }
        QMenuBar { background: #1b1d21; border-bottom: 1px solid #3a3f47; }
        QMenuBar::item { background: transparent; padding: 5px 10px; }
        QMenuBar::item:selected,QMenuBar::item:pressed { background: #383e47; }
        QMenu { background: #292d33; border: 1px solid #535962; padding: 4px; }
        QMenu::item { padding: 5px 28px 5px 26px; }
        QMenu::item:selected { background: #345d8c; }
        QMenu::item:disabled { color: #939eac; }
        QMenu::separator { height: 1px; background: #494e57; margin: 4px 6px; }
        QMenu::indicator { width: 13px; height: 13px; left: 7px; }
        QSplitter::handle { background: #202226; }
        QToolTip { background: #363b43; color: #ffffff; border: 1px solid #737d88; padding: 5px; }
    """)
