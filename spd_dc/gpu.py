"""Factorization of large sheet systems on an NVIDIA GPU, with cuDSS through nvmath-python.

Nothing here is needed on the CPU path, and the packages are only imported on first use, in a
process that the application can lose. Before the GPU is used, a process of its own solves a
small system on it. Every solution is checked against the equations on the CPU, and SuperLU
takes over when the GPU fails.
"""

import multiprocessing
import os
import sys
import threading
import time
from contextlib import ExitStack
from importlib.util import find_spec
from typing import NamedTuple

import numpy as np
from scipy.sparse import coo_array, triu

from . import runtime
from .network import BATCH, superlu
from .resources import cores, serial

MINIMUM = 200_000  # unknowns below which a factorization stays on the CPU
PROCESSES = 2  # worker processes that may hold a context on the GPU
COLUMNS = 64  # most right-hand sides in one transfer
THREADS = 8  # most threads of the CPU that order the equations for one factorization
SIDES = (500, 1000)  # sides of the square sheets that compare() solves on the CPU and the GPU
TOLERANCE = 1e-11  # largest accepted residual, relative to the terms of an equation
USED = "GPU 분해 사용 (cuDSS)"
ITERATED = "GPU 반복 풀이 사용 (AMG)"
FAILED = "GPU 분해 실패 · CPU로 계산"
MISSING = "GPU 사용 불가 · CPU로 계산"
CRASHED = "GPU 연산 중 작업 프로세스 종료 · CPU로 다시 계산"
WITHDRAWN = (
    "GPU 연산 중 작업 프로세스가 종료되어, 다시 확인할 때까지 CPU로 계산합니다 · "
    "설정 메뉴의 GPU 상태에서 다시 확인할 수 있습니다."
)
SERIAL = "준비 단계는 스레드 1개 (cuDSS 스레딩 계층을 쓸 수 없음" + (
    " · Microsoft Visual C++ 재배포 가능 패키지의 vcomp140.dll 필요)"
    if sys.platform == "win32"
    else ")"
)
SPELLED = (
    "준비 단계는 스레드 1개 (GPU 구성 요소 폴더의 경로에 한글처럼 영문이 아닌 글자가 있어 "
    "cuDSS의 스레딩 계층을 쓰지 않음 · 환경 변수 SPD_DC_HOME에 영문 경로를 지정하고 "
    "구성 요소를 다시 설치하면 여러 스레드를 씀)"
)
# The same of the libraries that came with the application, in the folder of the program.
PLACED = (
    "준비 단계는 스레드 1개 (프로그램 설치 폴더의 경로에 한글처럼 영문이 아닌 글자가 있어 "
    "cuDSS의 스레딩 계층을 쓰지 않음 · 프로그램을 영문 경로의 폴더에 다시 설치하면 "
    "여러 스레드를 씀)"
)
REFUSED = "준비 단계는 스레드 1개 (cuDSS가 스레딩 계층을 받지 않음)"
# A packaged application brings the OpenMP runtime, and sends nobody for the one of Microsoft.
LACKING = "준비 단계는 스레드 1개 (프로그램에 든 cuDSS 스레딩 계층이나 OpenMP 런타임을 불러오지 못함)"
# What tells nvmath-python to make a solver without the threading layer that it would look for.
UNTHREADED = {"multithreading_lib": ""}
INSTALL = 'pip install "nvmath-python[cu12]"'
# What a check can find: the GPU works, the Python packages are missing, there is no GPU or
# driver, the libraries of NVIDIA are missing, or the GPU does not solve as it should.
READY, ABSENT, DRIVER, LIBRARY, BROKEN = "ready", "absent", "driver", "library", "broken"


class Verdict(NamedTuple):
    """What a check found: whether the GPU can be used, a line about it, and what was met."""

    ok: bool
    text: str
    kind: str = BROKEN
    device: str = ""  # name of the GPU
    library: str = ""  # version of cuDSS


def installed():
    """Whether nvmath-python can be imported here. It says nothing about the GPU itself."""
    try:
        return find_spec("nvmath") is not None
    except (ImportError, ValueError):
        return False


def _load(hosts=0):
    if hosts > 1:
        # The threading layer of cuDSS runs on OpenMP, whose pool a worker process was started
        # with at one thread. It reads this when it is loaded, which is here.
        os.environ["OMP_NUM_THREADS"] = str(hosts)
    runtime.activate()
    from nvmath.sparse import advanced

    return advanced


def _device():
    """Name of the first GPU. Raises where there is no NVIDIA driver or no GPU."""
    from cuda.core import Device as Cuda

    return str(Cuda(0).name)


