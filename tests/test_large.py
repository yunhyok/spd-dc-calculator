"""Check the large-plane path against exact networks and independent sparse factorizations."""

import sys
from math import acosh, pi
from types import SimpleNamespace

import numpy as np
import pytest
from shapely import Point, box, union_all
from test_parallel import DST, SRC, here, layout

from spd_dc import gpu, large
from spd_dc.measure import MODES, Settings, calculate
from spd_dc.network import solve
from spd_dc.resources import Team
from spd_dc.sheet import sheet


def graph_of(size, edges):
    block = large.compress(np.asarray(edges, dtype=float), size)
    return large.assemble([block], size, np.arange(size), lambda: None)


def measure(graph, pairs, *, device=None, check=lambda: None, **options):
    log, progress, notes = [], [], set()
    values = large.measure(
        graph, pairs, Team(size=2), device, notes, check, progress.append, log.append, **options
    )
    assert progress[-1] == 1 and progress == sorted(progress)
    return values, notes, log


def test_parallel_paths_shared_pins_and_floating_islands():
    # Two 2-ohm routes through disconnected islands. A third one is not energized.
    graph = graph_of(10, [(0, 2, 0.5), (2, 0, 0.5), (2, 3, 1), (4, 5, 0.5), (6, 7, 1), (3, 3, 5)])
    pairs = [([0, 4, 6], [3, 5, 8]), ([0], [3]), ([3], [6]), ([0, 3], [3]), ([4], [5])]
    result, _, _ = measure(graph, pairs)
    assert result == pytest.approx([1, 2, np.inf, 0, 2])
    with pytest.raises(InterruptedError):
        measure(graph, pairs, check=lambda: (_ for _ in ()).throw(InterruptedError()))


def test_weak_devices_between_conductors_same_as_direct_solver():
    # Three chains of copper. Weak devices alone join the first two, and the third to both.
    copper = [(0, 1, 50), (1, 2, 80), (2, 3, 40), (4, 5, 70), (5, 6, 30), (6, 7, 90), (8, 9, 60)]
    weak = np.array([(1, 4, 2e-9), (3, 6, 5e-10), (2, 8, 1e-4), (9, 5, 3e-5), (0, 3, 1e-6)])
    graph, apart = large.bridges(graph_of(10, copper), weak)
    assert len(apart) == 4 and graph[0, 3] == graph[3, 0] == 1e-6
    pairs = [([0], [7]), ([0, 2], [5, 7]), ([0], [3]), ([0, 4], [3]), ([8], [9]), ([1], [4])]

    def exact(devices):
        edges = copper + devices.tolist()
        return [solve(10, edges, a, b, MODES[0], mixed=True)[0, 0] for a, b in pairs]

    values, notes, _ = measure(graph, pairs, weak=apart)
    assert values == pytest.approx(exact(weak), rel=1e-12) and len(notes) == 1
    # Devices too weak to change a pair beyond the tolerance of its own solve cost it nothing more.
    weak[:4, 2] *= 1e-6
    values, notes, log = measure(graph, pairs[2:5], weak=weak[:4])
    assert values == pytest.approx(exact(weak)[2:5], rel=large.TOL) and not notes
    assert not any("도체 구간" in line for line in log)
    # A device from a conductor to itself is left out, and nothing then joins the two sides.
    alone, rest = large.bridges(graph_of(4, [(0, 1, 5), (2, 3, 5)]), np.array([(1.0, 1.0, 1e-6)]))
    assert not len(rest) and alone.nnz == 4
    assert measure(alone, [([0], [3])], weak=np.array([(1.0, 0.0, 1e-9)]))[0] == [np.inf]


def test_compression_sums_duplicate_edges_and_removes_merged_loops():
    rows = np.tile([[0, 1, 0.5], [1, 0, -0.25], [1, 2, 0.25], [0, 3, 1]], (15000, 1))
    block = large.compress(rows, 4)
    graph = large.assemble([block], 4, np.array([0, 1, 2, 0]), lambda: None)
    assert graph.nnz == 4 and graph[1, 0] == graph[2, 1] == 3750
    for bad in ([-1, 1, 2], [2.5, 3, 1], [2, 6, 9], [1, 2, np.nan]):
        with pytest.raises(ValueError):
            graph_of(5, [bad])


@pytest.mark.parametrize("method", ["standard", "precision"])
def test_multilayer_multiple_refdes_same_as_direct_solver(monkeypatch, tmp_path, method):
    board = layout(tmp_path)
    options = Settings(analysis=method)

    def run():
        return calculate(board, SRC, DST, MODES[0], ["VDD"], options, performance=here(monkeypatch))

    reference = run()
    monkeypatch.setattr(large, "DIRECT_LIMIT", 1)
    report = run()
    assert "다중격자" in report.stats["VDD"][1]
    assert len(report.rows) == len(reference.rows) == 4
    for a, b in zip(report.rows, reference.rows, strict=True):
        assert (a.src, a.dst, a.status) == (b.src, b.dst, "OK")
        assert a.ohm == pytest.approx(b.ohm, rel=1e-7)


