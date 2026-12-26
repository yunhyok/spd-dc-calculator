"""Local Dirichlet-to-Neumann maps of repeated via patterns on very large planes."""

from functools import lru_cache

import numpy as np
import shapely as sh
from scipy.sparse import coo_array, diags
from scipy.sparse.csgraph import connected_components
from scipy.spatial import cKDTree

from . import network, sheet

N = sheet.RING
angle = np.arange(N) * (2 * np.pi / N)
RIM = np.column_stack((np.cos(angle), np.sin(angle)))
NORMAL = (RIM + np.roll(RIM, -1, axis=0)) * 0.5
INVALID = "접점 묶음의 국부 메시를 검증할 수 없습니다."


@lru_cache(maxsize=512)
def response(signature):
    """Mesh the inscribed patch at unit sheet conductance, retaining all contacts and rim corners."""
    data = np.frombuffer(signature, dtype=np.int64)
    pads = data[1:].reshape(-1, 3) / data[0]
    k = len(pads)
    contacts = [(x, y, i, radius) for i, (x, y, radius) in enumerate(pads)]
    size, edges, _, points, labels = sheet.sheet(
        sh.Polygon(RIM), contacts, 1.0, 0.08, k, lambda: None, vertices=True
    )
    # Extra nodes on a patch side interpolate the same two values as its neighbouring triangle.
    projection = points @ NORMAL.T
    border = np.flatnonzero(projection.max(axis=1) > NORMAL[0] @ NORMAL[0] - 1e-9)
    side = projection[border].argmax(axis=1)
    rim = labels[border]
    if len(rim) < N or rim.min() < k or len(np.unique(rim)) != len(rim):
        raise ArithmeticError(INVALID)
    a, b = RIM[side], RIM[(side + 1) % N]
    tangent = b - a
    t = np.sum((points[border] - a) * tangent, axis=1) / np.sum(tangent**2, axis=1)
    t = np.clip(t, 0, 1)
    basis = np.eye(len(rim) + k, N + k)
    basis[k:] = 0
    rows = np.arange(len(rim)) + k
    basis[rows, k + side] = 1 - t
    basis[rows, k + (side + 1) % N] = t
    fixed = np.r_[np.arange(k), rim]
    free = np.setdiff1d(np.arange(size), fixed)
    graph = network._graph(size, edges, np.arange(size), lambda: None, True)
    matrix = diags(graph.sum(axis=1)) - graph
    coupling = matrix[free][:, fixed] @ basis
    y = basis.T @ (matrix[fixed][:, fixed] @ basis)
    y -= coupling.T @ network.superlu(matrix[free][:, free]).solve(coupling)
    if (
        not np.isfinite(y).all()
        or np.max(abs(y - y.T)) > 1e-7
        or np.max(abs(y.sum(axis=1))) > 1e-7
        or np.linalg.eigvalsh(y)[1] <= 0
    ):
        raise ArithmeticError(INVALID)
    return (y + y.T) / 2


