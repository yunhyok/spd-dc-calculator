"""Cores and memory of this computer, and the limits and thread teams that follow from them."""

import os
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from queue import Empty, SimpleQueue

GIB = 1024**3
WORKER_BYTES = GIB  # memory set aside for one worker process before it holds a large mesh
POOLS = ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS")


@contextmanager
def serial():
    """While this holds, a process that is started gets linear algebra libraries without thread pools."""
    saved = {name: os.environ.get(name) for name in POOLS}
    os.environ.update(dict.fromkeys(POOLS, "1"))
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def cores():
    """Logical processors this process may use."""
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except AttributeError:
        return max(1, os.cpu_count() or 1)


def memory():
    """Installed and available physical memory in bytes, zero where the system does not tell."""
    try:
        if sys.platform == "win32":
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                    (name, ctypes.c_ulonglong)
                    for name in ("total", "free", "page", "page_free", "space", "space_free", "more")
                ]

            status = Status()
            status.length = ctypes.sizeof(Status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.total), int(status.free)
            return 0, 0
        page = os.sysconf("SC_PAGE_SIZE")
        total = page * os.sysconf("SC_PHYS_PAGES")
        try:
            # Memory that holds cached files is available as well.
            with open("/proc/meminfo", encoding="ascii") as stream:
                for line in stream:
                    if line.startswith("MemAvailable:"):
                        return total, 1024 * int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
        try:
            return total, page * os.sysconf("SC_AVPHYS_PAGES")
        except (OSError, ValueError):
            return total, total
    except (AttributeError, OSError, ValueError):
        return 0, 0


def scarce():
    """Whether so little memory is available that starting more work at once is a risk."""
    total, free = memory()
    return bool(total) and free < max(2 * GIB, total // 8)


@dataclass(frozen=True)
class Performance:
    workers: int = 0  # processes and threads at work, zero for one per core
    gpu: bool = True  # factorize large sheets on an NVIDIA GPU, where a check finds one that works

    def __post_init__(self):
        if not 0 <= self.workers <= 4096:
            raise ValueError("병렬 작업 수를 확인해 주세요.")


@dataclass(frozen=True)
class Limits:
    objects: int = 800_000  # Node, Trace and Via records of one NET
    vertices: int = 500_000  # mesh vertices of one NET
    cells: int = 500_000  # grid cells of one copper polygon
    budget: int = 150_000  # seeds spent on refining the mesh around the electrodes of one polygon


def limits(total=None):
    """Sizes one NET may reach, growing with the installed memory.

    A mesh of 2.6 million vertices took 8 GB to factorize, so the largest one takes about a
    fifth of the memory. SuperLU indexes its factors with 32-bit integers, about 90 for each
    vertex at that size, which bounds the mesh whatever the memory.
    """
    if total is None:
        total = memory()[0]
    scale = total / GIB
    vertices = int(min(max(60_000 * scale, 500_000), 8_000_000))
    return Limits(
        objects=int(min(max(50_000 * scale, 800_000), 16_000_000)),
        vertices=vertices,
        cells=2 * vertices if vertices > 500_000 else 500_000,
        budget=int(min(max(0.3 * vertices, 150_000), 2_000_000)),
    )


def workers(jobs, requested=0):
    """Worker processes for a number of independent jobs: one per core, as far as memory allows."""
    count = cores()
    if requested:
        count = min(count, max(1, int(requested)))
    else:
        total = memory()[0]
        if total:
            count = min(count, max(1, int(0.75 * total / WORKER_BYTES)))
    return max(1, min(count, jobs))


class Team:
    """Threads of one job: the thread that calls map(), and helpers while cores are free.

    tokens counts the free cores beyond the one of each caller. Jobs in several worker
    processes draw on the same count. No thread waits for a core, so one that is lost with a
    process only costs speed.
    """

    def __init__(self, tokens=None, size=1):
        self.shared = tokens is not None
        self.tokens = threading.Semaphore(max(0, size - 1)) if tokens is None else tokens

    def map(self, function, items, check=lambda: None, *, costs=None, capacity=None):
        """function(item) for every item, in this thread and in helpers, results in the order of items."""
        items = list(items)
        results = [None] * len(items)
        pending = SimpleQueue()
        order = range(len(items))
        if costs is not None:
            order = sorted(order, key=costs.__getitem__, reverse=True)
        for k in order:
            pending.put(k)
        stop = threading.Event()
        errors = []
        helpers = []

        def work():
            try:
                while not stop.is_set():
                    try:
                        k = pending.get_nowait()
                    except Empty:
                        break
                    results[k] = function(items[k])
            except BaseException as error:
                errors.append(error)
                stop.set()
            finally:
                self.tokens.release()

        def hire():
            while len(helpers) < (capacity or len(items)) - 1 and not pending.empty():
                if capacity and scarce():
                    break
                if not self.tokens.acquire(False):
                    break
                try:
                    helper = threading.Thread(target=work, daemon=True)
                    helper.start()
                except (RuntimeError, MemoryError):
                    self.tokens.release()
                    break
                helpers.append(helper)

        def borrow():
            # Other NETs can finish while the caller is still triangulating its first sheet.
            while not pending.empty() and not stop.wait(0.2):
                hire()

        watcher = None
        try:
            if costs is not None and self.shared and len(items) > 1:
                hire()
                if len(helpers) < (capacity or len(items)) - 1 and not pending.empty():
                    try:
                        watcher = threading.Thread(target=borrow, daemon=True)
                        watcher.start()
                    except (RuntimeError, MemoryError):
                        watcher = None
            while not stop.is_set():
                if watcher is None:
                    hire()
                check()
                try:
                    k = pending.get_nowait()
                except Empty:
                    break
                results[k] = function(items[k])
        except BaseException:
            stop.set()
            raise
        finally:
            if watcher:
                stop.set()
                watcher.join()
            for helper in helpers:
                helper.join()
        if errors:
            raise errors[0]
        return results


ALONE = Team()