def test_condensed_close_contacts_are_distinct_and_reciprocal():
    copper = box(-0.004, -0.004, 0.004, 0.004)
    pins = [(-50e-6, 0, 0, 20e-6), (50e-6, 0, 1, 20e-6)]
    size, edges, _ = sheet(copper, pins, 1, 50e-6, 2, lambda: None, adaptive=True, background=0.2e-3)
    result, _, log = measure(graph_of(size, edges), [([0], [1]), ([1], [0])])
    assert result[0] == pytest.approx(acosh(50 / 20) / pi, rel=0.02)
    assert result[1] == pytest.approx(result[0], rel=1.0e-7)
    assert any("상대 잔차" in line for line in log)


def test_antipads_and_repeated_quads_against_fine_sheet():
    holes = union_all([Point(i * 0.55e-3, 0).buffer(0.22e-3, quad_segs=8) for i in range(-4, 5)])
    copper = box(-0.004, -0.004, 0.004, 0.004) - holes
    contacts = []
    for y in (-0.55e-3, 0.55e-3):
        for x in np.arange(-2, 3) * 0.55e-3:
            for a in (-50e-6, 50e-6):
                for b in (-50e-6, 50e-6):
                    contacts.append((x + a, y + b, len(contacts), 30e-6))
    source, sink = list(range(20)), list(range(20, 40))
    size, edges, count = sheet(copper, contacts, 1, 50e-6, 40, lambda: None, adaptive=True)
    direct = solve(size, edges, source, sink, MODES[0], fem=True)[0, 0]
    n, links, reduced = sheet(
        copper, contacts[::-1], 1, 50e-6, 40, lambda: None, adaptive=True, background=0.2e-3
    )
    result, _, _ = measure(graph_of(n, links), [(source, sink)])
    assert result[0] == pytest.approx(direct, rel=0.025)
    assert reduced < count / 2


def test_mixed_sign_sheet_couplings_keep_their_energy():
    # A condensed cell can have a negative edge. This one is passive with G = 1/2 - 1/3.
    count = 1024
    edges = []
    for i in range(0, 2 * count, 2):
        edges.extend([(i, i + 1, 1), (i + 1, i + 2, 1), (i, i + 2, -1 / 3)])
    graph = graph_of(2 * count + 1, edges)
    result, _, _ = measure(graph, [([0], [2 * count])])
    assert result[0] == pytest.approx(6 * count, rel=1e-6)


def test_nonconvergence_and_bad_solution_are_never_reported(monkeypatch):
    graph = graph_of(3, [(0, 1, 1), (1, 2, 1)])
    for info in [1, 0]:
        monkeypatch.setattr(large, "cg", lambda *args, rc=info, **kwargs: (np.zeros(1), rc))
        with pytest.raises(ArithmeticError, match="검증 실패"):
            measure(graph, [([0], [2])])


def test_failed_gpu_cycle_releases_resources_and_reuses_cpu_hierarchy(monkeypatch):
    device = gpu.Device()
    device.api = True
    closed = []

    def unavailable(levels, stack, log):
        stack.callback(closed.append, True)
        raise MemoryError("VRAM")

    monkeypatch.setitem(sys.modules, "spd_dc.cuda_cycle", SimpleNamespace(cycle=unavailable))
    graph = graph_of(801, [(i, i + 1, 1) for i in range(800)])
    values, notes, log = measure(graph, [([0], [800])], device=device)
    assert values == pytest.approx([800], rel=1.0e-6)
    assert closed == [True] and not device.lock.locked()
    assert gpu.ITERATED not in notes and any("VRAM" in entry for entry in log)


def test_gpu_workspace_includes_vectors_and_coarse_grid():
    from spd_dc.cuda_cycle import _storage

    a, r, p = (
        SimpleNamespace(shape=(n, m), nnz=k)
        for n, m, k in [(257, 257, 900), (18, 257, 510), (257, 18, 510)]
    )
    levels = [SimpleNamespace(A=a, R=r, P=p), SimpleNamespace(A=SimpleNamespace(shape=(18, 18)))]
    # Three CSR operators, five level vectors, two coarse vectors.
    cycle = 4 * (258 + 19 + 258) + 8 * 1920 + 20 * 257 + 8 * 18
    assert _storage(levels) == (cycle, cycle + 4 * 900 + 24 * 257 + 2 * 8)


