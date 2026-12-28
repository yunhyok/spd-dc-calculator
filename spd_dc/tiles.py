"""Quadratic sheet elements condensed onto the interfaces of a very large plane."""

import hashlib
from collections import Counter

import numpy as np
import shapely as sh
from scipy.sparse import coo_array, diags

from . import large, network, sheet
from .spd import raw_record

GRID = 1e-10
INVALID = "대형 구리면 국부 메시의 면적 또는 전류 보존 검증 실패"
STACK_RECORDS = 1_000_000
TILE_AREA = 100e-6  # 100 mm²


def outlines(board, data, shapes, extras, check):
    """Layers may repeat exactly apart from the arbitrary IDs of their graphics."""
    lengths = Counter(map(len, shapes.values()))
    seen = {}
    result = {}
    for name, offsets in shapes.items():
        result[name] = name
        if name in extras or len(offsets) < 4096 or lengths[len(offsets)] < 2:
            continue
        digest = hashlib.sha256()
        for i, pos in enumerate(offsets):
            if i % 4096 == 0:
                check()
            head, fields = raw_record(data, pos).split(None, 1)
            kind = head.partition(b"::")[0].rstrip(b"+-0123456789")
            digest.update(kind + head[-1:] + b" " + fields + b"\n")
        layer = board.patches.get(name, (name,))[0]
        result[name] = seen.setdefault((digest.digest(), id(board.drills.get(layer))), name)
    return result


def repeated(jobs):
    """Share coefficients only. Retain separate circuit IDs, including the via stops on each layer."""
    groups = {}
    copies = {}
    for k, (_, _, poly, contacts, gs) in enumerate(jobs):
        if poly.area < TILE_AREA or len({c[2] for c in contacts}) != len(contacts):
            continue
        contacts.sort(key=lambda c: c[:2])
        key = (id(poly), gs, tuple((x, y, r, box) for x, y, _, r, box in contacts))
        original = groups.setdefault(key, k)
        if original != k:
            copies[k] = original
    return copies


def remap(result, base, original, contacts):
    size, block, count, adaptive = result
    source = np.array([c[2] for c in original])
    order = np.argsort(source)
    target = np.array([c[2] for c in contacts])[order]
    source = source[order]
    a, b = (col.copy() for col in block[:2])
    for end in (a, b):
        select = end < base
        end[select] = target[np.searchsorted(source, end[select])]
    return size, (a, b, block[2]), count, adaptive


def _tiles(poly, step, check, origin):
    # Clip recursively: intersecting every square with the full set of holes is quadratic.
    def cut(g, x, y, u, v):
        return sh.clip_by_rect(
            g, origin[0] + x * step, origin[1] + y * step, origin[0] + u * step, origin[1] + v * step
        )

    def split(g, x, y, u, v):
        if max(u - x, v - y) <= 6:
            check()
            for i in range(x, u):
                for j in range(y, v):
                    yield cut(g, i, j, i + 1, j + 1)
            return
        if u - x > v - y:
            m = (x + u) // 2
            halves = ((x, y, m, v), (m, y, u, v))
        else:
            m = (y + v) // 2
            halves = ((x, y, u, m), (x, m, u, v))
        for box in halves:
            part = cut(g, *box)
            if not part.is_empty:
                yield from split(part, *box)

    a, b, c, d = (np.array(poly.bounds) - np.tile(origin, 2)) / step
    cells = np.array(
        list(split(poly, int(np.floor(a)), int(np.floor(b)), int(np.ceil(c)), int(np.ceil(d))))
    )
    # clip_by_rect can join a tangent void to its shell in one self-touching ring.
    invalid = ~sh.is_valid(cells)
    if invalid.any():
        cells[invalid] = sh.make_valid(cells[invalid], method="structure", keep_collapsed=False)
    if (
        not sh.is_valid(cells[invalid]).all()
        or abs(sh.area(cells).sum() - poly.area) > 1e-7 * poly.area
    ):
        raise ArithmeticError("대형 구리면 분할 경계 또는 면적 검증 실패")
    return cells


def _contacts(contacts, segments):
    xy = np.array([c[:2] for c in contacts])
    ids = np.array([c[2] for c in contacts])
    radii = np.array([c[3] for c in contacts])
    boxes = np.array([c[4] if len(c) > 4 and c[4] else (0.0, 0.0, 1.0, 0.0) for c in contacts])
    xy, ids, radii, boxes = sheet._separate(xy, ids, radii, boxes)
    if np.any(radii <= 0):
        raise ValueError("대형 구리면의 유한한 접촉 반경이 필요합니다.")
    pads = sh.buffer(sh.points(xy), radii, quad_segs=segments)
    rect = boxes[:, 0] > 0
    if rect.any():
        pads[rect] = sheet._rectangles(xy[rect], boxes[rect])
    return sh.STRtree(pads), ids


