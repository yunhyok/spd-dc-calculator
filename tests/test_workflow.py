import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from openpyxl import load_workbook
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from spd_dc.app import Window, apply_theme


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
