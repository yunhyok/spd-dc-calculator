"""The GPU factorization, against a stand-in for nvmath-python that solves on the CPU.

No GPU is used here. The stand-in takes the calls that nvmath.sparse.advanced.DirectSolver
documents and refuses operands that the library would refuse, so these tests cover the check
before the GPU is used and the hand-over between the GPU and the CPU, not cuDSS itself.
"""

import multiprocessing
import os
import sys
import threading
import time
from importlib import import_module, invalidate_caches
from types import SimpleNamespace

import numpy as np
import pytest
from scipy.sparse import coo_array
from test_parallel import Tap, here, in_processes, layout, table

import spd_dc.gpu as gpu
import spd_dc.measure as measure
import spd_dc.runtime as runtime
from spd_dc.measure import MODES, Port, calculate
from spd_dc.network import solve, superlu
from spd_dc.resources import Performance

STAND_IN = """
import os
from dataclasses import dataclass
from enum import IntEnum

import numpy as np
from scipy.sparse import issparse, tril, triu
from scipy.sparse.linalg import splu

FAULT = os.environ.get("NVMATH_STAND_IN_FAULT", "")
CALLS = {"solvers": 0, "factorizations": 0, "solves": 0, "columns": 0, "freed": 0}
HOSTS = []  # the numbers of threads that were asked for
LAYERS = []  # the threading layer that each solver was to be made with


class DirectSolverMatrixType(IntEnum):
    GENERAL = 0
    SYMMETRIC = 1
    HERMITIAN = 2
    SPD = 3
    HPD = 4


class DirectSolverMatrixViewType(IntEnum):
    FULL = 0
    LOWER = 1
    UPPER = 2


@dataclass
class DirectSolverOptions:
    sparse_system_type: int = DirectSolverMatrixType.GENERAL
    sparse_system_view: int = DirectSolverMatrixViewType.FULL
    multithreading_lib: str | None = None


def layout(b):
    if not isinstance(b, np.ndarray) or b.dtype != np.float64 or b.ndim not in (1, 2):
        raise TypeError("The RHS must be a float64 vector or matrix")
    if not b.flags.f_contiguous:
        raise ValueError("The RHS must have column-major layout")
    return b.shape, b.strides


class PlanConfig:
    @property
    def host_nthreads(self):
        return HOSTS[-1]

    @host_nthreads.setter
    def host_nthreads(self, count):
        if FAULT == "serial":
            raise ValueError("The number of host threads cannot be set")
        HOSTS.append(count)


class DirectSolver:
    multithreading = True
    plan_config = PlanConfig()

    def __init__(self, a, b, *, options=None, execution=None, stream=None):
        options = options or DirectSolverOptions()
        LAYERS.append(options.multithreading_lib)
        # Without a name the library looks for its threading layer, and an empty name finds none.
        if options.multithreading_lib == "":
            self.multithreading = False
        elif FAULT == "layer":
            raise RuntimeError("cuDSS could not open the threading layer")
        if FAULT == "device":
            raise RuntimeError("no CUDA device")
        if FAULT == "hang":
            import time

            time.sleep(600)
        if not issparse(a) or a.format != "csr" or a.shape[0] != a.shape[1]:
            raise TypeError("The LHS must be a square sparse CSR array")
        if a.indices.dtype != np.int32 or a.indptr.dtype != np.int32:
            raise TypeError("The index type must be int32")
        self.layout = layout(b)
        if b.shape[0] != a.shape[0]:
            raise ValueError("The RHS does not fit the LHS")
        if options.sparse_system_type != DirectSolverMatrixType.SPD:
            raise NotImplementedError("the stand-in only takes positive definite systems")
        if options.sparse_system_view != DirectSolverMatrixViewType.UPPER or tril(a, -1).nnz:
            raise ValueError("expected the upper triangle, with the diagonal")
        self.matrix = (a + triu(a, 1).T).tocsc()
        self.rhs = b.copy(order="F")
        self.planned = False
        self.factor = None
        self.valid = True
        CALLS["solvers"] += 1

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self.free()

    def plan(self, *, stream=None):
        self.planned = True

    def factorize(self, *, stream=None):
        if not self.planned:
            raise RuntimeError("plan() comes first")
        if FAULT == "factorize":
            raise RuntimeError("cuDSS factorization failed")
        if FAULT == "exit" or (FAULT == "exit later" and os.path.exists(os.environ["SPD_DC_TEST_FLAG"])):
            os._exit(9)
        factor = splu(self.matrix, permc_spec="MMD_AT_PLUS_A", diag_pivot_thresh=0, options={"SymmetricMode": True})
        if not (factor.U.diagonal() > 0).all():
            raise RuntimeError("the matrix is not positive definite")
        self.factor = factor
        CALLS["factorizations"] += 1

    def reset_operands(self, *, a=None, b=None, stream=None):
        if a is not None or b is None:
            raise ValueError("the stand-in only takes a new RHS")
        if layout(b) != self.layout:
            raise ValueError("The shape and strides of the RHS must match the original")
        # A NumPy operand is copied to the device here, and later changes to it are not seen.
        self.rhs = b.copy(order="F")

    def solve(self, *, stream=None):
        if self.factor is None or not self.valid:
            raise RuntimeError("factorize() comes first")
        if FAULT == "solve":
            raise RuntimeError("cuDSS solve failed")
        found = np.asfortranarray(self.factor.solve(self.rhs))
        CALLS["solves"] += 1
        CALLS["columns"] += 1 if found.ndim == 1 else found.shape[1]
        if FAULT == "poor":
            found *= 1 + 1e-6
        elif FAULT == "nan":
            found[0] = np.nan
        return found

    def free(self):
        if self.valid:
            self.valid = False
            CALLS["freed"] += 1
"""


