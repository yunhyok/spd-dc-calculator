"""Entry point of the packaged application, with the self-test of the build."""

import multiprocessing
import sys


def smoke_test():
    """Exit code of a run through the application as it is packaged: 0 if all is well."""
    import os
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from zipfile import ZipFile

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    import spd_dc.measure as measure
    from spd_dc.app import DEMO, QApplication, Window, apply_theme
    from spd_dc.export import export
    from spd_dc.measure import MODES, calculate
    from spd_dc.resources import Performance, cores
    from spd_dc.spd import scan

    app = QApplication([])
    apply_theme(app)
    window = Window()
    window.loaded(scan(DEMO))
    ask = (window.board, window.src.value(), window.dst.value(), MODES[3], window.nets.checked)
    report = calculate(*ask)
    window.finished(report)
    if len(window.values.rows) != 8 or not all(r.ohm and r.ohm > 0 for r in report.rows):
        return 1
    with TemporaryDirectory() as temp:
        workbook = export(report, Path(temp) / "test.xlsx", "mOhm")
        with ZipFile(workbook) as archive:
            if archive.testzip() is not None or "xl/worksheets/sheet3.xml" not in archive.namelist():
                return 2
    # Once more in worker processes, which the packaged application starts from this very file.
    measure.POOL_SECONDS, measure.JOB_SECONDS = 0.0, 1e-9
    shared = calculate(*ask, performance=Performance(workers=2))
    if shared.workers != min(2, cores()):
        return 3
    if [(r.net, r.src_pin, r.dst_pin, r.ohm) for r in shared.rows] != [
        (r.net, r.src_pin, r.dst_pin, r.ohm) for r in report.rows
    ]:
        return 4
    return 0


if __name__ == "__main__":
    # A worker process of the packaged application starts here, and goes no further than this call.
    multiprocessing.freeze_support()
    if sys.argv[1:] == ["--self-test"]:
        raise SystemExit(smoke_test())
    from spd_dc.app import main

    raise SystemExit(main())