def _masks(cells, pads):
    hits, pad = pads.query(cells)
    sizes = np.bincount(hits, minlength=len(cells))
    masks = np.full(len(cells), sh.Polygon(), dtype=object)
    single = sizes[hits] == 1
    masks[hits[single]] = pads.geometries[pad[single]]
    k = np.flatnonzero(sizes > 1)
    if len(k):
        groups = sh.geometrycollections(
            pads.geometries[pad[~single]], indices=np.repeat(np.arange(len(k)), sizes[k])
        )
        masks[k] = sh.union_all(groups[:, None], axis=1)
    return masks


def _pieces(cells, pads):
    # The electrode boundary is at constant potential. Keep thermal slots in the remaining copper.
    masks = _masks(cells, pads)
    use = ~sh.is_empty(masks)
    cells[use] = sh.difference(cells[use], masks[use])
    cells = sh.get_parts(sh.set_precision(cells, GRID))
    return cells[sh.area(cells) > 0]


def _stiffness(tri):
    """P1 corner values plus one quadratic surplus 4*lambda_j*lambda_k opposite each corner."""
    side = np.roll(tri, 1, axis=1) - np.roll(tri, -1, axis=1)
    a, b, _ = side.transpose(1, 0, 2)
    twice = np.abs(a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0])
    if np.any(twice == 0):
        raise ArithmeticError(INVALID)
    h = (side @ side.transpose(0, 2, 1)) / (2 * twice[:, None, None])
    out = np.empty((len(h), 6, 6))
    out[:, :3, :3] = h
    out[:, 3:, :3] = out[:, :3, 3:] = (-4 / 3) * h
    out[:, 3:, 3:] = (8 / 3) * h
    i = np.arange(3) + 3
    out[:, i, i] = (4 / 3) * np.trace(h, axis1=1, axis2=2)[:, None]
    return out


def _reduce(matrix, fixed, group, targets):
    """Independent Dirichlet problems in one block diagonal factorization."""
    count = np.bincount(group)
    first = np.cumsum(count) - count
    local = np.arange(len(group)) - first[group]
    modes = int(count.max())
    if modes > 512 or modes * matrix.shape[0] > 60_000_000:
        raise ValueError(large.TOO_BIG)
    voltage = np.zeros((matrix.shape[0], modes))
    voltage[fixed, local] = 1.0
    free = np.ones(matrix.shape[0], dtype=bool)
    free[fixed] = False
    if free.any():
        rhs = -(matrix[free] @ voltage)
        voltage[free] = network.superlu(matrix[free][:, free]).solve(rhs)
    response = matrix[fixed] @ voltage
    if not np.isfinite(response).all() or np.any(
        abs(response.sum(axis=1)) > 1e-6 * np.maximum(1, abs(response).max(axis=1))
    ):
        raise ArithmeticError(INVALID)
    k = np.arange(modes)
    i, col = np.nonzero((k > local[:, None]) & (k < count[group, None]))
    j = first[group[i]] + col
    scale = -(response[i, col] + response[j, local[i]]) / 2
    return targets[i], targets[j], scale


def island(edges, start):
    """Eliminate the free vertices of a small, fully meshed island at its contacts."""
    nodes, index = np.unique(edges[:, :2].astype(np.int32), return_inverse=True)
    a, b = index.reshape(-1, 2).T
    graph = coo_array((edges[:, 2], (a, b)), shape=(len(nodes), len(nodes))).tocsr()
    graph = graph + graph.T
    matrix = diags(graph.sum(axis=1)) - graph
    fixed = np.flatnonzero(nodes < start)
    return _reduce(matrix, fixed, np.zeros(len(fixed), dtype=np.int32), nodes[fixed])


