"""Two-terminal DC resistance of a passive conductance network."""

from collections.abc import Callable, Iterable, Sequence

import numpy as np
from scipy.sparse import coo_array, diags, triu
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import splu

from .resources import ALONE

BATCH = 256 * 1024**2  # bytes of right-hand sides handed to a factorization that takes them in blocks

MODES = (
    "Lumped to Lumped",
    "Lumped to Multiple",
    "Multiple to Lumped",
    "Multiple to Multiple",
)


def _pins(values, size):
    pins = np.asarray(values)
    if (
        pins.ndim != 1
        or not pins.size
        or pins.dtype.kind not in "iu"
        or pins.min() < 0
        or pins.max() >= size
    ):
        raise ValueError("Expected a nonempty list of valid pin vertex IDs")
    return pins


def _graph(size, edges, merged, check, fem):
    def records():
        for k, (a, b, g) in enumerate(edges):
            if k % 65536 == 0:
                check()
            yield a, b, g

    if isinstance(edges, np.ndarray) and edges.ndim == 2 and edges.shape[1] == 3:
        data = np.asarray(edges, dtype=np.float64)
    else:
        data = np.fromiter(records(), dtype=(np.float64, 3))
    endpoints = data[:, :2]
    if not np.isfinite(data).all() or (data[:, 2] == 0).any():
        raise ValueError("Edges require finite values and nonzero conductance")
    if not fem and (data[:, 2] < 0).any():
        raise ValueError("Conductance must be positive")
    if (endpoints < 0).any() or (endpoints >= size).any():
        raise ValueError("Edge vertex ID outside network")
    ids = endpoints.astype(np.intp)
    if not np.array_equal(ids, endpoints):
        raise ValueError("Expected integral edge vertex IDs")
    a, b = merged[ids].T
    keep = a != b
    graph = coo_array((data[keep, 2], (a[keep], b[keep])), shape=(size, size)).tocsr()
    return graph + graph.T


def superlu(matrix):
    """Factorize a grounded, connected passive block, which is positive definite."""
    try:
        return splu(
            matrix.tocsc(),
            permc_spec="MMD_AT_PLUS_A",
            diag_pivot_thresh=0,
            options={"SymmetricMode": True},
        )
    except RuntimeError as exc:
        raise ArithmeticError("Singular conductance matrix") from exc


def _shifted(graph, free, ground, check):
    """Keep small copper drops separate from the voltage across a high-value device.

    Adding a relay's OFF conductance directly to the diagonal of a copper mesh can round
    it away. Give each strongly connected region a common voltage and local differences.
    For every edge, subtract its two voltage expressions *before* multiplying by G.
    """
    ids = np.append(free, ground)
    edges = triu(graph[ids][:, ids], k=1, format="coo")
    strength = np.abs(edges.data)
    threshold = strength.max() * 1e-5
    weakest = strength.min()
    rows, cols = [], []
    previous = np.arange(len(ids))
    while threshold > weakest:
        check()
        use = strength >= threshold
        strong = coo_array((strength[use], (edges.row[use], edges.col[use])), shape=edges.shape)
        count, labels = connected_components(strong, directed=False)
        if count == 1:
            break
        # Ground is last so its region always has zero common voltage.
        anchors = np.zeros(count, dtype=np.intp)
        np.maximum.at(anchors, labels, np.arange(len(ids)))
        anchor = anchors[labels]
        changed = np.flatnonzero((anchor != previous) & (anchor != len(free)))
        if changed.size:
            rows.append(changed)
            cols.append(anchor[changed])
        previous = anchor
        threshold *= 1e-5
    if not rows:
        return None, None
    index = np.arange(len(free))
    row, col = np.concatenate([index, *rows]), np.concatenate([index, *cols])
    basis = coo_array((np.ones(len(row)), (row, col)), shape=(len(ids), len(free))).tocsr()
    drops = basis[edges.row] - basis[edges.col]
    return drops.T @ drops.multiply(edges.data[:, None]), basis[:-1]


