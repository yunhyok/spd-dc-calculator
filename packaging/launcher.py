"""Entry point of the packaged application, with the self-tests of the build."""

import multiprocessing
import os
import sys
import time

# The self-tests keep the settings and the libraries in a folder whose name is not ASCII.
FOLDER = "한글 폴더"


def streams():
    """Give this process the standard streams that a program without a console starts without.

    Its worker processes start without them too. Python cannot print the exception that ends such
    a process, fails at that, and the program then stays with a window that tells of the failure
    until someone closes it. A worker process would keep its NET that long.
    """
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf8"))


def _raises(link, bare):
    """End with an exception, as a worker process does that met what nobody foresaw."""
    if bare:
        sys.stdout = sys.stderr = None  # as the process started, before streams() was called
    raise RuntimeError("a process of the self-test that ends with an exception")


def _ends(bare, seconds):
    """Seconds until a process that raises has ended by itself, or None if it had to be stopped."""
    from spd_dc import gpu

    began = time.monotonic()
    try:
        gpu._apart(_raises, seconds, lambda: None, given=(bare,))
    except gpu._Silent:
        pass
    spent = time.monotonic() - began
    return spent if spent < seconds else None


def smoke_test(note):
    """Exit code of a run through the application as it is packaged: 0 if all is well."""
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from zipfile import ZipFile

    import spd_dc.measure as measure
    from spd_dc import gpu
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
    # The GPU is wanted by default, so this also looks for one, in a process of its own.
    measure.POOL_SECONDS, measure.JOB_SECONDS = 0.0, 1e-9
    shared = calculate(*ask, performance=Performance(workers=2))
    note(f"GPU check: {gpu.verdict()}")
    if shared.workers != min(2, cores()):
        return 3
    if [(r.net, r.src_pin, r.dst_pin, r.ohm) for r in shared.rows] != [
        (r.net, r.src_pin, r.dst_pin, r.ohm) for r in report.rows
    ]:
        return 4
    # The Python packages of GPU factorization are part of the application.
    if gpu.verdict() is None or gpu.verdict().kind == gpu.ABSENT:
        return 5
    # A worker process that ends with an exception ends, and waits for nobody.
    spent = _ends(False, 60.0)
    note(f"process that ends with an exception: {'stopped after 60 s' if spent is None else 'ended'}")
    if spent is None:
        return 6
    # Without the standard streams that streams() gives it, this is what would happen to it.
    spent = _ends(True, 20.0)
    note(f"the same without standard streams: {'stopped after 20 s' if spent is None else 'ended'}")
    return 0


def _worker(link):
    """What a worker process loads before it factorizes, and the threading layer cuDSS would be given.

    Sends whether nvmath-python was loaded, whether it found the threading layer beside cuDSS,
    and a line about both.
    """
    import logging
    from importlib import import_module

    from spd_dc import gpu, runtime

    try:
        gpu._load(2)
        # The package has a function of the same name as this module, which hides it as an attribute.
        solver = import_module("nvmath.sparse.advanced.direct_solver")
    except Exception as error:
        link.send(("answer", (False, False, f"{type(error).__name__}: {error}")))
        return
    found = None
    try:
        found = solver.get_threading_lib(None)
        pinned = solver._pin_threading_lib(found, logging.getLogger("layer")) if found else None
        text = (
            f"threading layer {found} · loaded as {pinned} · "
            f"its path reads the same in the code page of this system: {runtime.spelled()}"
        )
    except Exception as error:
        text = f"threading layer {found} · {type(error).__name__}: {error}"
    link.send(("answer", (True, bool(found), text)))


def gpu_test(note):
    """Exit code of a check of the GPU path as it is packaged: 0 if all that can be checked here is well.

    The libraries of NVIDIA are fetched as a user would fetch them, and a process of its own loads
    them and looks for a GPU. A build machine has none as a rule, and then this ends where the
    libraries are loaded and the driver is found missing.
    """
    from importlib.util import find_spec
    from pathlib import Path

    from spd_dc import gpu, runtime

    base = Path(getattr(sys, "_MEIPASS", "."))
    for name in ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll", "vcomp140.dll"):
        held = sorted(str(path.relative_to(base)) for path in base.rglob(name))
        note(f"{name} in the application: {', '.join(held) or 'no'}")
    for name in sorted(path.name for path in base.glob("*.libs")):
        note(f"{name}: {', '.join(sorted(path.name for path in (base / name).iterdir()))}")
    # A worker process has no Qt, and where Windows has no C++ runtime it takes the copy beside Qt.
    spare = []
    for package in runtime.BESIDE:
        spec = find_spec(package)
        for place in (spec.submodule_search_locations or ()) if spec else ():
            for name in runtime.NEEDS.get(runtime.SYSTEM, ()):
                spare += [str(path) for path in (Path(place) / name,) if path.is_file()]
    note(f"C++ runtime beside Qt: {', '.join(spare) or 'no'}")
    first = gpu.examine()
    note(f"without the libraries: {first}")
    if first.kind == gpu.ABSENT:
        return 11
    if not runtime.offered():
        # On this system the libraries come from pip, and there is no more to check.
        return 0
    if not spare:
        return 15
    try:
        folder = runtime.install()
    except RuntimeError as error:
        note(f"install: {error}")
        return 12
    note(f"installed: {runtime.installed()} · {folder}")
    found = gpu.examine()
    note(f"with the libraries: {found}")
    try:
        loaded, layer, text = gpu._apart(_worker, 120.0, lambda: None)
    except Exception as error:
        loaded, layer, text = False, False, f"{type(error).__name__}: {error}"
    note(f"as a worker process: {text}")
    try:
        runtime.remove()
    except RuntimeError as error:
        note(f"remove: {error}")
        return 14
    if not loaded:
        return 16
    if not layer:
        # The threading layer is unpacked beside cuDSS, where nvmath-python looks for it.
        return 17
    if found.kind == gpu.READY:
        return 0
    # Without a GPU, the libraries were loaded all the same if cuDSS told its version.
    return 0 if found.kind == gpu.DRIVER and found.library.startswith("1.") else 13


def self_test(test, target=None):
    """Run a self-test in a folder of its own for the settings and libraries, and write what it noted."""
    from pathlib import Path
    from shutil import rmtree
    from tempfile import mkdtemp

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    # Neither the settings nor the GPU libraries of whoever builds are read or touched. Many users
    # have a folder with Hangul in its name, so the self-tests work in one.
    home = mkdtemp(prefix="spd-dc-self-test-")
    os.environ["SPD_DC_HOME"] = os.path.join(home, FOLDER)
    lines = []
    try:
        code = test(lines.append)
    except Exception as error:
        lines.append(f"error: {type(error).__name__}: {error}")
        code = 99
    finally:
        rmtree(home, ignore_errors=True)
    lines.append(f"exit code {code}")
    if target:
        Path(target).write_text("\n".join(lines) + "\n", encoding="utf8")
    return code


if __name__ == "__main__":
    streams()
    # A worker process of the packaged application starts here, and goes no further than this call.
    multiprocessing.freeze_support()
    arguments = sys.argv[1:]
    if arguments[:1] == ["-m"]:
        # A library took this program for a Python interpreter, and gets no window for an answer.
        raise SystemExit(2)
    tests = {"--self-test": smoke_test, "--self-test-gpu": gpu_test}
    if arguments[:1] and arguments[0] in tests and len(arguments) <= 2:
        raise SystemExit(self_test(tests[arguments[0]], *arguments[1:]))
    from spd_dc.app import main

    raise SystemExit(main())