def _libraries():
    """Version of cuDSS in this process. Raises where cuDSS, cuBLAS or NVRTC cannot be loaded."""
    from nvmath.bindings import cudss

    return ".".join(str(cudss.get_property(part)) for part in range(3))


_refused = False  # whether cuDSS did not take its threading layer in this process


def _alone():
    """Why cuDSS orders the equations on one thread here, in a few words for the user."""
    if not runtime.spelled():
        return PLACED if runtime.bundled() else SPELLED
    if _refused:
        return REFUSED
    return LACKING if runtime.packaged() else SERIAL


class _Cudss:
    """A positive definite matrix factorized on the GPU. It stays in the thread that made it."""

    threads = False

    def __init__(self, matrix, api, hosts=0, columns=None):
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
        self.width = max(1, min(columns or COLUMNS, COLUMNS, BATCH // (8 * max(size, 1))))
        # The right-hand sides are columns of one buffer of a fixed shape, in column-major order.
        self.buffer = np.zeros((size, self.width), order="F")
        kind = {
            "sparse_system_type": api.DirectSolverMatrixType.SPD,
            "sparse_system_view": api.DirectSolverMatrixViewType.UPPER,
        }

        def make(layered):
            options = api.DirectSolverOptions(**kind, **({} if layered else UNTHREADED))
            return api.DirectSolver(upper, self.buffer, options=options)

        # nvmath-python finds the threading layer beside cuDSS and gives cuDSS its path. Where
        # cuDSS cannot open it by that path, the solver is made without it, and orders the
        # equations on one thread. A solver that could not be made is tried once without it.
        global _refused
        layered = not _refused and runtime.spelled()
        try:
            self.solver = make(layered)
        except Exception:
            if not layered:
                raise
            self.solver = None
        if self.solver is None:
            self.solver = make(False)
            _refused = True
        try:
            # The equations are ordered on the CPU. A worker process keeps the thread pools of
            # its libraries at one thread, so cuDSS is told how many it may use here.
            self.hosts = 1
            if hosts > 1 and getattr(self.solver, "multithreading", False):
                try:
                    self.solver.plan_config.host_nthreads = hosts
                    self.hosts = hosts
                except Exception:
                    pass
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

    def __init__(self, matrix, device, notes, columns):
        self.matrix, self.device, self.notes = matrix, device, notes
        self.gpu = self.cpu = None
        try:
            self.gpu = _Cudss(matrix, device.api, device.hosts, columns)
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
    may still open the GPU. Jobs that find the GPU busy or unusable are solved on the CPU, and so
    are all once banned is set. hosts is the number of threads that order the equations. tell
    hears True before this process touches the GPU and False once it has left it, so that the
    process that started this one knows where it was if it is lost.
    """

    def __init__(self, lock=None, seats=None, banned=None, hosts=0, tell=None):
        self.lock = threading.Lock() if lock is None else lock
        self.seats, self.banned, self.hosts, self.tell = seats, banned, hosts, tell
        self.api = None
        self.failures = 0
        self.closed = self.missing = self.seated = False
        # The threads of one process ask for its seat at the same time. One of them takes it for all.
        self.asking = threading.Lock()

    def _say(self, on):
        if self.tell:
            try:
                self.tell(on)
            except Exception:
                pass  # the process that asked is gone

    def _seat(self):
        """Whether this process may open the GPU. It takes a seat that is free and touches no GPU."""
        with self.asking:
            # A process that has given the GPU up takes none: nothing would return it.
            if not self.seated and not self.closed:
                self.seated = self.seats is None or self.seats.acquire(False)
            return self.seated

    def _stand(self):
        with self.asking:
            if self.seated and self.seats is not None:
                self.seats.release()
            self.seated = False

    def _open(self):
        if self.api is None and not self.closed:
            if not self._seat():
                return False
            try:
                self.api = _load(self.hosts)
            except Exception:
                self.closed = self.missing = True
                self._stand()
        return not self.closed

    def retire(self):
        """A worker that is exiting will no longer use its CUDA context."""
        # Closed first, so that a thread which still asks does not take the seat that is returned.
        self.closed = True
        self._stand()
        self.api = None

    def _leave(self):
        self._say(False)
        self.lock.release()

    def release(self, failed):
        # Two failures in a row leave the rest of the work to the CPU.
        self.failures = self.failures + 1 if failed else 0
        self.closed = self.closed or self.failures >= 2
        self._leave()

    def multigrid(self, levels, solve, notes, log, check):
        """Overlap CPU hierarchy setup for other terminals with one GPU V-cycle at a time."""
        # The wait below is for the GPU. A process that has no seat on it solves on the CPU at
        # once, and asks again at its next solve, when a process that had one may have ended.
        if self.closed or not self._seat():
            return None
        while not self.closed and not (self.banned is not None and self.banned.is_set()):
            check()
            if self.lock.acquire(True, 0.25):
                break
        else:
            return None
        self._say(True)
        failed = False
        try:
            if not self._open():
                return None
            from .cuda_cycle import cycle

            with ExitStack() as stack:
                preconditioner, iterate = cycle(levels, stack, log)
                result = solve(preconditioner, "GPU", iterate)
            notes.add(ITERATED)
            return result
        except Exception as exc:
            check()
            failed = True
            notes.add("GPU 반복 풀이 실패 · CPU로 재계산")
            log(f"CPU 반복 풀이로 전환 · {_brief(exc)}")
            return None
        finally:
            self.release(failed)

    def factorizer(self, notes, columns=None):
        """A factorize(matrix) for network.solve, which adds what happened to notes."""

        def factorize(matrix):
            banned = self.banned is not None and self.banned.is_set()
            if matrix.shape[0] < MINIMUM or self.closed or banned or not self.lock.acquire(False):
                return superlu(matrix)
            if not self._seat():
                # Nothing of the GPU was touched, so there is nothing to tell of.
                self.lock.release()
                return superlu(matrix)
            self._say(True)
            if not self._open():
                self._leave()
                if self.missing:
                    notes.add(MISSING)
                return superlu(matrix)
            return _Guarded(matrix, self, notes, columns)

        return factorize


def _brief(error):
    return f"{type(error).__name__}: {error}"[:240]


def _system(side):
    """A square grid of unit conductances, grounded along one side, with two columns of currents."""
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
    return matrix, rhs


def probe(side=120):
    """Solve a small sheet on the GPU and on the CPU, and tell what was found on the way."""
    if not installed():
        return Verdict(False, f"GPU 연산용 Python 패키지(nvmath-python)가 없습니다 · {INSTALL}", ABSENT)
    packages = "GPU 연산용 Python 패키지를 불러올 수 없습니다 · "
    device = library = ""
    absent = missing = api = None
    hosts = min(THREADS, cores())
    # The packages are loaded as a worker process loads them, nvmath-python first. The libraries
    # are looked at even without a GPU, and the GPU without them, so that the answer tells both.
    try:
        api = _load(hosts)
    except ImportError as error:
        return Verdict(False, packages + _brief(error), ABSENT)
    except Exception as error:
        missing = error
    else:
        try:
            library = _libraries()
        except Exception as error:
            missing = error
    try:
        device = _device()
    except ImportError as error:
        return Verdict(False, packages + _brief(error), ABSENT, library=library)
    except Exception as error:
        absent = error
    if absent is not None:
        text = f"NVIDIA GPU 또는 그래픽 드라이버를 찾지 못했습니다 · {_brief(absent)}"
        return Verdict(False, text, DRIVER, device, library)
    if missing is not None:
        text = f"NVIDIA 연산 라이브러리(cuDSS·cuBLAS·NVRTC)를 불러올 수 없습니다 · {_brief(missing)}"
        return Verdict(False, text, LIBRARY, device, library)
    matrix, rhs = _system(side)
    try:
        solver = _Cudss(matrix, api, hosts, columns=rhs.shape[1])
        try:
            found = solver.solve(rhs)
            threads = solver.hosts
        finally:
            solver.close()
    except Exception as error:
        return Verdict(False, f"GPU 분해 실패 · {_brief(error)}", BROKEN, device, library)
    expected = superlu(matrix).solve(rhs)
    error = float(np.abs(found - expected).max() / np.abs(expected).max())
    if error > 1e-8:
        text = f"GPU 결과가 CPU와 다릅니다 · 최대 상대 오차 {error:.1e}"
        return Verdict(False, text, BROKEN, device, library)
    text = (
        f"GPU 분해 확인 · {device or 'NVIDIA GPU'} · cuDSS {library} · "
        f"미지수 {side * side:,}개 · CPU 대비 최대 상대 오차 {error:.1e}"
    )
    if hosts > 1 and threads == 1:
        # Without its threading layer, cuDSS orders the equations of a sheet on one thread.
        text += f" · {_alone()}"
    return Verdict(True, text, READY, device, library)


class _Silent(Exception):
    """The process that was asked gave no answer."""


def _apart(target, timeout, check, hear=None, given=()):
    """Run target(link, *given) in a process of its own, and return what it sends as its answer.

    A failing driver then takes that process with it and not the caller. The process starts as
    a worker process does, without thread pools. What it reports on the way goes to hear, and
    check is called while it works: either may raise to give up.
    """
    context = multiprocessing.get_context("spawn")
    here, there = context.Pipe(False)
    process = context.Process(target=target, args=(there, *given), daemon=True)
    try:
        with serial():
            process.start()
    except (OSError, AssertionError) as error:
        # No resources for another process, or this is itself a process that may start none.
        here.close()
        raise _Silent("확인 프로세스를 시작할 수 없습니다.") from error
    finally:
        there.close()
    answered = False
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                message = here.recv() if here.poll(0.1) else None
                # A process that ended before it took its end of the pipe leaves that end open
                # here, and no end of the stream is ever seen. What it sent before is read first.
                if message is None and not process.is_alive() and not here.poll(0):
                    raise EOFError
            except (EOFError, OSError):
                raise _Silent("확인 프로세스가 비정상 종료되었습니다.") from None
            if message is not None:
                kind, *rest = message
                if kind == "answer":
                    answered = True
                    return rest[0]
                if hear:
                    hear(*rest)
            # Whatever check raises ends the wait, and is not taken for a failure of the process.
            check()
            if time.monotonic() > deadline:
                raise _Silent("시간 초과")
    finally:
        here.close()
        process.join(5.0 if answered else 0.0)
        if process.is_alive():
            process.terminate()
            process.join(5.0)


def _report(link):
    link.send(("answer", tuple(probe())))


def examine(timeout=180.0, check=lambda: None):
    """probe() in a process of its own. check is called while it works, and may raise to give up."""
    if not installed():
        # With no package to load there is no driver to fail, and the answer needs no process.
        return probe()
    try:
        return Verdict(*_apart(_report, timeout, check))
    except _Silent as error:
        return Verdict(False, f"GPU 확인 실패 · {error}")


def _race(link, sides):
    """Factorize and solve square sheets of these sides on the CPU and on the GPU, and time both."""

    def tell(part, text):
        link.send(("part", part, f"GPU 성능 비교   ·   {text}"))

    try:
        tell(0.0, "GPU 준비 중")
        hosts = min(THREADS, cores())
        began = time.perf_counter()
        api = _load(hosts)
        # The first factorization of a process also pays for the start of the GPU.
        _Cudss(_system(40)[0], api, hosts, columns=1).close()
        start = time.perf_counter() - began
        rows = []
        # The work grows about as the unknowns to the power of one and a half.
        total = sum(side**3 for side in sides)
        done = 0.02 * total
        for side in sides:
            matrix, rhs = _system(side)
            size = side * side
            tell(done / (1.04 * total), f"미지수 {size:,}개   ·   CPU")
            began = time.perf_counter()
            factor = superlu(matrix)
            for column in range(rhs.shape[1]):
                factor.solve(np.ascontiguousarray(rhs[:, column]))
            cpu = time.perf_counter() - began
            del factor
            done += 0.8 * side**3
            tell(done / (1.04 * total), f"미지수 {size:,}개   ·   GPU")
            began = time.perf_counter()
            solver = _Cudss(matrix, api, hosts, columns=rhs.shape[1])
            try:
                solver.solve(rhs)
            finally:
                solver.close()
            rows.append((size, cpu, time.perf_counter() - began))
            done += 0.2 * side**3
        link.send(("answer", (start, rows, "")))
    except Exception as error:
        link.send(("answer", (0.0, [], _brief(error))))


def compare(report=lambda part, text: None, check=lambda: None, sides=SIDES, timeout=3600.0):
    """Time the CPU and the GPU on sheets of two sizes, in a process of its own.

    Each time is that of a factorization and two solutions, as a worker process would spend it:
    the CPU on one thread. Returns the seconds that the first use of the GPU took in that
    process, and a row (unknowns, seconds on the CPU, seconds on the GPU) for each size.
    """
    try:
        start, rows, failure = _apart(_race, timeout, check, report, (tuple(sides),))
    except _Silent as error:
        raise RuntimeError(f"GPU 성능 비교 실패 · {error}") from error
    if failure:
        raise RuntimeError(f"GPU 성능 비교 실패 · {failure}")
    return start, rows


_session = {"verdict": None}  # what the check of this session found
_checking = threading.Lock()


def verdict():
    """What the last check found, or None before the first one of this session."""
    return _session["verdict"]


def settle(found):
    """Take found for what a check found, or forget the last check with None."""
    _session["verdict"] = found


def check(again=False, wait=lambda: None):
    """Whether the GPU can be used: examine() once in a session, and what it found from then on.

    again asks anew. wait is called while another thread or the check is at work, and may raise.
    """
    while not _checking.acquire(timeout=0.1):
        wait()
    try:
        if again or _session["verdict"] is None:
            _session["verdict"] = examine(check=wait)
        return _session["verdict"]
    finally:
        _checking.release()


def withdraw():
    """Leave the GPU alone until it is checked again, after a process was lost on it."""
    found = _session["verdict"]
    _session["verdict"] = Verdict(False, WITHDRAWN, BROKEN, *(found[3:] if found else ()))