def test_reported_gpu_convergence_checked_on_cpu(monkeypatch):
    from spd_dc import cuda_cycle

    device = gpu.Device()
    device.api = True

    def incorrect(rhs, tolerance, steps, monitor):
        monitor(0.0)
        return np.zeros_like(rhs), 0

    monkeypatch.setattr(cuda_cycle, "cycle", lambda *args: (None, incorrect))
    graph = graph_of(801, [(i, i + 1, 1) for i in range(800)])
    values, notes, log = measure(graph, [([0], [800])], device=device)
    assert values == pytest.approx([800], rel=1e-6)
    assert gpu.ITERATED not in notes and not device.lock.locked()
    assert any(large.BAD_SOLUTION in line for line in log)
    assert any("CPU 수렴" in line for line in log)


def grid(n, source=1.0, sink=1.0):
    """An n by n grid of unit conductances. One element joins each electrode to a node of it."""
    index = np.arange(n * n).reshape(n, n) + 2
    rows = [
        np.column_stack((index[:, :-1].ravel(), index[:, 1:].ravel(), np.ones(n * (n - 1)))),
        np.column_stack((index[:-1].ravel(), index[1:].ravel(), np.ones(n * (n - 1)))),
        [(0, index[n // 4, n // 4], source), (1, index[3 * n // 4, 3 * n // 4], sink)],
    ]
    return n * n + 2, np.vstack(rows)


@pytest.mark.parametrize("stiff", [1e3, 1e6, 1e8, 1e10])
def test_stiff_element_at_an_electrode_is_solved_from_both_sides(stiff):
    # A pin without a pad that a trace of a few nanometres joins to its route is such an element.
    # The right-hand side grows with it, and a residual that is small beside that right-hand side
    # is not yet small beside the current.
    size, edges = grid(60, source=stiff)
    direct = solve(size, edges, [0], [1], MODES[0])[0, 0]
    values, _, log = measure(graph_of(size, edges), [([0], [1]), ([1], [0])])
    assert values == pytest.approx([direct, direct], rel=2e-5)
    assert sum("수렴" in line for line in log) == 2


def test_gpu_solver_is_asked_again_for_what_it_left(monkeypatch):
    from spd_dc import cuda_cycle

    device = gpu.Device()
    device.api = True
    size, edges = grid(60, source=1e8)
    graph = graph_of(size, edges)
    matrix = (-graph[2:][:, 2:]).tolil()
    matrix.setdiag(np.asarray(graph.sum(axis=1)).ravel()[2:])
    matrix = matrix.tocsr()
    asked = []

    def resident(rhs, tolerance, steps, monitor):
        # As the conjugate gradients on the device: from zero, and it tells its own residual.
        asked.append((np.linalg.norm(rhs), tolerance, steps))
        found = large.cg(matrix, rhs, rtol=tolerance, maxiter=5000)[0]
        for _ in range(5):
            monitor(np.linalg.norm(matrix @ found - rhs) / np.linalg.norm(rhs))
        return found, 0

    monkeypatch.setattr(cuda_cycle, "cycle", lambda *args: (None, resident))
    direct = solve(size, edges, [0], [1], MODES[0])[0, 0]
    values, notes, log = measure(graph, [([0], [1])], device=device)
    assert values == pytest.approx([direct], rel=2e-5)
    assert gpu.ITERATED in notes and not device.lock.locked()
    # The first call is for the whole right-hand side, each later one for the residual that is left.
    assert len(asked) > 1 and asked[0][1] == large.TOL
    assert all(later[0] < 1e-6 * asked[0][0] for later in asked[1:])
    assert all(later[1] == large.GAIN for later in asked[1:])
    assert [steps for _, _, steps in asked] == [large.MAX_STEPS - 5 * k for k in range(len(asked))]
    # What the log shows of a later call is its residual beside the first right-hand side.
    shown = [
        float(line.rsplit(" ", 1)[1]) for line in log if "회 · 상대 잔차" in line and "반복" in line
    ]
    assert len(shown) == 1 + len(asked) and shown == sorted(shown, reverse=True)
    assert shown[-1] < 1e-9


def test_solver_that_never_gets_there_is_not_asked_for_ever(monkeypatch):
    calls = []

    def poor(matrix, rhs, **options):
        calls.append(options["maxiter"])
        options["callback"](np.zeros(len(rhs)))
        return 0.5 * np.linalg.solve(matrix.toarray(), rhs), 0

    monkeypatch.setattr(large, "cg", poor)
    with pytest.raises(ArithmeticError, match="검증 실패"):
        measure(graph_of(4, [(0, 1, 1), (1, 2, 1), (2, 3, 1)]), [([0], [3])])
    assert len(calls) == large.PASSES and calls == sorted(calls, reverse=True)
