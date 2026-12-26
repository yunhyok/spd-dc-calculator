"""Replace isolated, filled trace groups with a four-terminal copper response."""

from collections import defaultdict
from functools import lru_cache
from itertools import combinations
from math import cos, dist

import numpy as np
import shapely as sh

from .local_fem import ANGLE, admittance
from .sheet import _rectangles

PAIRS = tuple(combinations(range(4), 2))
SIDES = ((0, 1), (0, 2), (1, 3), (2, 3))


@lru_cache(maxsize=256)
def _filled(separation, a, b, width, links):
    """The four round-ended sides already supply the outside of the rounded hull.

    Check the inside with the actual copper of all traces, including any diagonals.
    A slit or hole would give the filled-plate element a spurious conducting path.
    """
    corners = ((0, -a / 2), (0, a / 2), (separation, -b / 2), (separation, b / 2))
    hull = sh.Polygon([corners[i] for i in (0, 1, 3, 2)])
    traces = sh.MultiLineString([(corners[i], corners[j]) for i, j in links])
    return hull.area > 0 and hull.difference(traces.buffer(width / 2)).area <= 1e-10 * hull.area


def _dimensions(xy, ids, width, metal, ends):
    # Input and output pairs must be parallel, centered, and have matching via geometry.
    a, b, c, d = (xy[i] for i in ids)
    if np.dot(b - a, d - c) < 0:
        ids[2], ids[3] = ids[3], ids[2]
        c, d = d, c
    p, q = dist(a, b), dist(c, d)
    h = dist((a + b) / 2, (c + d) / 2)
    if min(p, q, h) <= 0:
        return None
    # Four cross distances uniquely determine a centered trapezoid up to reflection.
    near, far = np.hypot(h, (p - q) / 2), np.hypot(h, (p + q) / 2)
    if (
        max(abs(dist(i, j) - g) for i, j, g in ((a, c, near), (b, d, near), (a, d, far), (b, c, far)))
        > 1e-11
    ):
        return None
    (_, r1, h1, s1), (_, r2, h2, s2) = ends[ids[0]], ends[ids[2]]
    _, thickness, conductivity = metal
    lengths = (h, p, q, width, r1, r2, thickness, h1, h2)
    # Cache dimensions at the same 1 pm precision used to identify SPD vertices.
    return tuple(round(x * 1e6, 6) for x in lengths) + tuple(
        round(x / 1e6, 6) for x in (s1, s2, conductivity)
    )


def _candidates(points, xy, wires, degrees, ends, blocked, layers, check):
    found = defaultdict(list)
    for pos, ((i, w, metal), neighbors) in enumerate(wires.items()):
        if pos % 4096 == 0:
            check()
        if (
            len(neighbors) not in (2, 3)
            or i in blocked
            or not ends.get(i)
            or any(degrees[j] > 3 for j in neighbors)
        ):
            continue
        # A four-sided loop has graph diameter two. Visit it only at the smallest vertex.
        group = {i, *neighbors}
        for j in neighbors:
            if len(group) <= 4:
                group.update(wires[j, w, metal])
        if len(group) != 4 or min(group) != i or group & blocked:
            continue
        layer = points[i][0]
        if abs(layers[layer].thickness - metal[1]) > 1e-12:
            continue
        if any(
            not ends.get(j)
            or not 2 <= degrees[j] <= 3
            or degrees[j] != len(wires[j, w, metal])
            or not group.issuperset(wires[j, w, metal])
            for j in group
        ):
            continue
        ids = sorted(group, key=lambda j: (ends[j][0], j))
        top, other, lower, last = (ends[j] for j in ids)
        if top != other or lower != last or top[0] == lower[0]:
            continue
        dims = _dimensions(xy, ids, w, metal, ends)
        if not dims:
            continue
        edges = {
            (s, t): wires[ids[s], w, metal][ids[t]]
            for s, t in PAIRS
            if ids[t] in wires[ids[s], w, metal]
        }
        if not all(pair in edges for pair in SIDES) or any(len(v) != 1 for v in edges.values()):
            continue
        # The copper is filled and kept clear of other conductors as far as it was drawn: over
        # the wide face, where sloped walls leave the solver a narrower width.
        drawn = round((w + metal[1] * layers[layer].trace_slope) * 1e6, 6)
        if _filled(*dims[:3], drawn, tuple(edges)):
            found[layer].append((ids, dims, [v[0] for v in edges.values()], drawn))
    return found


def _isolated(group, xy, plane, segments, pads):
    """Keep the existing circuit if a different conductor intersects a candidate."""
    ids = np.array([row[0] for row in group])
    half = np.array([row[3] for row in group]) * 5e-7
    core = sh.convex_hull(sh.multipoints(xy[ids]))
    good = np.ones(len(group), dtype=bool)
    if plane:
        good &= ~sh.dwithin(plane[0], core, half)
    tree = sh.STRtree(core)
    for records, is_trace in ((segments, True), (pads, False)):
        if not records:
            continue
        idx = np.asarray([r[0] for r in records])
        radii = np.array([r[1] for r in records])
        geometries = sh.linestrings(xy[idx]) if is_trace else sh.points(xy[idx])
        if not is_trace:
            boxed = [k for k, (_, _, box) in enumerate(records) if box]
            if boxed:
                frames = np.array([records[k][2] for k in boxed])
                geometries[boxed] = _rectangles(xy[idx[boxed]], frames)
                radii[boxed] = 0.0
        rows, cols = tree.query(geometries, predicate="dwithin", distance=radii + half.max())
        v = idx[:, 0] if is_trace else idx
        foreign = (v[rows, None] != ids[cols]).all(axis=1)
        if not is_trace:
            # Ignore only rims within the chord error of the rounded copper outline.
            protrudes = radii[rows] * cos(ANGLE / 2) > half[cols]
            good[cols[~foreign & protrudes]] = False
        rows, cols = rows[foreign], cols[foreign]
        overlaps = sh.distance(geometries[rows], core[cols]) < half[cols] + radii[rows] - 1e-12
        good[cols[overlaps]] = False
    return good


def replace_junctions(
    circuit,
    points,
    wires,
    degrees,
    ends,
    blocked,
    planes,
    layers,
    segments,
    pads,
    covered,
    analysis,
    check,
):
    """Schedule each original wire for removal only after its replacement succeeds."""
    xy = np.array([p[1:] for p in points])
    candidates = _candidates(points, xy, wires, degrees, ends, blocked, layers, check)
    if not candidates:
        return
    for layer, group in candidates.items():
        check()
        isolated = _isolated(group, xy, planes.get(layer), segments[layer], pads[layer])
        for (ids, dims, edges, _), use in zip(group, isolated, strict=True):
            if not use:
                continue
            check()
            try:
                values = admittance(analysis, dims)
            except (ValueError, ArithmeticError):
                circuit.counts["local_fallback"] += 1
                circuit.notes.add("국부 해석 적용 범위 밖 · 해당 구간은 배선 저항으로 계산")
                continue
            circuit.edges.extend((ids[i], ids[j], g) for (i, j), g in zip(PAIRS, values, strict=True))
            covered.update(edges)
            circuit.counts["local_cells"] += 1
