"""Compressed conductance graphs and energy solves for oversized lumped plane stacks."""

import threading
from collections import defaultdict
from itertools import combinations

import numpy as np
from scipy.sparse import coo_array
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import cg

from . import network
from .resources import GIB, memory

DIRECT_LIMIT = 8_000_000
MAX_INDEX = np.iinfo(np.int32).max
TOO_BIG = "대형 도체 행렬이 너무 큽니다. 메시 간격이나 해석 범위를 확인해 주세요."
BAD_SOLUTION = "대형 도체 반복 풀이의 잔차 또는 전류 검증 실패"
TOL = 1e-7
MAX_STEPS = 400
PASSES = 4  # the solve, and up to three more on the residual that it leaves
GAIN = 1e-3  # the share of that residual which one more pass may leave
WEAK = 1e-3  # siemens: a device above 1 kΩ is not added to the copper that it alone joins


def compress(edges, size):
    """Sum parallel FEM edges before keeping a sheet, using only 32-bit indices."""
    if size > MAX_INDEX or len(edges) >= MAX_INDEX:
        raise ValueError(TOO_BIG)
    ends = edges[:, :2]
    if not np.isfinite(edges).all() or (ends < 0).any() or (ends >= size).any():
        raise ValueError("대형 도체 행렬에 잘못된 정점 또는 전도도가 있습니다.")
    i, j = ends.astype(np.int32).T
    if not np.array_equal(ends, np.column_stack((i, j))):
        raise ValueError("대형 도체 행렬의 정점 번호를 확인해 주세요.")
    a, b = np.minimum(i, j), np.maximum(i, j)
    if len(edges) < 50000:
        return a, b, edges[:, 2].copy()
    m = coo_array((edges[:, 2], (a, b)), shape=(size, size)).tocsr()
    m.eliminate_zeros()
    m = m.tocoo()
    return m.row, m.col, m.data


def assemble(blocks, size, mapping, check):
    """Only the leading contact IDs need remapping. No dense (edges x 3) stack."""
    if 2 * sum(len(q[0]) for q in blocks) + size >= MAX_INDEX:
        raise ValueError(TOO_BIG)
    i, j, values = (np.concatenate(parts) for parts in zip(*blocks, strict=True))
    blocks.clear()
    for ends in (i, j):
        check()
        contacts = ends < len(mapping)
        ends[contacts] = mapping[ends[contacts]]
    values[i == j] = 0
    check()
    graph = coo_array((values, (i, j)), shape=(size, size)).tocsr()
    del i, j, values
    graph = graph + graph.T
    graph.eliminate_zeros()
    if not np.isfinite(graph.data).all():
        raise ArithmeticError("대형 도체 전도도 범위 초과")
    return graph


def bridges(graph, weak):
    """Add the weak devices that other conductors bypass to graph, and return the rest of them.

    The current through a device that alone joins two conductors is rounded away beside their own
    once it is in the matrix. measure() solves those conductors apart and joins them afterwards.
    """
    i, j = weak[:, :2].astype(np.int32).T
    _, labels = connected_components(graph, directed=False)
    inner = labels[i] == labels[j]
    apart = weak[~inner]
    inner &= i != j
    if inner.any():
        extra = coo_array((weak[inner, 2], (i[inner], j[inner])), shape=graph.shape).tocsr()
        graph = graph + extra + extra.T
    return graph, apart


def _held(count):
    """Sets of terminals to hold at 1 V against the others, for the conductance between each two."""
    ones = [(i,) for i in range(count)]
    if count == 2:
        return ones[:1]
    return ones + [two for two in combinations(range(count), 2) if count > 4 or count == 4 and 0 in two]


def _between(names, held, flows):
    """Edges of the network that a conductor is between its terminals, from the currents of _held."""
    flow = dict(zip(held, flows, strict=True))

    def current(*side):
        rest = tuple(i for i in range(len(names)) if i not in side)
        return flow[side] if side in flow else flow[rest] if rest else 0.0

    for a, b in combinations(range(len(names)), 2):
        # What a and b hold against the rest together misses only what flows between the two.
        g = (current(a) + current(b) - current(a, b)) / 2
        if g:
            yield names[a], names[b], g