CUDSS = """
import os


def get_property(part):
    if os.environ.get("NVMATH_STAND_IN_FAULT") == "library":
        raise RuntimeError("cudss64_1.dll not found")
    return (1, 0, 0)[part]
"""

CUDA = """
import os


class Device:
    name = "Stand-in GPU"

    def __init__(self, device_id=None):
        if os.environ.get("NVMATH_STAND_IN_FAULT") in ("driver", "library+driver"):
            raise RuntimeError("no NVIDIA driver")
"""


@pytest.fixture
def nvmath(tmp_path, monkeypatch):
    """Put the stand-in where nvmath-python would be found, here and in processes started from here."""
    site = tmp_path / "site"
    for folder in ("nvmath/sparse", "nvmath/bindings"):
        (site / folder).mkdir(parents=True)
        (site / folder / "__init__.py").write_text("")
    (site / "nvmath" / "__init__.py").write_text("")
    (site / "nvmath" / "sparse" / "advanced.py").write_text(STAND_IN)
    (site / "nvmath" / "bindings" / "cudss.py").write_text(
        CUDSS.replace('== "library"', 'in ("library", "library+driver")')
    )
    # cuda is a package without a file of its own, which the real bindings import as Python
    # starts. So the stand-in is one more folder of it, found first, and not a package in its place.
    (site / "cuda").mkdir()
    (site / "cuda" / "core.py").write_text(CUDA)

    def forget():
        for name in [name for name in sys.modules if name.split(".")[0] in ("nvmath", "cuda")]:
            if name != "cuda":
                del sys.modules[name]

    forget()
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.delenv("NVMATH_STAND_IN_FAULT", raising=False)
    invalidate_caches()
    yield import_module("nvmath.sparse.advanced")
    forget()


WORKS = gpu.Verdict(True, "GPU 분해 확인", gpu.READY, "Stand-in GPU", "1.0.0")


def grid(side=12):
    """Conductances of a square grid that is grounded along one side, and two columns of currents."""
    index = np.arange(side * side).reshape(side, side)
    pairs = np.concatenate(
        (
            np.stack((index[:, :-1].ravel(), index[:, 1:].ravel())),
            np.stack((index[:-1].ravel(), index[1:].ravel())),
        ),
        axis=1,
    )
    graph = coo_array((np.linspace(1, 3, pairs.shape[1]), pairs), shape=(side * side,) * 2).tocsr()
    graph = graph + graph.T
    degree = np.asarray(graph.sum(axis=1)).ravel()
    degree[index[0]] += 1.0
    matrix = (coo_array((degree, (index.ravel(), index.ravel())), shape=graph.shape) - graph).tocsr()
    rhs = np.zeros((side * side, 7))
    rhs[np.arange(7) * 11 + 5, np.arange(7)] = 1.0
    return matrix, rhs


def free(lock):
    held = lock.acquire(False)
    if held:
        lock.release()
    return held


def test_without_the_library_nothing_changes(monkeypatch):
    monkeypatch.setattr(gpu, "installed", lambda: False)
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    found = gpu.probe()
    assert not found.ok and gpu.INSTALL in found.text and found.kind == gpu.ABSENT
    device, notes = gpu.Device(), set()
    matrix, rhs = grid()
    monkeypatch.setitem(sys.modules, "nvmath", None)
    factor = device.factorizer(notes)(matrix)
    assert getattr(factor, "threads", True) and notes == {gpu.MISSING}
    assert device.api is None and device.closed and free(device.lock)
    assert factor.solve(rhs) == pytest.approx(superlu(matrix).solve(rhs), rel=1e-12, abs=1e-15)


def test_small_systems_stay_on_the_cpu(nvmath):
    device, notes = gpu.Device(), set()
    matrix, rhs = grid()
    assert matrix.shape[0] < gpu.MINIMUM
    factor = device.factorizer(notes)(matrix)
    assert getattr(factor, "threads", True) and not notes and nvmath.CALLS["solvers"] == 0
    assert free(device.lock)


def test_one_lumped_measurement_only_solves_one_column(nvmath, monkeypatch):
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    matrix, rhs = grid()
    factor = gpu.Device().factorizer(set(), columns=1)(matrix)
    try:
        assert factor.solve(rhs[:, 0]) == pytest.approx(superlu(matrix).solve(rhs[:, 0]))
        assert nvmath.CALLS["columns"] == 1
    finally:
        factor.close()


def test_factorization_on_the_device_gives_the_cpu_result(nvmath, monkeypatch):
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    monkeypatch.setattr(gpu, "COLUMNS", 3)
    assert gpu.installed()
    device, notes = gpu.Device(), set()
    matrix, rhs = grid()
    expected = superlu(matrix).solve(rhs)
    factor = device.factorizer(notes)(matrix)
    assert factor.threads is False and notes == {gpu.USED}
    # The device is busy until this factorization is closed, and others go to the CPU meanwhile.
    assert not free(device.lock)
    other = device.factorizer(set())(matrix)
    assert getattr(other, "threads", True)
    assert factor.solve(rhs) == pytest.approx(expected, rel=1e-12, abs=1e-15)
    assert factor.solve(rhs[:, 2]) == pytest.approx(expected[:, 2], rel=1e-12, abs=1e-15)
    assert factor.solve(rhs[:, 2]).shape == (len(rhs),)
    # Seven columns went over in blocks of three, and the two vectors one at a time.
    assert nvmath.CALLS == {"solvers": 1, "factorizations": 1, "solves": 5, "columns": 15, "freed": 0}
    factor.close()
    factor.close()
    assert nvmath.CALLS["freed"] == 1 and free(device.lock) and device.failures == 0