def group(poly, xy, electrodes, radii, frames, check):
    """Replace clear groups of nearby discs by their outer circles, never joining pins."""
    unchanged = xy, electrodes, radii, frames, {}
    n = len(xy)
    if n < 2:
        return unchanged
    # Bound the search even on a dense array. A missed neighbour only reduces clearance below.
    distance, other = cKDTree(xy).query(xy, k=min(n, 14))
    cutoff = min(10 * np.median(radii), 0.45e-3)
    nearby = (distance < cutoff) & (distance < 3 * (radii[:, None] + radii[other]))
    i, j = np.nonzero(nearby)
    graph = coo_array((np.ones(len(i)), (i, other[i, j])), shape=(n, n))
    count, label = connected_components(graph, directed=False)
    sizes = np.bincount(label)
    centres = np.column_stack([np.bincount(label, axis) / sizes for axis in xy.T])
    extent = np.zeros(count)
    reach = np.maximum(radii, np.hypot(*frames[:, :2].T))
    np.maximum.at(extent, label, np.linalg.norm(xy - centres[label], axis=1) + reach)
    eligible = (sizes >= 2) & (sizes <= 12)
    eligible[label[(frames[:, 0] > 0) | (radii <= 0)]] = False
    use = np.flatnonzero(eligible)
    if not len(use):
        return unchanged
    check()
    edge = sheet._clearance(poly, centres[use])
    edge[~sh.contains_xy(poly, *centres[use].T)] = 0
    free, _, _ = sheet._gaps(centres, np.arange(count), extent, np.maximum(9 * extent, 1e-9), extent)
    # Leave room on both sides and round *down* so translated arrays can share the same solve.
    available = np.minimum(0.88 * edge, extent[use] + 0.38 * (free[use] - extent[use]))
    radius = np.zeros(count)
    for scale in (1.18, 1.35, 1.6, 2.0, 2.5, 3.0, 4.0):
        good = use[available > scale * extent[use]]
        radius[good] = scale * extent[good]
    order = np.argsort(label)
    patterns = {}
    for width in np.unique(sizes[radius > 0]):
        group_id = label[order]
        sel = order[(radius[group_id] > 0) & (sizes[group_id] == width)].reshape(-1, width)
        centre = label[sel[:, 0]]
        relative = xy[sel] - centres[centre, None, :]
        # Use the same picometre rounding as the global mesh and ignore listing order.
        data = np.rint(1e12 * np.dstack((relative, radii[sel]))).astype(np.int64)
        perm = np.lexsort((data[..., 2], data[..., 1], data[..., 0]), axis=1)
        sel = np.take_along_axis(sel, perm, axis=1)
        geometry = np.take_along_axis(data, perm[..., None], axis=1).reshape(len(sel), -1)
        keys = np.column_stack((np.rint(1e12 * radius[centre]).astype(np.int64), geometry))
        unique, ids, repeats = np.unique(keys, axis=0, return_inverse=True, return_counts=True)
        for j in np.argsort(-repeats, kind="stable")[:128]:
            if np.min(unique[j, 3::3]) < 1 or unique[j, 0] <= 0:
                continue
            members = sel[ids == j]
            # The local template assumes separate contacts. Keep overlapping pads on the full mesh.
            pins = np.sort(electrodes[members], axis=1)
            members = members[(np.diff(pins, axis=1) > 0).all(axis=1)]
            if len(members):
                patterns[unique[j].tobytes()] = members
    if not patterns:
        return unchanged
    taken = np.zeros(n, dtype=bool)
    for members in patterns.values():
        taken[members] = True
    single = np.flatnonzero(~taken)
    patches = {}
    start = len(single)
    chosen = []
    for key, members in patterns.items():
        patches[key] = (np.arange(len(members)) + start, electrodes[members])
        chosen.extend(label[members[:, 0]])
        start += len(members)
    # The placeholder centre has no incident edge. All pin/rim links come from links().
    ids = np.concatenate((electrodes[single], *(pins[:, 0] for _, pins in patches.values())))
    return (
        np.vstack((xy[single], centres[chosen])),
        ids,
        np.r_[radii[single], radius[chosen]],
        np.vstack((frames[single], np.zeros((len(chosen), 4)))),
        patches,
    )


def links(nodes, patches, conductance, ringed, check):
    """Stamp the condensed patch onto the matching polygon in the exterior mesh."""
    for key, (groups, pins) in patches.items():
        check()
        rows = np.searchsorted(ringed, groups)
        if (rows >= len(ringed)).any() or not np.array_equal(ringed[rows], groups):
            raise ArithmeticError(INVALID)
        ids = np.column_stack((pins, nodes[rows]))
        i, j = np.triu_indices(ids.shape[1], 1)
        values = -response(key)[i, j] * conductance
        keep = values != 0
        yield np.column_stack(
            (ids[:, i[keep]].ravel(), ids[:, j[keep]].ravel(), np.tile(values[keep], len(groups)))
        )