def _pair(graph, labels, degree, source, sink, device, notes, check, progress, log, coarse_mesh):
    """Apply 1 V and 0 V to the two groups. All other pins individually float."""
    from pyamg import ruge_stuben_solver

    check()
    s, d = np.unique(source), np.unique(sink)
    if np.intersect1d(s, d).size:
        return 0.0
    shared = np.intersect1d(labels[s], labels[d])
    if not shared.size:
        return np.inf
    use = np.isin(labels, shared)
    log(
        f"양단 연결 핀 · 입력 {use[source].sum():,}/{len(source):,} · "
        f"출력 {use[sink].sum():,}/{len(sink):,} · 공통 도체 {len(shared):,}개"
    )
    s, d = s[use[s]], d[use[d]]
    use[s] = use[d] = False
    free = np.flatnonzero(use).astype(np.int32)
    del use
    flux = np.asarray(graph[s].sum(axis=0)).ravel()
    rhs = flux[free]
    fixed = (degree[s] - flux[s]).sum()
    del flux
    if not len(free):
        if fixed <= 0 or not np.isfinite(fixed):
            raise ArithmeticError(BAD_SOLUTION)
        return 1.0 / fixed
    check()
    matrix = graph[free][:, free]
    matrix.data *= -1
    matrix.setdiag(degree[free])
    matrix.sort_indices()
    if matrix.nnz >= MAX_INDEX or not np.isfinite(matrix.data).all() or np.any(degree[free] <= 0):
        raise ArithmeticError(BAD_SOLUTION)
    # PyAMG's compiled interpolation routines require 32-bit sparse indices.
    matrix.indices = matrix.indices.astype(np.int32, copy=False)
    matrix.indptr = matrix.indptr.astype(np.int32, copy=False)
    progress(0.06)
    log(f"다중격자 구성 · 미지수 {len(free):,}개 · 항 {matrix.nnz:,}개")
    check()
    # On coarse sheets a positive off-diagonal can be large even for unlike potentials.
    options = {}
    if coarse_mesh:
        options = dict(strength=("classical", {"theta": 0.25, "norm": "min"}), interpolation="direct")
    hierarchy = ruge_stuben_solver(matrix, max_coarse=500, coarse_solver="splu", **options)
    progress(0.22)
    norm = np.linalg.norm(rhs)

    def solve(preconditioner, engine, iterate=None):
        count = 0
        log(f"{engine} 반복 풀이 · {len(hierarchy.levels)}단계")
        u = np.zeros(len(rhs))
        target, share = rhs, 1.0  # what this pass solves for, and its size beside rhs

        def monitor(value):
            nonlocal count
            check()
            count += 1
            if count == 1 or count % 5 == 0:
                # Resident CG reports its residual norm without copying the entire vector.
                relative = value * share if iterate else np.linalg.norm(matrix @ value - target) / norm
                if not np.isfinite(relative):
                    raise ArithmeticError(BAD_SOLUTION)
                log(f"{engine} 반복 {count}회 · 상대 잔차 {relative:.3g}")
                progress(0.22 + 0.75 * np.clip(np.log10(max(relative, TOL)) / np.log10(TOL), 0, 1))

        for attempt in range(PASSES):
            # rhs is as large as the stiffest element at a source pin, which a short trace or a
            # sliver of the mesh can make many times the current. A residual that is small beside
            # rhs is then not yet small beside the current, so the two ports decide whether to go on.
            steps = MAX_STEPS - count
            if steps < 1:
                raise ArithmeticError(f"{BAD_SOLUTION} · {count}회")
            tolerance = GAIN if attempt else TOL
            if iterate:
                step, info = iterate(target, tolerance, steps, monitor)
            else:
                step, info = cg(
                    matrix, target, M=preconditioner, rtol=tolerance, maxiter=steps, callback=monitor
                )
            if info:
                raise ArithmeticError(f"{BAD_SOLUTION} · {count}회")
            check()
            u = u + step
            residual = matrix @ u - rhs
            relative = np.linalg.norm(residual) / norm if norm else 0
            injected = fixed - rhs @ u
            # The energy is stationary at the exact solution. Check it independently at both ports.
            energy = injected + u @ residual
            voltage = np.zeros(graph.shape[0])
            voltage[s] = 1
            voltage[free] = u
            drained = (graph[d] @ voltage).sum()
            mismatch = max(abs(injected - energy), abs(drained - energy))
            if not np.isfinite([relative, energy, drained, injected]).all():
                raise ArithmeticError(BAD_SOLUTION)
            if energy > 0 and relative <= 5 * TOL and mismatch <= 2e-4 * energy:
                log(
                    f"{engine} 수렴 {count}회 · 상대 잔차 {relative:.3g}"
                    f" · 전류 오차 {100 * mismatch / energy:.4g}%"
                )
                return float(1.0 / energy)
            if attempt + 1 == PASSES or not relative:
                raise ArithmeticError(BAD_SOLUTION)
            log(f"{engine} 검증 미달 · 상대 잔차 {relative:.3g} · 남은 잔차에 대해 반복 계속")
            target, share = -residual, relative
        raise ArithmeticError(BAD_SOLUTION)

    check()
    if device and len(hierarchy.levels) > 1:
        result = device.multigrid(hierarchy.levels, solve, notes, log, check)
        if result is not None:
            return result
    return solve(hierarchy.aspreconditioner(), "CPU")


