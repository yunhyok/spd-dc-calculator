"""The optional GPU factorization, against a stand-in for nvmath-python that solves on the CPU.

No GPU is used here. The stand-in takes the calls that nvmath.sparse.advanced.DirectSolver
documents and refuses operands that the library would refuse, so these tests cover the hand-over
between the GPU and the CPU, not cuDSS itself.
"""

import multiprocessing
import sys
import threading
from importlib import import_module, invalidate_caches

import numpy as np
import pytest
from scipy.sparse import coo_array
from test_parallel import here, in_processes, layout, table

import spd_dc.gpu as gpu
import spd_dc.measure as measure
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


def layout(b):
    if not isinstance(b, np.ndarray) or b.dtype != np.float64 or b.ndim not in (1, 2):
        raise TypeError("The RHS must be a float64 vector or matrix")
    if not b.flags.f_contiguous:
        raise ValueError("The RHS must have column-major layout")
    return b.shape, b.strides


class DirectSolver:
    def __init__(self, a, b, *, options=None, execution=None, stream=None):
        if FAULT == "device":
            raise RuntimeError("no CUDA device")
        if not issparse(a) or a.format != "csr" or a.shape[0] != a.shape[1]:
            raise TypeError("The LHS must be a square sparse CSR array")
        if a.indices.dtype != np.int32 or a.indptr.dtype != np.int32:
            raise TypeError("The index type must be int32")
        self.layout = layout(b)
        if b.shape[0] != a.shape[0]:
            raise ValueError("The RHS does not fit the LHS")
        options = options or DirectSolverOptions()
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


@pytest.fixture
def nvmath(tmp_path, monkeypatch):
    """Put the stand-in where nvmath-python would be found, here and in processes started from here."""
    package = tmp_path / "site" / "nvmath" / "sparse"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").write_text("")
    (package / "__init__.py").write_text("")
    (package / "advanced.py").write_text(STAND_IN)
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    monkeypatch.delenv("NVMATH_STAND_IN_FAULT", raising=False)
    invalidate_caches()
    yield import_module("nvmath.sparse.advanced")
    for name in [name for name in sys.modules if name == "nvmath" or name.startswith("nvmath.")]:
        del sys.modules[name]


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
    ok, text = gpu.probe()
    assert not ok and gpu.INSTALL in text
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

    def broken():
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
    ok, text = gpu.probe()
    assert not ok and "libcudss not found" in text


def test_processes_beyond_the_seats_stay_on_the_cpu(nvmath, monkeypatch):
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
    assert getattr(factor, "threads", True) and not late and second.closed


def test_probe_compares_the_device_with_the_cpu(nvmath, monkeypatch):
    ok, text = gpu.probe(side=30)
    assert ok and text.startswith("GPU 분해 확인 · 미지수 900개")
    monkeypatch.setattr(nvmath, "FAULT", "poor")
    ok, text = gpu.probe(side=30)
    assert not ok and text.startswith("GPU 분해 실패 · ArithmeticError")
    monkeypatch.setattr(nvmath, "FAULT", "device")
    ok, text = gpu.probe(side=30)
    assert not ok and text == "GPU 분해 실패 · RuntimeError: no CUDA device"


def test_probe_in_a_process_of_its_own(nvmath, monkeypatch):
    ok, text = gpu.examine()
    assert ok and text.startswith("GPU 분해 확인"), text
    monkeypatch.setenv("NVMATH_STAND_IN_FAULT", "factorize")
    ok, text = gpu.examine()
    assert not ok and "cuDSS factorization failed" in text
    assert not multiprocessing.active_children()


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


def test_calculation_with_the_device(nvmath, monkeypatch, tmp_path):
    board = layout(tmp_path)
    src, dst = Port("DUT"), Port("LGA")
    plain = calculate(board, src, dst, MODES[3], board.nets, performance=here(monkeypatch))
    assert gpu.USED not in plain.stats["VDD"][1]
    monkeypatch.setattr(gpu, "MINIMUM", 1)
    report = calculate(
        board, src, dst, MODES[3], board.nets, performance=Performance(workers=1, gpu=True)
    )
    assert gpu.USED in report.stats["VDD"][1] and gpu.USED not in report.stats["SIG"][1]
    assert nvmath.CALLS["solvers"] == nvmath.CALLS["freed"] == 1
    for a, b in zip(table(report), table(plain), strict=True):
        assert a[:5] == b[:5] and a[6] == b[6] and a[5] == pytest.approx(b[5], rel=1e-9)
    monkeypatch.setattr(nvmath, "FAULT", "poor")
    report = calculate(
        board, src, dst, MODES[3], board.nets, performance=Performance(workers=1, gpu=True)
    )
    assert gpu.FAILED in report.stats["VDD"][1] and gpu.USED not in report.stats["VDD"][1]
    assert table(report) == table(plain)


def eager(board, settings, limit, tokens, device, link):
    gpu.MINIMUM = 1
    measure._worker(board, settings, limit, tokens, device, link)


def test_calculation_with_the_device_in_worker_processes(nvmath, monkeypatch, tmp_path):
    board = layout(tmp_path)
    src, dst = Port("DUT"), Port("LGA")
    plain = calculate(board, src, dst, MODES[1], board.nets, performance=here(monkeypatch))
    monkeypatch.setattr(measure, "_worker", eager)
    performance = in_processes(monkeypatch)
    report = calculate(
        board,
        src,
        dst,
        MODES[1],
        board.nets,
        performance=Performance(workers=performance.workers, gpu=True),
    )
    assert report.workers == 2 and gpu.USED in report.stats["VDD"][1]
    for a, b in zip(table(report), table(plain), strict=True):
        assert a[:5] == b[:5] and a[6] == b[6] and a[5] == pytest.approx(b[5], rel=1e-9)
    assert not multiprocessing.active_children()