@pytest.mark.parametrize("fault", ["device", "factorize", "solve", "poor", "nan"])
def test_cpu_takes_over_when_the_device_fails(nvmath, monkeypatch, fault):
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    monkeypatch.setattr(nvmath, "FAULT", fault)
    device, notes = gpu.Device(), set()
    matrix, rhs = grid()
    # What the CPU gives without a GPU: one column at a time. A block of columns is rounded in
    # another way on some processors, so the results are compared bit for bit.
    lu = superlu(matrix)
    expected = np.column_stack([lu.solve(np.ascontiguousarray(column)) for column in rhs.T])
    factor = device.factorizer(notes)(matrix)
    assert np.array_equal(factor.solve(rhs), expected)
    assert np.array_equal(factor.solve(rhs[:, 0]), expected[:, 0])
    assert notes == {gpu.FAILED}
    factor.close()
    assert free(device.lock) and device.failures == 1 and not device.closed
    assert nvmath.CALLS["freed"] == nvmath.CALLS["solvers"]
    # After a second failure in a row the device is left alone.
    factor = device.factorizer(notes)(matrix)
    factor.solve(rhs)
    factor.close()
    assert device.closed and free(device.lock)
    created = nvmath.CALLS["solvers"]
    monkeypatch.setattr(nvmath, "FAULT", "")
    again = device.factorizer(notes)(matrix)
    assert getattr(again, "threads", True) and nvmath.CALLS["solvers"] == created


def test_one_failure_is_forgotten_after_a_success(nvmath, monkeypatch):
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    device = gpu.Device()
    matrix, rhs = grid()
    for fault in ("factorize", "", "factorize", ""):
        monkeypatch.setattr(nvmath, "FAULT", fault)
        notes = set()
        factor = device.factorizer(notes)(matrix)
        factor.solve(rhs)
        factor.close()
        assert notes == ({gpu.FAILED} if fault else {gpu.USED})
    assert not device.closed and device.failures == 0


def test_library_that_cannot_be_loaded(nvmath, monkeypatch):
    monkeypatch.setattr(gpu, "MINIMUM", 1)

    def broken(hosts=0):
        raise ImportError("libcudss not found")

    monkeypatch.setattr(gpu, "_load", broken)
    seats = threading.Semaphore(1)
    device, notes = gpu.Device(seats=seats), set()
    matrix, rhs = grid()
    factor = device.factorizer(notes)(matrix)
    assert getattr(factor, "threads", True) and notes == {gpu.MISSING}
    assert device.closed and free(device.lock)
    # The seat on the device went back to the other processes.
    assert seats.acquire(False)
    found = gpu.probe()
    assert not found.ok and "libcudss not found" in found.text and found.kind == gpu.ABSENT

    def unloadable(hosts=0):
        raise OSError("cublas64_12.dll could not be loaded")

    monkeypatch.setattr(gpu, "_load", unloadable)
    found = gpu.probe()
    assert found.kind == gpu.LIBRARY and "cublas64_12.dll" in found.text
    assert found.device == "Stand-in GPU"


def test_late_process_can_use_the_device_after_another_exits(nvmath, monkeypatch):
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    seats = threading.Semaphore(1)
    first, second = gpu.Device(seats=seats), gpu.Device(seats=seats)
    matrix, rhs = grid()
    notes = set()
    factor = first.factorizer(notes)(matrix)
    factor.close()
    assert notes == {gpu.USED}
    late = set()
    factor = second.factorizer(late)(matrix)
    assert getattr(factor, "threads", True) and not late and not second.closed
    first.retire()
    first.retire()
    factor = second.factorizer(late)(matrix)
    assert late == {gpu.USED} and not seats.acquire(False)
    factor.close()
    second.retire()
    assert seats.acquire(False) and not seats.acquire(False)


def test_probe_compares_the_device_with_the_cpu(nvmath, monkeypatch):
    found = gpu.probe(side=30)
    assert found.ok and found.kind == gpu.READY
    assert found.text.startswith("GPU 분해 확인 · Stand-in GPU · cuDSS 1.0.0 · 미지수 900개")
    assert (found.device, found.library) == ("Stand-in GPU", "1.0.0")
    monkeypatch.setattr(nvmath, "FAULT", "poor")
    found = gpu.probe(side=30)
    assert not found.ok and found.text.startswith("GPU 분해 실패 · ArithmeticError")
    assert found.kind == gpu.BROKEN and found.device == "Stand-in GPU"
    monkeypatch.setattr(nvmath, "FAULT", "device")
    found = gpu.probe(side=30)
    assert not found.ok and found.text == "GPU 분해 실패 · RuntimeError: no CUDA device"


@pytest.mark.parametrize(
    "fault, kind, device, library",
    [
        ("driver", gpu.DRIVER, "", "1.0.0"),
        ("library", gpu.LIBRARY, "Stand-in GPU", ""),
        ("library+driver", gpu.DRIVER, "", ""),
    ],
)
def test_probe_tells_what_is_missing(nvmath, monkeypatch, fault, kind, device, library):
    # Without a GPU the libraries are looked at all the same, and the answer tells both.
    monkeypatch.setenv("NVMATH_STAND_IN_FAULT", fault)
    found = gpu.probe(side=30)
    assert not found.ok and found[2:] == (kind, device, library)
    assert ("드라이버" in found.text) == (kind == gpu.DRIVER)
    assert ("cuDSS" in found.text) == (kind == gpu.LIBRARY)
    assert nvmath.CALLS["solvers"] == 0


def test_probe_without_the_packages_of_the_device(nvmath, monkeypatch):
    monkeypatch.setitem(sys.modules, "cuda.core", None)
    found = gpu.probe(side=30)
    assert found.kind == gpu.ABSENT and "불러올 수 없습니다" in found.text


