import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from spd_dc.app import DEMO, QApplication, Window, apply_theme, main
from spd_dc.export import export
from spd_dc.measure import MODES, calculate
from spd_dc.spd import scan


def smoke_test():
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication([])
    apply_theme(app)
    window = Window()
    window.loaded(scan(DEMO))
    report = calculate(
        window.board, window.src.value(), window.dst.value(), MODES[3], window.nets.checked
    )
    window.finished(report)
    with TemporaryDirectory() as temp:
        workbook = export(report, Path(temp) / "test.xlsx", "mOhm")
        with ZipFile(workbook) as archive:
            good = archive.testzip() is None and "xl/worksheets/sheet3.xml" in archive.namelist()
    return (
        0
        if good and len(window.values.rows) == 8 and all(r.ohm and r.ohm > 0 for r in report.rows)
        else 1
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        raise SystemExit(smoke_test())
    raise SystemExit(main())
