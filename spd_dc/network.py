"""Two-terminal DC resistance of a passive conductance network."""

from collections.abc import Callable, Iterable, Sequence

import numpy as np
from scipy.sparse import coo_array, diags
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import splu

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


def _block(graph, vertices, source, destination, check):
    """Solve one connected domain, grounding its first source terminal."""
    ground = source[0]
    if len(source) == len(destination) == 1 and ground == destination[0]:
        return np.zeros((1, 1))
    free = vertices[vertices != ground]

    rows = graph[free]
    degree = rows.sum(axis=1)
    if not np.isfinite(degree).all():
        raise ArithmeticError("Total conductance overflow")
    matrix = diags(degree) - rows[:, free]
    check()
    try:
        # Each grounded, connected passive block is positive definite.
        factor = splu(
            matrix.tocsc(),
            permc_spec="MMD_AT_PLUS_A",
            diag_pivot_thresh=0,
            options={"SymmetricMode": True},
        )
    except RuntimeError as exc:
        raise ArithmeticError("Singular conductance matrix") from exc

    # The last voltage slot always holds the grounded terminal's zero.
    src = np.searchsorted(free, source)
    src[0] = free.size
    dst = np.where(destination == ground, free.size, np.searchsorted(free, destination))
    current = np.zeros(free.size)
    voltage = np.zeros(free.size + 1)
    diagonal = np.zeros_like(voltage)
    mutual = np.zeros((len(src), len(dst)))
    # Reciprocity gives all M x N pairs in at most M + N - 1 back-solves.
    other = np.setdiff1d(dst, src, assume_unique=True)
    for row, node in enumerate(np.concatenate((src[1:], other)), start=1):
        check()
        current[node] = 1
        voltage[:-1] = factor.solve(current)
        current[node] = 0
        if voltage[node] <= 0 or not np.isfinite(voltage[node]):
            raise ArithmeticError("Nonphysical driving point resistance")
        diagonal[node] = voltage[node]
        if row < len(src):
            mutual[row] = voltage[dst]

    result = diagonal[src, None] + diagonal[dst] - 2 * mutual
    distinct = src[:, None] != dst
    # Re-drive close terminals directly if subtracting large common drops loses precision.
    close = distinct & (np.abs(result) < np.sqrt(np.finfo(float).eps) * mutual)
    for i, j in zip(*close.nonzero(), strict=False):
        check()
        a, b = src[i], dst[j]
        current[a], current[b] = 1, -1
        pair = factor.solve(current)
        current[a] = current[b] = 0
        result[i, j] = pair[a] - pair[b]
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
) -> np.ndarray:
    """Return Ohms by source row and destination column, infinity for opens.

    Each undirected edge is (vertex, vertex, conductance in siemens). A lumped
    side is shorted. Unused individual pins have no imposed current. Only
    set fem=True for assembled passive sheet elements with signed weights.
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
    for label in np.intersect1d(labels[src], labels[dst]):
        check()
        s = np.flatnonzero(labels[src] == label)
        d = np.flatnonzero(labels[dst] == label)
        vertices = np.flatnonzero(labels == label)
        result[np.ix_(s, d)] = _block(graph, vertices, src[s], dst[d], check)
    check()
    return result[np.ix_(si, di)]