def test_probe_loads_the_packages_as_a_worker_process_does(nvmath, monkeypatch):
    # A worker process imports nvmath-python and not cuda.core before it. In the packaged
    # application the two orders once found different libraries, and the check passed alone.
    order = []
    load, device = gpu._load, gpu._device
    monkeypatch.setattr(gpu, "_load", lambda hosts=0: order.append("nvmath") or load(hosts))
    monkeypatch.setattr(gpu, "_device", lambda: order.append("cuda.core") or device())
    assert gpu.probe(side=30).ok and order == ["nvmath", "cuda.core"]

    def broken(hosts=0):
        raise ImportError("DLL load failed while importing driver")

    monkeypatch.setattr(gpu, "_load", broken)
    found = gpu.probe(side=30)
    assert found.kind == gpu.ABSENT and found.text.endswith("DLL load failed while importing driver")
    assert order == ["nvmath", "cuda.core"]


def test_threads_that_order_the_equations(nvmath, monkeypatch):
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    matrix, rhs = grid()
    for hosts, fault, asked in ((6, "", [6]), (1, "", []), (0, "", []), (6, "serial", [])):
        nvmath.HOSTS.clear()
        monkeypatch.setattr(nvmath, "FAULT", fault)
        # A worker process starts with the pool of OpenMP at one thread.
        monkeypatch.setenv("OMP_NUM_THREADS", "1")
        notes = set()
        factor = gpu.Device(hosts=hosts).factorizer(notes)(matrix)
        assert nvmath.HOSTS == asked and notes == {gpu.USED}
        assert factor.gpu.hosts == (asked[0] if asked else 1)
        # The threading layer of cuDSS finds the threads it may use when it is loaded.
        assert os.environ["OMP_NUM_THREADS"] == str(max(hosts, 1))
        factor.close()
    # A library that says it has no threads is not asked for them.
    monkeypatch.setattr(nvmath.DirectSolver, "multithreading", False)
    gpu.Device(hosts=6).factorizer(set())(matrix).close()
    assert nvmath.HOSTS == []
    # The check tells that the preparation then runs on one thread.
    monkeypatch.setattr(nvmath, "FAULT", "")
    monkeypatch.setattr(gpu, "cores", lambda: 16)
    found = gpu.probe(side=30)
    assert found.ok and found.text.endswith(gpu.SERIAL) and "스레드 1개" in gpu.SERIAL
    monkeypatch.setattr(nvmath.DirectSolver, "multithreading", True)
    found = gpu.probe(side=30)
    assert found.ok and gpu.SERIAL not in found.text and nvmath.HOSTS == [gpu.THREADS]
    monkeypatch.setattr(gpu, "cores", lambda: 1)
    assert gpu.SERIAL not in gpu.probe(side=30).text


def test_packaged_application_sends_nobody_for_the_openmp_runtime(nvmath, monkeypatch, tmp_path):
    # The threading layer cannot be used. An application from its source tells of the runtime of
    # Microsoft on Windows. A packaged one brought that runtime, and something else is wrong.
    monkeypatch.setattr(nvmath.DirectSolver, "multithreading", False)
    monkeypatch.setattr(gpu, "cores", lambda: 16)
    assert not runtime.packaged()
    found = gpu.probe(side=30)
    assert found.ok and found.text.endswith(gpu.SERIAL)
    monkeypatch.setattr(runtime, "_program", lambda: str(tmp_path / "Program Files" / "_internal"))
    assert runtime.packaged()
    found = gpu.probe(side=30)
    assert found.ok and found.text.endswith(gpu.LACKING) and gpu.LACKING != gpu.SERIAL
    assert "재배포" not in gpu.LACKING and "스레드 1개" in gpu.LACKING and "프로그램" in gpu.LACKING


def test_solver_without_the_threading_layer_where_its_path_cannot_be_read(
    nvmath, monkeypatch, tmp_path, ascii_path
):
    # The libraries are in a folder of the user with Hangul in its name, and the code page is 949:
    # cuDSS would be given a path that Windows reads as other letters.
    monkeypatch.setattr(runtime, "SYSTEM", "win32")
    monkeypatch.setattr(runtime, "NEEDS", {})
    monkeypatch.setattr(runtime, "ANSI", "cp949")
    monkeypatch.setattr(runtime, "_held", ["cudss64_1.dll"])
    monkeypatch.setenv("SPD_DC_HOME", str(tmp_path / "사용자"))
    monkeypatch.setattr(gpu, "cores", lambda: 16)
    found = gpu.probe(side=30)
    assert found.ok and found.text.endswith(gpu.SPELLED) and "SPD_DC_HOME" in gpu.SPELLED
    assert nvmath.LAYERS == [""] and nvmath.HOSTS == [] and not gpu._refused
    # Where Windows reads UTF-8, or the folder has an English name, nothing is left out.
    for name, folder in (("utf-8", "사용자"), ("cp949", "user")):
        monkeypatch.setattr(runtime, "ANSI", name)
        monkeypatch.setenv("SPD_DC_HOME", str(ascii_path / folder))
        del nvmath.LAYERS[:], nvmath.HOSTS[:]
        found = gpu.probe(side=30)
        assert found.ok and "스레드 1개" not in found.text
        assert nvmath.LAYERS == [None] and nvmath.HOSTS == [gpu.THREADS]