def _block(graph, vertices, source, destination, check, team, factorize, progress, mixed):
    """Solve one connected domain, grounding its first source terminal."""
    ground = source[0]
    if len(source) == len(destination) == 1 and ground == destination[0]:
        return np.zeros((1, 1))
    free = vertices[vertices != ground]

    rows = graph[free]
    degree = rows.sum(axis=1)
    if not np.isfinite(degree).all():
        raise ArithmeticError("Total conductance overflow")
    matrix = basis = None
    if mixed and rows.data.size:
        strength = np.abs(rows.data)
        if strength.max() * 1e-5 > strength.min():
            matrix, basis = _shifted(graph, free, ground, check)
        del strength
    if matrix is None:
        matrix = diags(degree) - rows[:, free]
    check()
    factor = factorize(matrix)

    def voltage_for(current):
        if basis is None:
            return factor.solve(current)
        return basis @ factor.solve(np.asfortranarray(basis.T @ current))

    try:
        progress(0.5)
        # The last voltage slot always holds the grounded terminal's zero.
        src = np.searchsorted(free, source)
        src[0] = free.size
        dst = np.where(destination == ground, free.size, np.searchsorted(free, destination))
        measured = dst != free.size
        terminals = dst[measured]
        diagonal = np.zeros(free.size + 1)
        mutual = np.zeros((len(src), len(dst)))
        # Reciprocity gives all M x N pairs in at most M + N - 1 back-solves.
        other = np.setdiff1d(dst, src, assume_unique=True)
        driven = np.concatenate((src[1:], other))
        done = [0]

        def response(row, node, voltage):
            if voltage[node] <= 0 or not np.isfinite(voltage[node]):
                raise ArithmeticError("Nonphysical driving point resistance")
            diagonal[node] = voltage[node]
            if row < len(src):
                mutual[row, measured] = voltage[terminals]
            done[0] += 1
            progress(0.5 + 0.5 * done[0] / len(driven))

        def drive(row):
            node = driven[row - 1]
            current = np.zeros(free.size)
            current[node] = 1
            response(row, node, voltage_for(current))

        if getattr(factor, "threads", True):
            # SuperLU releases the interpreter lock, and a back-solve leaves the factors unchanged.
            team.map(drive, range(1, len(driven) + 1), check)
        else:
            width = max(1, min(len(driven), BATCH // (8 * max(free.size, 1))))
            for begin in range(0, len(driven), width):
                check()
                nodes = driven[begin : begin + width]
                current = np.zeros((free.size, len(nodes)), order="F")
                current[nodes, np.arange(len(nodes))] = 1
                voltage = voltage_for(current)
                for column, node in enumerate(nodes):
                    response(begin + column + 1, node, voltage[:, column])

        result = diagonal[src, None] + diagonal[dst] - 2 * mutual
        distinct = src[:, None] != dst
        # Re-drive close terminals directly if subtracting large common drops loses precision.
        close = distinct & (np.abs(result) < np.sqrt(np.finfo(float).eps) * mutual)
        current = np.zeros(free.size)
        for i, j in zip(*close.nonzero(), strict=False):
            check()
            a, b = src[i], dst[j]
            current[a], current[b] = 1, -1
            pair = np.asarray(voltage_for(current))
            current[a] = current[b] = 0
            result[i, j] = pair[a] - pair[b]
    finally:
        release = getattr(factor, "close", None)
        if release:
            release()
    if not np.isfinite(result).all() or (result[distinct] <= 0).any():
        raise ArithmeticError("Nonphysical resistance, check network conditioning")
    result[~distinct] = 0
    return result


def solve(
    size: int,
    edges: Iterable[tuple[int, int, float]],
    source: Sequence[int],
    destination: Sequence[int],
    mode: str,
    check: Callable[[], None] = lambda: None,
    *,
    fem: bool = False,
    mixed: bool = False,
    team=None,
    factorize=None,
    progress: Callable[[float], None] = lambda part: None,
) -> np.ndarray:
    """Return Ohms by source row and destination column, infinity for opens.

    Each undirected edge is (vertex, vertex, conductance in siemens). A lumped
    side is shorted. Unused individual pins have no imposed current. Only
    set fem=True for assembled passive sheet elements with signed weights.

    The back-solves of one factorization run in the threads of team. factorize(matrix) may
    replace SuperLU: it returns an object whose solve() takes a vector, or a block of columns
    in the calling thread if it has threads = False. progress receives the solved part, 0 to 1.
    """
    check()
    if not isinstance(size, (int, np.integer)) or isinstance(size, bool) or size < 1:
        raise ValueError("Expected a positive network size")
    if mode not in MODES:
        raise ValueError(f"Unknown measurement mode: {mode}")
    src, dst = _pins(source, size), _pins(destination, size)
    merged = np.arange(size)
    if mode.startswith("Lumped"):
        merged[src] = src[0]
        src = src[:1]
    if mode.endswith("Lumped"):
        # Overlapping groups must share the first group's representative.
        merged[dst] = src[0] if src[0] in merged[dst] else dst[0]
        dst = dst[:1]

    graph = _graph(size, edges, merged, check, fem)
    check()
    _, labels = connected_components(graph, directed=False)
    src, si = np.unique(merged[src], return_inverse=True)
    dst, di = np.unique(merged[dst], return_inverse=True)
    result = np.full((len(src), len(dst)), np.inf)
    shared = np.intersect1d(labels[src], labels[dst])
    for k, label in enumerate(shared):
        check()
        s = np.flatnonzero(labels[src] == label)
        d = np.flatnonzero(labels[dst] == label)
        vertices = np.flatnonzero(labels == label)

        def part(value, k=k):
            progress((k + value) / len(shared))

        result[np.ix_(s, d)] = _block(
            graph, vertices, src[s], dst[d], check, team or ALONE, factorize or superlu, part, mixed
        )
    check()
    progress(1.0)
    return result[np.ix_(si, di)]
