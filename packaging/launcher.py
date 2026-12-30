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
    a process, fails at that, and the process stays, on Windows with a window that tells of the
    failure, until someone ends it. A worker process kept its NET that long. On the build machine
    of version 0.3.0 such a process had to be stopped after 20 seconds, and with these streams it
    ended by itself.
    """
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf8"))


def _raises(link):
    """End with an exception, as a worker process does that met what nobody foresaw."""
    raise RuntimeError("a process of the self-test that ends with an exception")


def _ends(seconds):
    """Whether a process that raises ends by itself, before it is stopped after the seconds."""
    from spd_dc import gpu

    began = time.monotonic()
    try:
        gpu._apart(_raises, seconds, lambda: None)
    except gpu._Silent:
        pass
    return time.monotonic() - began < seconds


def _plane_test(note, device=None):
    """Check an oversized solver on a small plate with a known two-disc resistance."""
    from math import acosh, pi

    import numpy as np
    from shapely import box

    from spd_dc import gpu, large
    from spd_dc.resources import ALONE
    from spd_dc.sheet import sheet

    def check():
        pass

    contacts = [(-50e-6, 0, 0, 20e-6), (50e-6, 0, 1, 20e-6)]
    size, links, _ = sheet(
        box(-0.004, -0.004, 0.004, 0.004),
        contacts,
        1.0,
        50e-6,
        2,
        check,
        adaptive=True,
        background=0.2e-3,
    )
    graph = large.assemble([large.compress(links, size)], size, np.arange(2), check)
    notes = set()
    (result,) = large.measure(graph, [([0], [1])], ALONE, device, notes, check, lambda part: None, note)
    return abs(result * pi / acosh(2.5) - 1) < 0.02 and (not device or gpu.ITERATED in notes)


def _copper_test(path, demo):
    """Cut the example in two, refill the slot with unnamed copper and solve the strip."""
    import numpy as np

    from spd_dc import large, sheet, spd, tiles
    from spd_dc.resources import ALONE

    extra = "Box2::DATA+ 14mm 0mm 1mm 1mm\nBox3- 5mm -1mm 2mm 8mm\nBox4+ 4mm 0mm 4mm 6mm\n"
    path.write_text(
        demo.read_text(encoding="utf-8").replace(".EndShape", extra + ".EndShape"), encoding="utf-8"
    )
    board = spd.scan(path)

    def check():
        pass

    cut = sheet.copper(path.read_bytes(), board.shapes["VDD"]["Pour"], 5e-5, check)
    if cut.geom_type != "MultiPolygon" or len(cut.geoms) != 2 or set(board.islands) != {"VDD"}:
        return False
    strip = cut | board.islands["VDD"]["Pour"]
    pad = (0.0001, 0.0031, 1.0, 0.0)
    contacts = [(0.0001, 0.003, 0, 0.0001, pad), (0.0119, 0.003, 1, 0.0001, pad)]
    size, block, _ = tiles.condense(strip, contacts, 1.0, 0.002, 2, check)
    graph = large.assemble([block], size, np.arange(2), check)
    (r,) = large.measure(graph, [([0], [1])], ALONE, None, set(), check, lambda part: None, None)
    return abs(r - 11.6 / 6) < 1e-5  # 1 ohm per square, 11.6 mm between full-width electrodes


def smoke_test(note):
    """Exit code of a run through the application as it is packaged: 0 if all is well."""
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from zipfile import ZipFile

    import spd_dc.measure as measure
    from spd_dc import gpu, library, profiles
    from spd_dc.app import DEMO, FULL_DEMO, QApplication, Window, apply_theme
    from spd_dc.export import export
    from spd_dc.local_fem import admittance
    from spd_dc.measure import MODES, Port, Settings, calculate
    from spd_dc.model_dialog import ModelDialog
    from spd_dc.resources import Performance, cores
    from spd_dc.runlog import RunLog
    from spd_dc.spd import scan

    _proxy(note)
    app = QApplication([])
    apply_theme(app)
    window = Window()
    window.loaded(scan(DEMO))
    ask = (window.board, window.src.value(), window.dst.value(), MODES[3], window.nets.checked)
    report = calculate(*ask)
    window.finished(report)
    if len(window.values.rows) != 8 or not all(r.ohm and r.ohm > 0 for r in report.rows):
        return 1
    # A row has the length of the shortest drawn way between its two pins: two traces of 5 mm
    # and a via of 0.435 mm, or one trace of 10 mm. The pins of the power NET are joined by
    # copper alone, which has no length.
    lengths = [
        r.length and (round(r.length.traces * 1e9), round(r.length.vias * 1e9)) for r in report.rows
    ]
    if lengths != [(10_000_000, 435_000), (10_000_000, 0), *[None] * 6]:
        return 27
    if [row[2] for row in window.values.rows] != [10.435, 10.0, *["–"] * 6]:
        return 27
    note("Length of the signal NETs: OK")
    window.analysis.setCurrentIndex(window.analysis.findData("precision"))
    if window.report is not None or window.options != Settings(analysis="precision"):
        return 8
    with RunLog("DCR") as log:
        fine = calculate(*ask, window.options, performance=Performance(workers=1, gpu=False), log=log)
        if log.error or "[VDD] 메시 시작" not in log.path.read_text(encoding="utf-8-sig"):
            return 22
    note("Live calculation log: OK")
    if fine.stats["VDD"][0].get("adaptive_sheets") != 1 or any(r.status != "OK" for r in fine.rows):
        return 9
    # Exercise the sparse plate and prism solvers in the frozen installation.
    cell = (145, 108, 96, 112, 17, 23, 14, 20, 21, 48, 52, 56)
    for mode, expected in (("standard", 1147.38), ("precision", 1257.91)):
        if abs(sum(admittance(mode, cell)[1:5]) / expected - 1) > 0.01:
            return 10
    note("Adaptive plane and both local junction solvers: OK")
    if not _plane_test(note):
        return 23
    note("Condensed contacts and multigrid: OK")
    with TemporaryDirectory() as temp:
        if not _copper_test(Path(temp) / "mixed.spd", DEMO):
            return 28
        note("Shared cut, unassigned copper and tiled sheet resistance: OK")
        layout = Path(temp) / "angled.spd"
        layout.write_text(
            DEMO.read_text(encoding="utf-8").replace(
                ".EndPackage", ".TrapezoidalTraceAngle Layer=Signal$TOP Angle=45\n.EndPackage"
            ),
            encoding="utf-8",
        )
        angled = calculate(scan(layout), ask[1], ask[2], MODES[0], ["DATA"])
        if not angled.rows[0].ohm or abs(angled.rows[0].ohm * 5.8e7 * 35e-6 * 165e-6 / 0.01 - 1) > 1e-8:
            return 25
        note("Stackup trace angle and cross-sectional area: OK")
        # A signal that the drawing lists among its power NETs, as one prepared for a resistance
        # measurement in PowerDC may, is as long as it was. The power NET has no route from
        # one pin to one other, and says so.
        member, first = " DATA::Unselected||DropShape\n", " VDD -> PowerNets\n"
        layout.write_text(
            DEMO.read_text(encoding="utf-8").replace(member, "").replace(first, first + member),
            encoding="utf-8",
        )
        listed = scan(layout)
        moved = [r.length for r in calculate(listed, ask[1], ask[2], MODES[0], ["DATA"]).rows]
        if listed.nets.get("DATA") != "PWR" or moved != [report.rows[1].length]:
            return 27
        one = Port("DUT", "U1", ("3",)), Port("LGA", "J1", ("B2",))
        chosen = calculate(listed, *one, MODES[0], ["VDD"])
        if chosen.rows[0].length is not None or measure.NO_LENGTH not in chosen.stats["VDD"][1]:
            return 27
        note("Length of a NET that is listed among the power NETs: OK")
        # Relabel the same VDD pads as four different components, preserving the copper.
        layout.write_text(
            DEMO.read_text(encoding="utf-8")
            .replace("4 $Demo.Node8", ".EndC\n.Connect U2 DUT2\n4 $Demo.Node8")
            .replace("B3 $Demo.Node11", ".EndC\n.Connect J2 LGA2\nB3 $Demo.Node11"),
            encoding="utf-8",
        )
        multi = calculate(scan(layout), Port(("DUT", "DUT2")), Port(("LGA", "LGA2")), MODES[0], ["VDD"])
        expected = calculate(*ask[:3], MODES[0], ["VDD"]).rows[0].ohm
        if len(multi.rows) != 1 or not expected or abs((multi.rows[0].ohm or 0) / expected - 1) > 1e-8:
            return 26
        note("Multi-component lumped ports: OK")
        pcb = calculate(
            scan(FULL_DEMO),
            Port("POGO"),
            Port("LGA"),
            MODES[0],
            [("POGO_PAD", "LGA_PAD")],
            full=True,
        )
        if abs((pcb.rows[0].ohm or 0) - 0.0667683882565766) > 1e-10:
            return 29
        note("PCB full path with relay, resistors and via: OK")
        relay = Path(temp) / "relay.lib"
        relay.write_text(".SUBCKT TestRelay coil a b g\nR1 a b 40m\nR2 coil g 500\n.ENDS\n")
        board = profiles.example(scan(FULL_DEMO))
        dialog = ModelDialog(window, board, (temp, library.scan(temp)))
        dialog.find_part.setText("K1")
        dialog.query.setText("TestRelay")
        dialog.use_entry()
        if dialog.definition.currentText() != "TestRelay":
            return 30
        dialog.accept()
        swept = calculate(
            dialog.result_board,
            Port("POGO"),
            Port("LGA"),
            MODES[0],
            [("POGO_PAD", "LGA_PAD")],
            full=True,
        )
        if [round(r.ohm, 8) if r.ohm is not None else r.status for r in swept.rows] != [
            0.06676839,
            0.11176839,
            0.11176839,
            "OPEN",
        ]:
            return 30
        with ZipFile(export(swept, Path(temp) / "states.xlsx", "mOhm")) as archive:
            if b'"Switches"' not in archive.read("xl/workbook.xml"):
                return 30
        note("Library search, switch conditions and workbook: OK")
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
    if [(r.net, r.src_pin, r.dst_pin, r.ohm, r.length) for r in shared.rows] != [
        (r.net, r.src_pin, r.dst_pin, r.ohm, r.length) for r in report.rows
    ]:
        return 4
    # The Python packages of GPU factorization are part of the application.
    if gpu.verdict() is None or gpu.verdict().kind == gpu.ABSENT:
        return 5
    # Menu actions must survive the temporary list of menus and a fresh window must restore settings.
    window.menuBar().actions()
    window.use_gpu.trigger()
    window.mode.setCurrentIndex(3)
    window.unit.setCurrentText("Ohm")
    window.kind.setCurrentText("PWR")
    window.clear()
    window.select_visible()
    options = Settings(55, pitch_mm=0.075, analysis="precision", adaptive=False)
    window.apply_settings(options, window.performance)
    window.close()
    reopened = Window()
    reopened.loaded(scan(DEMO))
    if (
        reopened.use_gpu.isChecked()
        or reopened.options != options
        or reopened.analysis.currentData() != options.analysis
        or reopened.mode.currentIndex() != 3
        or reopened.unit.currentText() != "Ohm"
        or reopened.nets.checked != {"VDD"}
    ):
        return 7
    reopened.close()
    note("Menu actions and restored measurement settings: OK")
    # A worker process that ends with an exception ends, and waits for nobody.
    ended = _ends(60.0)
    note(f"process that ends with an exception: {'ended' if ended else 'stopped after 60 s'}")
    return 0 if ended else 6


def _module(name):
    """The file that this process loaded a library from, by the name of the library, if it did."""
    import ctypes

    if sys.platform != "win32":
        return None
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetModuleHandleW.restype = ctypes.c_void_p
    kernel.GetModuleHandleW.argtypes = (ctypes.c_wchar_p,)
    kernel.GetModuleFileNameW.restype = ctypes.c_uint
    kernel.GetModuleFileNameW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint)
    handle = kernel.GetModuleHandleW(name)
    text = ctypes.create_unicode_buffer(32768)
    return text.value if handle and kernel.GetModuleFileNameW(handle, text, len(text)) else None


def _modules(name):
    """The files of all libraries of that name in this process: two, if it was loaded from two places."""
    import ctypes

    if sys.platform != "win32":
        return []
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.K32EnumProcessModules.restype = ctypes.c_int
    kernel.K32EnumProcessModules.argtypes = (
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_uint),
    )
    kernel.GetModuleFileNameW.restype = ctypes.c_uint
    kernel.GetModuleFileNameW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint)
    handles = (ctypes.c_void_p * 4096)()
    needed = ctypes.c_uint(0)
    process = kernel.GetCurrentProcess()
    if not kernel.K32EnumProcessModules(process, handles, ctypes.sizeof(handles), ctypes.byref(needed)):
        return []
    text = ctypes.create_unicode_buffer(32768)
    found = []
    for handle in handles[: min(len(handles), needed.value // ctypes.sizeof(ctypes.c_void_p))]:
        if handle and kernel.GetModuleFileNameW(handle, text, len(text)):
            if os.path.basename(text.value).lower() == name.lower():
                found.append(text.value)
    return found


def _copies(name):
    try:
        return _modules(name)
    except Exception as error:
        return [f"{type(error).__name__}: {error}"]


def _worker(link):
    """What a worker process loads before it factorizes, and the threading layer cuDSS would be given.

    Sends whether nvmath-python was loaded, whether it found the threading layer beside cuDSS,
    a line about both, the files that the OpenMP runtime of the threading layer and the C++
    runtime of this process came from, and every copy of the C++ runtime in this process.

    In the packaged application this process has Qt, as every process of it has: the run-time
    hook of PyInstaller for PySide6 imports QtCore before the program starts. The line tells.
    """
    import logging
    from importlib import import_module

    from spd_dc import gpu, runtime

    try:
        gpu._load(2)
        # The package has a function of the same name as this module, which hides it as an attribute.
        solver = import_module("nvmath.sparse.advanced.direct_solver")
    except Exception as error:
        link.send(("answer", (False, False, f"{type(error).__name__}: {error}", None, None, [])))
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
    text += f" · Qt in this process: {'PySide6.QtCore' in sys.modules}"
    text += f" · C runtime of this process: {_module('vcruntime140.dll')}"
    held = _module("vcomp140.dll"), _module("msvcp140.dll"), _copies("msvcp140.dll")
    link.send(("answer", (True, bool(found), text, *held)))


def _as_worker(note):
    """Ask a worker process what it loaded, and note it."""
    from spd_dc import gpu

    try:
        answer = gpu._apart(_worker, 120.0, lambda: None)
    except Exception as error:
        answer = False, False, f"{type(error).__name__}: {error}", None, None, []
    note(f"as a worker process: {answer[2]}")
    note(f"OpenMP runtime of the worker process: {answer[3]}")
    return answer


def _dotted(version, none="unknown"):
    return ".".join(map(str, version)) or none


def _new_enough(note, spare, held, copies):
    """Whether a worker process holds one C++ runtime, as new as the one the application brings.

    The code of GPU factorization is newer than what many computers have installed, and can fail
    in an older runtime. nvmath-python and cuDSS ask for the runtime by its name, and are given
    the one that the process holds: the copy of the application, or a newer one of the system,
    and no second copy from another place beside it.
    """
    from spd_dc import runtime

    own = max((runtime._version(path) for path in spare), default=())
    got = runtime._version(held) if held else ()
    note(
        f"C++ runtime of the worker process: {held} · version {_dotted(got)}"
        f" · the application brings {_dotted(own, 'none')}"
    )
    note(f"copies of the C++ runtime in the worker process: {', '.join(copies) or 'none'}")
    if len(copies) != 1 or not os.path.isfile(copies[0]):
        return False
    return bool(got) and got >= own


def _carried(note, base, found, spare):
    """Exit code of the check of an application that came with the libraries of NVIDIA.

    Nothing is fetched for it. The libraries are those in the folder of the program, a process
    of its own has loaded them and looked for a GPU, and a worker process loads the threading
    layer of cuDSS with the OpenMP runtime that the application brings, so that neither the
    internet nor the Visual C++ Redistributable is needed on the computer of the user.
    """
    from pathlib import Path

    from spd_dc import gpu, runtime

    where = runtime.folder()
    note(f"libraries that came with the application: {where}")
    if not runtime.installed() or runtime.offered() or Path(base) not in where.parents:
        return 18
    loaded, layer, text, openmp, cpp, copies = _as_worker(note)
    if runtime.present():
        # Something was fetched for the user after all.
        return 19
    if not loaded:
        return 16
    if not layer:
        return 17
    own = Path(base) / "vcomp140.dll"
    if not (own.is_file() and openmp and os.path.samefile(openmp, own)):
        # Without a copy of its own the application would need the one of Visual C++ on the system.
        return 20
    if not _new_enough(note, spare, cpp, copies):
        return 21
    if found.kind == gpu.READY:
        return 0
    return 0 if found.kind == gpu.DRIVER and found.library.startswith("1.") else 13


def _proxy(note):
    """Note the proxy that this process was given: the build names one that is not there."""
    note(f"proxy of this process: {os.environ.get('HTTPS_PROXY') or 'none'}")


def gpu_test(note):
    """Exit code of a check of the GPU path as it is packaged: 0 if all that can be checked here is well.

    A process of its own loads the libraries of NVIDIA and looks for a GPU. A build machine has
    none as a rule, and then this ends where the libraries are loaded and the driver is found
    missing. An application that came with the libraries is checked as it is, by _carried(). One
    that came without them fetches them first, as its user would.
    """
    from importlib.util import find_spec
    from pathlib import Path

    from spd_dc import gpu, runtime

    base = Path(getattr(sys, "_MEIPASS", "."))
    _proxy(note)
    for name in ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll", "vcomp140.dll"):
        held = sorted(
            f"{path.relative_to(base)} {_dotted(runtime._version(path))}" for path in base.rglob(name)
        )
        note(f"{name} in the application: {', '.join(held) or 'no'}")
        system = os.path.join(runtime._system(), name)
        note(f"{name} of this system: {_dotted(runtime._version(system), 'none or unknown')}")
    for name in sorted(path.name for path in base.glob("*.libs")):
        note(f"{name}: {', '.join(sorted(path.name for path in (base / name).iterdir()))}")
    # The copies of the C++ runtime that the application brings, beside Qt. Its processes hold
    # one of them, whatever Windows has installed.
    spare = []
    for package in runtime.BESIDE:
        spec = find_spec(package)
        for place in (spec.submodule_search_locations or ()) if spec else ():
            for name in runtime.NEEDS.get(runtime.SYSTEM, ()):
                spare += [str(path) for path in (Path(place) / name,) if path.is_file()]
    note(f"C++ runtime beside Qt: {', '.join(spare) or 'no'}")
    first = gpu.examine()
    note(f"{'as it came' if runtime.bundled() else 'without the libraries'}: {first}")
    if first.kind == gpu.ABSENT:
        return 11
    if first.ok and not _plane_test(note, gpu.Device()):
        return 24
    if runtime.bundled():
        return _carried(note, base, first, spare)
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
    loaded, layer, text, openmp, cpp, copies = _as_worker(note)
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
    if not _new_enough(note, spare, cpp, copies):
        return 21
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