def test_program_in_a_folder_whose_path_cannot_be_read(nvmath, monkeypatch, tmp_path, ascii_path):
    # The libraries came with the application, which was installed into a folder with Hangul in
    # its name: what helps is another folder for the program, not one for what is fetched.
    monkeypatch.setattr(runtime, "SYSTEM", "win32")
    monkeypatch.setattr(runtime, "NEEDS", {})
    monkeypatch.setattr(runtime, "ANSI", "cp949")
    monkeypatch.setattr(runtime, "_held", ["cudss64_1.dll"])
    monkeypatch.setattr(runtime, "bundled", lambda: True)
    monkeypatch.setattr(runtime, "shipped", lambda: tmp_path / "프로그램" / "gpu" / runtime.SET)
    monkeypatch.setattr(gpu, "cores", lambda: 16)
    found = gpu.probe(side=30)
    assert found.ok and found.text.endswith(gpu.PLACED) and nvmath.LAYERS == [""]
    assert "SPD_DC_HOME" not in gpu.PLACED and "프로그램" in gpu.PLACED and gpu.PLACED != gpu.SPELLED
    # In the folder that the installer proposes, nothing is left out.
    monkeypatch.setattr(runtime, "shipped", lambda: ascii_path / "Program Files" / "gpu" / runtime.SET)
    del nvmath.LAYERS[:]
    found = gpu.probe(side=30)
    assert found.ok and "스레드 1개" not in found.text and nvmath.LAYERS == [None]


def test_threading_layer_that_cudss_does_not_take(nvmath, monkeypatch):
    monkeypatch.setattr(nvmath, "FAULT", "layer")
    monkeypatch.setattr(gpu, "cores", lambda: 16)
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    found = gpu.probe(side=30)
    assert found.ok and found.text.endswith(gpu.REFUSED) and gpu.REFUSED != gpu.SERIAL
    # It is tried once in a process, and the solvers after it are made without it.
    assert nvmath.LAYERS == [None, ""] and nvmath.HOSTS == []
    matrix, rhs = grid()
    notes = set()
    factor = gpu.Device(hosts=6).factorizer(notes)(matrix)
    assert notes == {gpu.USED} and factor.gpu.hosts == 1 and nvmath.LAYERS == [None, "", ""]
    assert np.allclose(factor.solve(rhs), superlu(matrix).solve(rhs), rtol=1e-9, atol=1e-12)
    factor.close()
    # A solver that cannot be made either way fails as it did, and nothing is remembered of it.
    monkeypatch.setattr(gpu, "_refused", False)
    monkeypatch.setattr(nvmath, "FAULT", "device")
    del nvmath.LAYERS[:]
    found = gpu.probe(side=30)
    assert not found.ok and found.text == "GPU 분해 실패 · RuntimeError: no CUDA device"
    assert nvmath.LAYERS == [None, ""] and not gpu._refused


def test_device_tells_when_it_is_entered_and_left(nvmath, monkeypatch):
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    matrix, rhs = grid()
    said = []
    banned = threading.Event()
    device = gpu.Device(banned=banned, tell=said.append)
    factor = device.factorizer(set())(matrix)
    assert said == [True]
    factor.solve(rhs)
    factor.close()
    assert said == [True, False]
    # Once the device is banned, the work stays on the CPU and nothing is told.
    banned.set()
    factor = device.factorizer(set())(matrix)
    assert getattr(factor, "threads", True) and said == [True, False] and free(device.lock)
    banned.clear()

    def deaf(on):
        raise BrokenPipeError

    device = gpu.Device(tell=deaf)
    notes = set()
    device.factorizer(notes)(matrix).close()
    assert notes == {gpu.USED} and free(device.lock)
    # A library that cannot be loaded is left again as well.
    monkeypatch.setattr(gpu, "_load", lambda hosts=0: 1 / 0)
    device = gpu.Device(tell=said.append)
    del said[:]
    device.factorizer(notes)(matrix)
    assert said == [True, False] and free(device.lock)


def test_process_without_a_seat_neither_waits_for_the_device_nor_tells_of_it(monkeypatch):
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    monkeypatch.setattr(gpu, "_load", lambda hosts=0: object())
    cycle = SimpleNamespace(cycle=lambda levels, stack, log: ("preconditioner", None))
    monkeypatch.setitem(sys.modules, "spd_dc.cuda_cycle", cycle)
    lock, seats = threading.Lock(), threading.Semaphore(1)
    said = []
    first = gpu.Device(lock, seats, threading.Event())
    second = gpu.Device(lock, seats, threading.Event(), tell=said.append)
    inside, leave = threading.Event(), threading.Event()
    answers = []

    def long(preconditioner, engine, iterate):
        inside.set()
        assert leave.wait(30)
        return 1.0

    def ask(device, solve):
        answers.append(device.multigrid([], solve, set(), print, lambda: None))

    seated = threading.Thread(target=ask, args=(first, long))
    seated.start()
    try:
        assert inside.wait(30)
        # The first process is on the device with the only seat. The second would have the lock
        # after it and find no seat then, so it is sent to the CPU without the wait.
        other = threading.Thread(target=ask, args=(second, None))
        other.start()
        other.join(5)
        assert not other.is_alive() and answers == [None]
    finally:
        leave.set()
        seated.join(30)
    assert answers == [None, 1.0] and not second.closed and free(lock)
    # Without a seat nothing of the device is touched, so there is nothing to tell of either.
    matrix, _ = grid()
    factor = second.factorizer(set())(matrix)
    assert getattr(factor, "threads", True) and not said and free(lock)
    # The seat of a process that has ended is for the next solve of another one.
    first.retire()
    ask(second, lambda *args: 2.0)
    assert answers[-1] == 2.0 and said == [True, False] and not seats.acquire(False)
    second.retire()
    assert seats.acquire(False)