def _batch(parts, pads, ids, step, start, rings, origin):
    # Independent along insulating edges. Across squares share just endpoint values,
    # hence the same linear voltage on each connected interval on both sides.
    zones = []
    remains = parts.copy()
    for ring in rings:
        mask = _masks(remains, ring)
        use = ~sh.is_empty(mask)
        if not use.any():
            continue
        inner = np.full(len(parts), sh.Polygon(), dtype=object)
        inner[use] = sh.intersection(remains[use], mask[use])
        zones.append(inner)
        remains[use] = sh.difference(remains[use], mask[use])
    zones.append(remains)
    regions = np.concatenate(zones)
    mesh = sh.constrained_delaunay_triangles(regions)
    # The overlay snaps intersection points to GRID. Its area error scales with perimeter.
    area = sh.area(regions)
    change = abs(area.reshape(-1, len(parts)).sum(axis=0) - sh.area(parts))
    if np.any(change > GRID * sh.length(parts)) or not np.allclose(
        sh.area(mesh), area, rtol=1e-7, atol=GRID**2 * 4
    ):
        raise ArithmeticError("대형 구리면 국부 삼각형 면적 검증 실패")
    coords, parent = sh.get_coordinates(mesh, return_index=True)
    tri = coords.reshape(-1, 4, 2)[:, :3]
    owner = parent[::4] % len(parts)
    xy, index = np.unique(np.ascontiguousarray(tri).view(complex).ravel(), return_inverse=True)
    points = xy.view(float).reshape(-1, 2)
    edge = abs(points - origin - np.rint((points - origin) / step) * step) < GRID * 0.6
    seam = edge.any(axis=1)
    label = np.full(len(xy), -1, dtype=np.int64)
    hit, which = pads.query(sh.points(points), predicate="dwithin", distance=GRID * 2)
    label[hit] = ids[which]
    seam[hit] = False
    label[seam] = np.arange(seam.sum()) + start
    # Number the vertices of each piece independently. Pieces without two ports are passive.
    local, corners = np.unique(index.reshape(-1, 3) + owner[:, None] * len(xy), return_inverse=True)
    corners = corners.reshape(-1, 3)
    tile, vertex = divmod(local, len(xy))
    ports = label[vertex]
    active = np.bincount(tile[ports >= 0], minlength=len(parts)) >= 2
    keep = active[owner]
    if not keep.any():
        return None
    used = active[tile]
    c = corners[keep]
    left, right = np.roll(c, -1, axis=1), np.roll(c, 1, axis=1)
    p, q = vertex[left], vertex[right]
    on_line = np.any(edge[p] & edge[q] & (points[p] == points[q]), axis=2)
    electrode = (ports[left] >= 0) & (ports[left] < start) & (ports[left] == ports[right])
    interior = ~(on_line | electrode)
    a, b = left[interior], right[interior]
    keys = np.minimum(a, b) * len(local) + np.maximum(a, b)
    unique, mid = np.unique(keys, return_inverse=True)
    dof = np.full((len(c), 6), -1, dtype=np.int64)
    fixed = used & (ports >= 0)
    stride = start + len(xy)
    anchors, indices = np.unique(tile[fixed] * stride + ports[fixed], return_inverse=True)
    groups, targets = divmod(anchors, stride)
    ids_local = np.cumsum(used & ~fixed) - 1 + len(anchors)
    ids_local[fixed] = indices
    n = len(anchors) + np.count_nonzero(used & ~fixed)
    dof[:, :3] = ids_local[c]
    dof[:, 3:][interior] = n + mid
    count = n + len(unique)
    val = _stiffness(tri[keep])
    i, j = np.broadcast_arrays(dof[:, :, None], dof[:, None, :])
    keep = (i >= 0) & (j >= 0)
    mat = coo_array((val[keep], (i[keep], j[keep])), shape=(count, count)).tocsr()
    return _reduce(mat, np.arange(len(anchors)), groups, targets), xy[seam], len(tri)


def condense(poly, contacts, gs, step, start, check, segments=4, *, report=None):
    """Retain independent via potentials, mesh the whole plane and eliminate interior DOFs exactly."""
    pads, ids = _contacts(contacts, segments)
    centers = sh.centroid(pads.geometries)
    radii = np.sqrt(sh.area(pads.geometries) / np.pi)
    rings = [
        sh.STRtree(sh.set_precision(sh.buffer(centers, radii * s, quad_segs=3), GRID))
        for s in (1.85, 4.0, 6.5)
    ]
    # Avoid clipping along a hole edge. The cut lies strictly between drawing grid lines.
    step = round(step / GRID) * GRID
    origin = (np.floor((np.array(poly.bounds[:2]) - step / 2) / GRID) + 0.25) * GRID
    cells = _tiles(sh.set_precision(poly, 0.0), step, check, origin)
    seams = []
    blocks = []
    n, triangles = start, 0
    stage = 0
    for i in range(0, len(cells), 256):
        check()
        if report and 10 * i >= stage * len(cells):
            report(i, len(cells))
            stage += 1
        pieces = _pieces(cells[i : i + 256], pads)
        if not len(pieces):
            continue
        result = _batch(pieces, pads, ids, step, n, rings, origin)
        if result is not None:
            block, xy, count = result
            blocks.append(block)
            n += len(xy)
            seams.append(xy)
            triangles += count
    if not blocks:
        raise ArithmeticError(INVALID)
    unique, idx = np.unique(np.concatenate(seams), return_inverse=True)
    a, b, g = (np.concatenate(v) for v in zip(*blocks, strict=True))
    for ends in (a, b):
        fresh = ends >= start
        ends[fresh] = start + idx[ends[fresh] - start]
    size = start + len(unique)
    edges = np.column_stack((a, b, g * gs))
    return size, large.compress(edges[(a != b) & (g != 0)], size), triangles