def measure(graph, pairs, team, device, notes, check, progress, log, *, coarse_mesh=True, weak=()):
    """Share the stack across independent terminal groups, limiting concurrent AMG workspaces.

    weak holds the devices that bridges() kept out of graph, as (vertex, vertex, siemens).
    """
    check()
    _, labels = connected_components(graph, directed=True, connection="strong")
    degree = np.asarray(graph.sum(axis=1)).ravel()
    free = memory()[1]
    # Includes matrix slices, level operators, interpolation, Krylov vectors and transient copies.
    workspace = 640 * graph.shape[0] + (graph.nnz * 8)
    room = max(1, (free - 2 * GIB) // workspace) if free else 1
    if free and free < workspace + GIB:
        raise MemoryError
    guard = threading.Lock()

    def solve(jobs, title, progress):
        parts = np.zeros(len(jobs))
        capacity = min(len(jobs), room)
        if log:
            log(
                f"대형 도체 · {title} {len(jobs)}개 · 동시 풀이 최대 {capacity}개"
                f" · 여유 RAM {free / GIB:.1f} GiB"
            )

        def run(k):
            def update(part):
                with guard:
                    parts[k] = max(parts[k], part)
                    progress(parts.mean())

            def emit(line):
                if log:
                    log(f"{k + 1}/{len(jobs)} · {line}")

            value = _pair(
                graph, labels, degree, *jobs[k], device, notes, check, update, emit, coarse_mesh
            )
            update(1.0)
            return value

        return team.map(run, range(len(jobs)), check, capacity=capacity)

    if not len(weak):
        return solve(pairs, "단자 쌍", progress)
    values = solve(pairs, "단자 쌍", lambda part: progress(part / 2))
    # Each conductor is a small network between its terminals, the pair's own and the ends of the
    # weak devices on it. Those networks and the devices give the pair without any rounding.
    # shortcut: every two terminals of a conductor cost a solve of it, read the currents of all its
    # terminals from one solve each when a path has many weak devices on one conductor
    ends = weak[:, :2].astype(np.intp)
    nodes = np.unique(ends)
    size = 2 + len(nodes)
    plans, jobs = [], []
    for k, (source, sink) in enumerate(pairs):
        check()
        # Every way that the devices add crosses one of them, so they add at most their sum.
        if values[k] * weak[:, 2].sum() <= TOL:
            continue
        groups = np.unique(source), np.unique(sink)
        ids = 2 + np.arange(len(nodes))
        for i, group in enumerate(groups):
            ids[np.isin(nodes, group)] = i
        wires = np.column_stack((ids[np.searchsorted(nodes, ends)], weak[:, 2]))
        wires = wires[wires[:, 0] != wires[:, 1]]
        ports = defaultdict(dict)  # conductor -> terminal of the small network -> its vertices
        for i, group in enumerate(groups):
            for label in np.unique(labels[group]):
                ports[label][i] = group[labels[group] == label]
        for node, i in zip(nodes[ids > 1], ids[ids > 1], strict=True):
            ports[labels[node]][i] = np.array([node])
        links = [(min(p), i) for p in ports.values() for i in p] + wires[:, :2].tolist()
        a, b = np.array(links, dtype=np.intp).T
        joined = coo_array((np.ones(len(a)), (a, b)), shape=(size, size))
        _, part = connected_components(joined, directed=False)
        if part[0] != part[1]:
            continue
        plan = []
        for p in ports.values():
            names = sorted(p)
            if len(names) > 1 and part[names[0]] == part[0]:
                held = _held(len(names))
                plan.append((names, held, len(jobs)))
                for side in held:
                    rest = [i for i in range(len(names)) if i not in side]
                    jobs.append([np.concatenate([p[names[i]] for i in q]) for q in (side, rest)])
        plans.append((k, wires.tolist(), plan))
    if not plans:
        progress(1.0)
        return values
    notes.add(f"1 kΩ 초과 소자 {len(weak):,}개 사이의 도체 구간별 풀이")
    flows = (
        [1.0 / r for r in solve(jobs, "도체 구간", lambda part: progress((1 + part) / 2))]
        if jobs
        else []
    )

    def across(edges):
        ohms = network.solve(size, edges, [0], [1], network.MODES[0], check, fem=True, mixed=True)
        return ohms[0, 0]

    for k, wires, plan in plans:
        check()
        edges = [
            edge
            for names, held, first in plan
            for edge in _between(names, held, flows[first : first + len(held)])
        ]
        # The pair's own solve stays where the conductors join it without the devices: the small
        # network then only adds what the devices change, and its own error drops out.
        alone = across(edges) if np.isfinite(values[k]) else np.inf
        total = 1.0 / values[k] + 1.0 / across(edges + wires) - 1.0 / alone
        if not total > 0 or not np.isfinite(total):
            raise ArithmeticError(BAD_SOLUTION)
        values[k] = float(1.0 / total)
    progress(1.0)
    return values