def test_threads_of_one_process_take_one_seat_between_them(monkeypatch):
    monkeypatch.setattr(gpu, "_load", lambda hosts=0: object())
    cycle = SimpleNamespace(cycle=lambda levels, stack, log: ("preconditioner", None))
    monkeypatch.setitem(sys.modules, "spd_dc.cuda_cycle", cycle)

    class Seats:
        """Two seats. A thread that has its answer is switched out before it can note it."""

        def __init__(self):
            self.inner = threading.Semaphore(2)

        def acquire(self, blocking=True):
            taken = self.inner.acquire(blocking)
            time.sleep(0.05)
            return taken

        def release(self):
            self.inner.release()

        def vacant(self):
            found = 0
            while self.inner.acquire(False):
                found += 1
            for _ in range(found):
                self.inner.release()
            return found

    seats = Seats()
    device = gpu.Device(threading.Lock(), seats, threading.Event())
    together = threading.Barrier(2)
    answers = []

    def ask():
        together.wait(30)
        answers.append(device.multigrid([], lambda *args: 1.0, set(), print, lambda: None))

    # The terminal pairs of one large conductor are solved in threads, which all ask at once.
    threads = [threading.Thread(target=ask) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert answers == [1.0, 1.0] and seats.vacant() == 1
    # The other seat stayed with the other processes, and this one goes back to them whole.
    device.retire()
    assert seats.vacant() == 2 and free(device.lock)


def test_thread_that_asks_while_the_seat_is_returned_does_not_take_it(monkeypatch):
    monkeypatch.setattr(gpu, "_load", lambda hosts=0: object())
    late, answers = [], []

    class Seats:
        """One seat. While it is returned, another thread of the process asks for it."""

        def __init__(self):
            self.inner = threading.Semaphore(1)

        def acquire(self, blocking=True):
            return self.inner.acquire(blocking)

        def release(self):
            self.inner.release()
            late.append(threading.Thread(target=ask))
            late[-1].start()
            time.sleep(0.05)

    def ask():
        answers.append(device.multigrid([], lambda *args: 1.0, set(), print, lambda: None))

    seats = Seats()
    device = gpu.Device(threading.Lock(), seats, threading.Event())
    assert device._seat()
    # A worker that ends on an error retires while its threads may still be solving.
    device.retire()
    late[0].join(30)
    # Before, that thread took the seat right after it was returned, and nothing returned it again.
    assert answers == [None] and not device.seated
    assert seats.inner.acquire(False)


def test_process_that_has_given_the_gpu_up_takes_no_seat():
    # A thread that saw the device open before it was retired asks for the seat after it was
    # returned. Nothing would return a seat that is taken then.
    seats = threading.Semaphore(1)
    device = gpu.Device(threading.Lock(), seats, threading.Event())
    assert device._seat()
    device.retire()
    assert not device._seat() and not device.seated
    assert seats.acquire(False)


def test_probe_in_a_process_of_its_own(nvmath, monkeypatch):
    found = gpu.examine()
    assert found.ok and found.text.startswith("GPU 분해 확인") and found.kind == gpu.READY, found
    monkeypatch.setenv("NVMATH_STAND_IN_FAULT", "factorize")
    found = gpu.examine()
    assert not found.ok and "cuDSS factorization failed" in found.text and found.kind == gpu.BROKEN
    monkeypatch.setenv("NVMATH_STAND_IN_FAULT", "driver")
    assert gpu.examine()[2:] == (gpu.DRIVER, "", "1.0.0")
    assert not multiprocessing.active_children()


def test_check_that_does_not_come_back(nvmath, monkeypatch):
    monkeypatch.setenv("NVMATH_STAND_IN_FAULT", "hang")
    found = gpu.examine(timeout=1.5)
    assert not found.ok and found.text == "GPU 확인 실패 · 시간 초과" and found.kind == gpu.BROKEN
    began = time.monotonic()

    def enough():
        if time.monotonic() - began > 0.5:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        gpu.examine(check=enough)
    assert not multiprocessing.active_children()


def lost(link):
    os._exit(3)


def test_check_without_the_packages_starts_no_process(monkeypatch):
    monkeypatch.setattr(gpu, "installed", lambda: False)
    monkeypatch.setattr(gpu, "_apart", lambda *given: pytest.fail("a process was started"))
    found = gpu.examine()
    assert not found.ok and found.kind == gpu.ABSENT and gpu.INSTALL in found.text


class Leaky:
    """A way to start processes in which the sending end of a pipe stays open here.

    Windows keeps such an end for a process to take as it starts. One that is lost before it
    took it leaves the end open, and the pipe never tells that nobody will write to it.
    """

    def __init__(self):
        self.real = multiprocessing.get_context("spawn")
        self.kept = []

    def Pipe(self, duplex):
        here, there = self.real.Pipe(duplex)
        if sys.platform == "win32":
            from multiprocessing.reduction import duplicate

            self.kept.append(duplicate(there.fileno()))
        else:
            self.kept.append(os.dup(there.fileno()))
        return here, there

    def Process(self, **given):
        return self.real.Process(**given)

    def close(self):
        for end in self.kept:
            if sys.platform == "win32":
                import _winapi

                _winapi.CloseHandle(end)
            else:
                os.close(end)


def test_check_whose_process_is_lost(nvmath, monkeypatch):
    monkeypatch.setattr(gpu, "_report", lost)
    found = gpu.examine()
    assert found == gpu.Verdict(False, "GPU 확인 실패 · 확인 프로세스가 비정상 종료되었습니다.")
    # The same where the pipe does not tell, which once took the whole time of the check.
    leaky = Leaky()
    monkeypatch.setattr(multiprocessing, "get_context", lambda method: leaky)
    began = time.monotonic()
    try:
        found = gpu.examine(timeout=120.0)
    finally:
        leaky.close()
    assert found == gpu.Verdict(False, "GPU 확인 실패 · 확인 프로세스가 비정상 종료되었습니다.")
    assert time.monotonic() - began < 60.0 and len(leaky.kept) == 1

    class Barren:
        def Pipe(self, duplex):
            return multiprocessing.Pipe(duplex)

        def Process(self, **given):
            return self

        def start(self):
            raise OSError("no more processes")

    monkeypatch.setattr(multiprocessing, "get_context", lambda method: Barren())
    found = gpu.examine()
    assert found == gpu.Verdict(False, "GPU 확인 실패 · 확인 프로세스를 시작할 수 없습니다.")


def test_cpu_and_gpu_are_timed_side_by_side(nvmath, monkeypatch):
    assert gpu.SIDES == (500, 1000) and gpu.SIDES[0] ** 2 >= gpu.MINIMUM
    seen = []
    start, rows = gpu.compare(lambda part, text: seen.append((part, text)), sides=(20, 30))
    assert [size for size, cpu, device in rows] == [400, 900]
    assert start > 0 and all(cpu > 0 and device > 0 for size, cpu, device in rows)
    parts = [part for part, text in seen]
    assert parts == sorted(parts) and parts[0] == 0.0 and parts[-1] < 1.0 and len(seen) == 5
    assert [text for part, text in seen] == [
        "GPU 성능 비교   ·   GPU 준비 중",
        "GPU 성능 비교   ·   미지수 400개   ·   CPU",
        "GPU 성능 비교   ·   미지수 400개   ·   GPU",
        "GPU 성능 비교   ·   미지수 900개   ·   CPU",
        "GPU 성능 비교   ·   미지수 900개   ·   GPU",
    ]
    assert not multiprocessing.active_children()
    # A GPU that fails on the way, a comparison that is given up, and one that takes too long.
    monkeypatch.setenv("NVMATH_STAND_IN_FAULT", "factorize")
    with pytest.raises(
        RuntimeError, match="GPU 성능 비교 실패 · RuntimeError: cuDSS factorization failed"
    ):
        gpu.compare(sides=(20,))
    monkeypatch.setenv("NVMATH_STAND_IN_FAULT", "hang")
    with pytest.raises(RuntimeError, match="GPU 성능 비교 실패 · 시간 초과"):
        gpu.compare(sides=(20,), timeout=1.0)

    def stop(part, text):
        raise InterruptedError

    with pytest.raises(InterruptedError):
        gpu.compare(stop, sides=(20,))
    assert not multiprocessing.active_children()


def test_check_is_made_once_in_a_session(monkeypatch):
    asked = []

    def examine(timeout=180.0, check=lambda: None):
        asked.append(check)
        check()
        return WORKS if len(asked) < 3 else gpu.Verdict(False, "GPU 분해 실패", gpu.BROKEN)

    monkeypatch.setattr(gpu, "examine", examine)
    gpu.settle(None)
    assert gpu.verdict() is None
    assert gpu.check() is WORKS and gpu.check() is WORKS and gpu.verdict() is WORKS
    assert len(asked) == 1
    assert gpu.check(again=True) is WORKS and len(asked) == 2
    # After a process was lost on the GPU it is left alone, until someone asks again.
    gpu.withdraw()
    assert gpu.verdict() == gpu.Verdict(False, gpu.WITHDRAWN, gpu.BROKEN, "Stand-in GPU", "1.0.0")
    assert not gpu.check().ok and len(asked) == 2
    assert gpu.check(again=True).text == "GPU 분해 실패" and len(asked) == 3
    # A check that is given up leaves what was known, and the next one is free to start.
    gpu.settle(None)

    def stop():
        raise InterruptedError

    with pytest.raises(InterruptedError):
        gpu.check(wait=stop)
    assert gpu.verdict() is None and free(gpu._checking)
    gpu.withdraw()
    assert gpu.verdict() == gpu.Verdict(False, gpu.WITHDRAWN, gpu.BROKEN)


def test_network_solution_with_blocks_from_the_device(nvmath, monkeypatch):
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    monkeypatch.setattr(gpu, "COLUMNS", 4)
    matrix, _ = grid(9)
    edges = np.array(
        [(i, j, -matrix[i, j]) for i, j in zip(*matrix.nonzero(), strict=True) if i < j]
        + [(i, 81, 1.0) for i in range(9)]
    )
    pins = [3, 20, 40, 44, 61, 77, 80, 81]
    expected = solve(82, edges, pins[:5], pins[3:], MODES[3])
    notes = set()
    found = solve(82, edges, pins[:5], pins[3:], MODES[3], factorize=gpu.Device().factorizer(notes))
    assert notes == {gpu.USED} and nvmath.CALLS["solvers"] == 1 and nvmath.CALLS["freed"] == 1
    assert found == pytest.approx(expected, rel=1e-10, abs=1e-15)


def test_device_is_wanted_unless_it_is_turned_off():
    assert Performance().gpu and not Performance(gpu=False).gpu


def test_calculation_in_this_process_leaves_the_device_alone(nvmath, monkeypatch, tmp_path):
    board = layout(tmp_path)
    src, dst = Port("DUT"), Port("LGA")
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    gpu.settle(WORKS)
    asked = []
    monkeypatch.setattr(gpu, "examine", lambda **given: asked.append(given) or WORKS)
    report = calculate(board, src, dst, MODES[3], board.nets, performance=here(monkeypatch))
    # Only worker processes use the GPU, so that a failing driver cannot end the application.
    assert report.gpu == 0 and nvmath.CALLS["solvers"] == 0 and not asked
    assert not any("GPU" in remarks for _, remarks in report.stats.values())
    # Without work for worker processes there is no check either.
    gpu.settle(None)
    calculate(board, src, dst, MODES[3], board.nets, performance=here(monkeypatch))
    assert not asked and gpu.verdict() is None


def eager(board, settings, limit, tokens, device, link):
    gpu.MINIMUM = 1
    measure._worker(board, settings, limit, tokens, device, link)


@pytest.mark.parametrize("mode", [MODES[1], MODES[3]])
def test_calculation_with_the_device_in_worker_processes(nvmath, monkeypatch, tmp_path, mode):
    board = layout(tmp_path)
    src, dst = Port("DUT"), Port("LGA")
    plain = calculate(board, src, dst, mode, board.nets, performance=here(monkeypatch))
    assert plain.gpu == 0
    monkeypatch.setattr(measure, "_worker", eager)
    # The first calculation of a session checks the device in a process of its own.
    gpu.settle(None)
    seen = []
    report = calculate(
        board,
        src,
        dst,
        mode,
        board.nets,
        performance=in_processes(monkeypatch),
        progress=lambda percent, text: seen.append(text),
    )
    assert gpu.verdict().ok and gpu.verdict().kind == gpu.READY and "GPU 확인 중" in seen
    assert report.workers == 2 and report.gpu == 1
    assert gpu.USED in report.stats["VDD"][1] and gpu.USED not in report.stats["SIG"][1]
    for a, b in zip(table(report), table(plain), strict=True):
        assert a[:5] == b[:5] and a[6] == b[6] and a[5] == pytest.approx(b[5], rel=1e-9)
    # A device whose solutions are poor leaves the results of the CPU.
    monkeypatch.setenv("NVMATH_STAND_IN_FAULT", "poor")
    del seen[:]
    report = calculate(
        board,
        src,
        dst,
        mode,
        board.nets,
        performance=in_processes(monkeypatch),
        progress=lambda percent, text: seen.append(text),
    )
    assert gpu.FAILED in report.stats["VDD"][1] and report.gpu == 0 and "GPU 확인 중" not in seen
    assert table(report) == table(plain)
    assert not multiprocessing.active_children()


@pytest.mark.parametrize("found", [None, gpu.Verdict(False, "드라이버 없음", gpu.DRIVER)])
def test_calculation_without_a_device_that_works(nvmath, monkeypatch, tmp_path, found):
    board = layout(tmp_path)
    src, dst = Port("DUT"), Port("LGA")
    plain = calculate(board, src, dst, MODES[1], board.nets, performance=here(monkeypatch))
    monkeypatch.setattr(measure, "_worker", eager)
    gpu.settle(found)
    if found is None:
        # Turned off, the device is not even looked for.
        monkeypatch.setattr(gpu, "examine", lambda **given: 1 / 0)
    performance = Performance(workers=in_processes(monkeypatch).workers, gpu=found is not None)
    report = calculate(board, src, dst, MODES[1], board.nets, performance=performance)
    assert report.workers == 2 and report.gpu == 0 and gpu.verdict() == found
    # Nothing is said about a GPU that is not there, and the numbers are those of the CPU.
    assert table(report) == table(plain) and report.stats == plain.stats


def eager_and_fragile(board, settings, limit, tokens, device, link):
    gpu.MINIMUM = 1
    measure._worker(board, settings, limit, tokens, device, Tap(link))


def test_worker_that_is_lost_on_the_device_with_a_net_that_was_measured_again(
    nvmath, monkeypatch, tmp_path
):
    board = layout(tmp_path)
    src, dst = Port("DUT"), Port("LGA")
    nets = ["SIG", "VDD"]
    plain = calculate(board, src, dst, MODES[1], nets, performance=here(monkeypatch))
    # VDD runs out of memory beside SIG, and is measured again alone. Then its worker is lost on
    # the GPU, which is one more reason to measure it again, now on the CPU.
    monkeypatch.setenv("SPD_DC_TEST_FAULT", "memory")
    monkeypatch.setenv("SPD_DC_TEST_NET", "VDD")
    monkeypatch.setenv("SPD_DC_TEST_FLAG", str(tmp_path / "failed"))
    monkeypatch.setenv("NVMATH_STAND_IN_FAULT", "exit later")
    monkeypatch.setattr(measure, "_worker", eager_and_fragile)
    gpu.settle(WORKS)
    report = calculate(board, src, dst, MODES[1], nets, performance=in_processes(monkeypatch))
    assert (tmp_path / "failed").exists() and table(report) == table(plain)
    assert report.stats["VDD"][0] == plain.stats["VDD"][0]
    assert report.stats["VDD"][1].endswith(gpu.CRASHED) and report.stats["SIG"] == plain.stats["SIG"]
    assert gpu.verdict() == gpu.Verdict(False, gpu.WITHDRAWN, gpu.BROKEN, "Stand-in GPU", "1.0.0")
    assert not multiprocessing.active_children()


@pytest.mark.parametrize("nets", [["SIG", "VDD"], ["VDD"]])
def test_worker_that_is_lost_on_the_device(nvmath, monkeypatch, tmp_path, nets):
    board = layout(tmp_path)
    src, dst = Port("DUT"), Port("LGA")
    plain = calculate(board, src, dst, MODES[1], nets, performance=here(monkeypatch))
    monkeypatch.setattr(measure, "_worker", eager)
    monkeypatch.setenv("NVMATH_STAND_IN_FAULT", "exit")
    gpu.settle(WORKS)
    report = calculate(board, src, dst, MODES[1], nets, performance=in_processes(monkeypatch))
    # The NET is measured again on the CPU, also where it is the only one.
    assert table(report) == table(plain) and report.gpu == 0
    assert report.stats["VDD"][0] == plain.stats["VDD"][0]
    assert report.stats["VDD"][1].endswith(gpu.CRASHED) and gpu.USED not in report.stats["VDD"][1]
    if "SIG" in nets:
        assert report.stats["SIG"] == plain.stats["SIG"]
    # The GPU is left alone from here on, until it is checked again.
    assert gpu.verdict() == gpu.Verdict(False, gpu.WITHDRAWN, gpu.BROKEN, "Stand-in GPU", "1.0.0")
    monkeypatch.setattr(gpu, "examine", lambda **given: 1 / 0)
    again = calculate(board, src, dst, MODES[1], nets, performance=in_processes(monkeypatch))
    assert table(again) == table(plain) and again.stats == plain.stats
    assert not multiprocessing.active_children()
