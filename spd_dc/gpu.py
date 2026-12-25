"""Optional factorization of large sheet systems on an NVIDIA GPU, with cuDSS through nvmath-python.

Nothing here is needed on the CPU path, and the packages are only imported on first use. Every
solution is checked against the equations on the CPU, and SuperLU takes over when the GPU fails.
"""

import multiprocessing
import threading
from importlib.util import find_spec

import numpy as np
from scipy.sparse import coo_array, triu

from .network import BATCH, superlu

MINIMUM = 200_000  # unknowns below which a factorization stays on the CPU
PROCESSES = 2  # worker processes that may hold a context on the GPU
COLUMNS = 64  # most right-hand sides in one transfer
TOLERANCE = 1e-11  # largest accepted residual, relative to the terms of an equation
USED = "GPU 분해 사용 (cuDSS)"
FAILED = "GPU 분해 실패 · CPU로 계산"
MISSING = "GPU 사용 불가 · CPU로 계산"
INSTALL = 'pip install "nvmath-python[cu12]"'


def installed():
    """Whether nvmath-python can be imported here. It says nothing about the GPU itself."""
    try:
        return find_spec("nvmath") is not None
    except (ImportError, ValueError):
        return False


def _load():
    from nvmath.sparse import advanced

    return advanced


class _Cudss:
    """A positive definite matrix factorized on the GPU. It stays in the thread that made it."""

    threads = False

    def __init__(self, matrix, api):
        self.matrix = matrix.tocsr()
        size = self.matrix.shape[0]
        # cuDSS reads one triangle of a symmetric matrix, with 32-bit indices.
        upper = triu(self.matrix, format="csr")
        upper.sort_indices()
        if upper.nnz >= 2**31:
            raise OverflowError("cuDSS index range")
        upper.indices = upper.indices.astype(np.int32, copy=False)
        upper.indptr = upper.indptr.astype(np.int32, copy=False)
        self.scale = float(abs(self.matrix).sum(axis=1).max())
        self.width = max(1, min(COLUMNS, BATCH // (8 * max(size, 1))))
        # The right-hand sides are columns of one buffer of a fixed shape, in column-major order.
        self.buffer = np.zeros((size, self.width), order="F")
        options = api.DirectSolverOptions(
            sparse_system_type=api.DirectSolverMatrixType.SPD,
            sparse_system_view=api.DirectSolverMatrixViewType.UPPER,
        )
        self.solver = api.DirectSolver(upper, self.buffer, options=options)
        try:
            self.solver.plan()
            self.solver.factorize()
        except BaseException:
            self.close()
            raise

    def solve(self, rhs):
        rhs = np.asarray(rhs, dtype=float)
        columns = rhs.reshape(len(rhs), -1)
        result = np.empty(columns.shape, order="F")
        for begin in range(0, columns.shape[1], self.width):
            part = columns[:, begin : begin + self.width]
            self.buffer[:] = 0.0
            self.buffer[:, : part.shape[1]] = part
            self.solver.reset_operands(b=self.buffer)
            found = np.asarray(self.solver.solve()).reshape(self.buffer.shape)[:, : part.shape[1]]
            residual = np.abs(self.matrix @ found - part).max(axis=0)
            terms = self.scale * np.abs(found).max(axis=0) + np.abs(part).max(axis=0)
            if not (np.isfinite(found).all() and (residual <= TOLERANCE * terms).all()):
                raise ArithmeticError("GPU solution does not satisfy the equations")
            result[:, begin : begin + part.shape[1]] = found
        return result.reshape(rhs.shape)

    def close(self):
        solver, self.solver = self.solver, None
        if solver is not None:
            solver.free()


class _Guarded:
    """A GPU factorization that hands over to SuperLU when the GPU fails or its solution is poor."""

    threads = False

    def __init__(self, matrix, device, notes):
        self.matrix, self.device, self.notes = matrix, device, notes
        self.gpu = self.cpu = None
        try:
            self.gpu = _Cudss(matrix, device.api)
            notes.add(USED)
        except Exception:
            self._fall()

    def _fall(self):
        self.close(failed=True)
        self.notes.discard(USED)
        self.notes.add(FAILED)
        self.cpu = superlu(self.matrix)

    def solve(self, rhs):
        if self.gpu:
            try:
                return self.gpu.solve(rhs)
            except Exception:
                self._fall()
        rhs = np.asarray(rhs, dtype=float)
        if rhs.ndim == 1:
            return self.cpu.solve(rhs)
        # One column at a time, as without a GPU: SuperLU rounds a block of columns in another
        # way on some processors, and a GPU that fails must leave the results of the CPU.
        result = np.empty(rhs.shape, order="F")
        for column in range(rhs.shape[1]):
            result[:, column] = self.cpu.solve(np.ascontiguousarray(rhs[:, column]))
        return result

    def close(self, failed=False):
        gpu, self.gpu = self.gpu, None
        if gpu:
            try:
                gpu.close()
            except Exception:
                failed = True
        if self.device:
            self.device.release(failed)
            self.device = None


class Device:
    """The GPU as this process and its sibling processes share it: one factorization at a time.

    lock is held during a factorization and its back-solves, and seats counts the processes that
    may still open the GPU. Jobs that find the GPU busy or unusable are solved on the CPU.
    """

    def __init__(self, lock=None, seats=None):
        self.lock = threading.Lock() if lock is None else lock
        self.seats = seats
        self.api = None
        self.failures = 0
        self.closed = self.missing = False

    def _open(self):
        if self.api is None and not self.closed:
            self.closed = True
            if self.seats is None or self.seats.acquire(False):
                try:
                    self.api = _load()
                    self.closed = False
                except Exception:
                    self.missing = True
                    if self.seats is not None:
                        self.seats.release()
        return not self.closed

    def release(self, failed):
        # Two failures in a row leave the rest of the work to the CPU.
        self.failures = self.failures + 1 if failed else 0
        self.closed = self.closed or self.failures >= 2
        self.lock.release()

    def factorizer(self, notes):
        """A factorize(matrix) for network.solve, which adds what happened to notes."""

        def factorize(matrix):
            if matrix.shape[0] < MINIMUM or self.closed or not self.lock.acquire(False):
                return superlu(matrix)
            if not self._open():
                self.lock.release()
                if self.missing:
                    notes.add(MISSING)
                return superlu(matrix)
            return _Guarded(matrix, self, notes)

        return factorize


def probe(side=120):
    """Solve a small sheet on the GPU and on the CPU. Returns whether they agree, and a line about it."""
    if not installed():
        return False, f"nvmath-python이 설치되어 있지 않습니다 · {INSTALL}"
    try:
        api = _load()
    except Exception as error:
        return False, f"nvmath-python을 불러올 수 없습니다 · {type(error).__name__}: {error}"[:300]
    # A square grid of unit conductances, grounded along one side.
    index = np.arange(side * side).reshape(side, side)
    pairs = np.concatenate(
        (
            np.stack((index[:, :-1].ravel(), index[:, 1:].ravel())),
            np.stack((index[:-1].ravel(), index[1:].ravel())),
        ),
        axis=1,
    )
    graph = coo_array((np.ones(pairs.shape[1]), pairs), shape=(side * side,) * 2).tocsr()
    graph = graph + graph.T
    degree = np.asarray(graph.sum(axis=1)).ravel()
    degree[index[0]] += 1.0
    matrix = (coo_array((degree, (index.ravel(), index.ravel())), shape=graph.shape) - graph).tocsr()
    rhs = np.zeros((side * side, 2), order="F")
    rhs[index[-1, 0], 0] = rhs[index[side // 2, side // 2], 1] = 1.0
    try:
        solver = _Cudss(matrix, api)
        try:
            found = solver.solve(rhs)
        finally:
            solver.close()
    except Exception as error:
        return False, f"GPU 분해 실패 · {type(error).__name__}: {error}"[:300]
    expected = superlu(matrix).solve(rhs)
    error = float(np.abs(found - expected).max() / np.abs(expected).max())
    if error > 1e-8:
        return False, f"GPU 결과가 CPU와 다릅니다 · 최대 상대 오차 {error:.1e}"
    return True, f"GPU 분해 확인 · 미지수 {side * side:,}개 · CPU 대비 최대 상대 오차 {error:.1e}"


def _report(link):
    link.send(probe())


def examine(timeout=180.0):
    """probe() in a process of its own, so that a failing driver cannot take the caller with it."""
    context = multiprocessing.get_context("spawn")
    here, there = context.Pipe(False)
    process = context.Process(target=_report, args=(there,), daemon=True)
    try:
        process.start()
    except OSError:
        here.close()
        return False, "GPU 확인 실패 · 확인 프로세스를 시작할 수 없습니다."
    finally:
        there.close()
    answered = False
    try:
        if not here.poll(timeout):
            return False, "GPU 확인 시간 초과"
        answer = here.recv()
        answered = True
        return answer
    except (EOFError, OSError):
        return False, "GPU 확인 실패 · 확인 프로세스가 비정상 종료되었습니다."
    finally:
        here.close()
        process.join(5.0 if answered else 0.0)
        if process.is_alive():
            process.terminate()
            process.join(5.0)
