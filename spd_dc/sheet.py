"""Plane outlines and a conforming linear triangular DC sheet model (SI units)."""

from itertools import groupby, pairwise
from math import ceil, gamma, log2, pi, sin, sqrt

import numpy as np
import shapely as sh
from scipy.spatial import Delaunay, cKDTree

from .spd import number, positional, record

RING = 12  # nodes of the ring element around a contact disc
# Regular 12-gon of unit circumradius: its inner conformal radius, and the stiffness of ring
# modes 1 to 6 of the full polygon for nodal values interpolated along its sides.
KAPPA = 0.9758215093702984
MODES = (0.5, 0.871178, 1.049195, 1.060939, 1.000103, 0.965875)
REACH = 3.0  # ring radius in mesh pitches where the copper around a contact is clear
ROOM = 2.0  # smallest ring radius in contact radii
SHARE = 0.4  # part of the gap to the next contact that a ring may take
GUARD = 1.2  # other seeds stay this many ring radii away from the centre of a ring
NEAR = 0.05  # smallest gap between discs of different electrodes, in radii of the smaller disc
PLAIN = 24  # least sides of a polygonal electrode
SIDES = 512  # most sides of a polygonal electrode
PARTS = 6  # least sides of a polygonal electrode along the short side of a rectangle
FRACTION = 0.25  # side of a polygonal electrode as a part of the gap to the next electrode,
ARC = 0.25  # or of the geometric mean of that gap and the smaller radius of the two, if longer
GRADE = 0.25  # growth of the seed spacing with the distance from an electrode
OVERLAP = 0.8  # seeds of a contact end where another contact is nearer than this part of their distance
BUDGET = 150_000  # seeds spent on refining the mesh around electrodes
CELLS = 500_000  # grid cells of one copper polygon
ADAPT_AT = 2048  # below this number of background cells a regular lattice is cheaper
SLIVER = 1e-10  # m2 under a hole of the board, or of a hole outside copper, that count for nothing
FINE = 1e-9  # mesh pitch that gives a circle its most sides
TOO_LARGE = "구리면 메시가 너무 큽니다. 메시 간격을 늘려 주세요."


def _outline(line, pitch):
    token, text = line.split(None, 1)
    values = [number(x) for x in positional(text) if x[0] in ".+-0123456789"]
    shape = token.lower()
    if shape.startswith("box"):
        if len(values) != 4:
            raise ValueError(f"Box 좌표 개수 확인 필요 · {token}")
        x, y, w, h = values
        obj = sh.box(x, y, x + w, y + h)
    elif shape.startswith("circle"):
        if len(values) != 3:
            raise ValueError(f"Circle 좌표 개수 확인 필요 · {token}")
        x, y, r = values
        if r <= 0:
            raise ValueError("Circle 반지름 오류")
        obj = sh.Point(x, y).buffer(r, quad_segs=max(4, min(32, int(4 * r / pitch))))
    elif shape.startswith("polygon"):
        if len(values) < 6 or len(values) % 2:
            raise ValueError(f"Polygon 좌표 개수 확인 필요 · {token}")
        obj = sh.Polygon(np.array(values).reshape(-1, 2))
    else:
        raise ValueError(f"지원하지 않는 영역 · {token}")
    if not obj.is_valid:
        obj = sh.make_valid(obj)
    return obj


def _survey(data, holes, check):
    """Find, once for a board, the cuts without a NET that go through it and the box around each.

    A cut inside copper of no NET that was drawn before it is a hole in that copper, like the
    drill of a pad without a NET. Any other is a hole in the board, such as a tooling hole.
    """

    def outlines(offsets):
        shapes = np.empty(len(offsets), dtype=object)
        for j, pos in enumerate(offsets):
            if j % 512 == 0:
                check()
            shapes[j] = _outline(record(data, pos), FINE)
        return shapes

    cuts = outlines(holes.offsets)
    through = np.ones(len(cuts), dtype=bool)
    if len(holes.copper):
        solids = outlines(holes.copper)
        tree = sh.STRtree(solids)
        where = np.frombuffer(holes.offsets, dtype=np.uint64)
        drawn = np.frombuffer(holes.copper, dtype=np.uint64)

        def pairs(predicate):
            """Cuts still taken for holes of the board, each with copper drawn before it."""
            left = np.flatnonzero(through)
            inner, outer = tree.query(cuts[left], predicate=predicate)
            inner = left[inner]
            earlier = drawn[outer] < where[inner]
            return inner[earlier], outer[earlier]

        through[pairs("covered_by")[0]] = False
        # A cut that touches the edge of such copper from inside is in it, however that rounds.
        inner, outer = pairs("intersects")
        spill = sh.area(sh.difference(cuts[inner], solids[outer]))
        through[inner[spill <= SLIVER]] = False
    holes.through = through
    holes.bounds = sh.bounds(cuts).reshape(-1, 4)


def _pierce(data, offsets, rows, holes, pitch, check):
    """The holes of the board that take copper of a NET away: (offset, outline) of each.

    A hole takes away what the NET drew before it in the file, as far as the NET's own later
    cuts leave copper under it. What was found about the holes stays with the board, so that
    the next NET reads only the holes near its own copper.
    """
    solids = [(pos, shape) for pos, (cut, shape) in zip(offsets, rows, strict=True) if not cut]
    if not solids:
        return []
    if holes.bounds is None:
        _survey(data, holes, check)
    where = np.frombuffer(holes.offsets, dtype=np.uint64)
    x0, y0, x1, y1 = sh.total_bounds([shape for _, shape in solids])
    b = holes.bounds
    near = holes.through & (where > solids[0][0])
    near &= (b[:, 0] <= x1) & (b[:, 2] >= x0) & (b[:, 1] <= y1) & (b[:, 3] >= y0)
    near = np.flatnonzero(near)
    if not len(near):
        return []
    where = where[near].tolist()
    boxes = sh.STRtree(sh.box(*b[near].T))
    voids = [(pos, shape) for pos, (cut, shape) in zip(offsets, rows, strict=True) if cut]
    mine = sh.STRtree([shape for _, shape in voids])
    spare, found = {}, set()  # outlines of the holes read so far, holes that take copper
    for k, (pos, shape) in enumerate(solids):
        if k % 128 == 0:
            check()
        hits = [j for j in boxes.query(shape).tolist() if where[j] > pos and j not in found]
        if not hits:
            continue
        # A sheet of copper may have thousands of holes over it: none is overlaid with all of it
        # unless it lies across the edge of the copper or of a cut.
        sh.prepare(shape)
        for n, j in enumerate(hits):
            if n % 512 == 511:
                check()
            if j not in spare:
                spare[j] = _outline(record(data, where[j]), pitch)
            hole = spare[j]
            if not shape.intersects(hole):
                continue
            later = [voids[i][1] for i in mine.query(hole).tolist() if voids[i][0] > pos]
            later = [cut for cut in later if cut.intersects(hole)]
            if not later and shape.covers(hole):
                under = hole.area
            elif any(cut.covers(hole) for cut in later):
                under = 0.0
            else:
                under = shape.intersection(hole)
                under = (under.difference(sh.union_all(later)) if later else under).area
            if under > SLIVER:
                found.add(j)
    return [(where[j], spare[j]) for j in sorted(found)]


def _overlay(rows, check):
    """The copper that rows leave which add and cut in turn: (cut, outline) of each, in file order."""
    if len(rows) >= 2048:
        # A positive island is cut only by later voids. Do not overlay the whole plane
        # again for every small island added back into an antipad.
        solids, voids = [], []
        for cut, shape in rows:
            if cut:
                voids.append(shape)
            else:
                solids.append((shape, len(voids)))
        tree = sh.STRtree(voids)
        pieces = []
        for k, (shape, first) in enumerate(solids):
            if k % 128 == 0:
                check()
            hits = tree.query(shape)
            holes = tree.geometries[hits[hits >= first]]
            if len(holes):
                union = sh.disjoint_subset_union_all if sh.geos_version >= (3, 12) else sh.union_all
                shape = shape.difference(union(holes))
            pieces.append(shape)
        return sh.union_all(pieces) if pieces else sh.Polygon()
    area = sh.Polygon()
    for cut, group in groupby(rows, key=lambda obj: obj[0]):
        pieces = sh.union_all([obj for _, obj in group])
        area = area.difference(pieces) if cut else area.union(pieces)
    return area


def copper(data, offsets, pitch, check, holes=None):
    """The copper of a NET in one Shape, and how many holes of the board took some of it away.

    Order matters for a copper island added back inside a void. The holes are the rows of the
    Shape that cut and name no NET. Those that take nothing away are left out altogether, so
    that the copper of a NET they do not reach is what it is without them.
    """
    rows = []
    for j, pos in enumerate(offsets):
        if j % 512 == 0:
            check()
        line = record(data, pos)
        rows.append((line.split(None, 1)[0].endswith("-"), _outline(line, pitch)))
    pierced = _pierce(data, offsets, rows, holes, pitch, check) if holes is not None else []
    if pierced:
        timeline = [*zip(offsets, rows, strict=True), *((pos, (True, shape)) for pos, shape in pierced)]
        rows = [row for _, row in sorted(timeline, key=lambda item: item[0])]
    area = sh.set_precision(_overlay(rows, check), 1e-10)
    sh.prepare(area)
    return area, len(pierced)


def _recover(points, segments, check):
    """Recover outline edges through existing contacts, bisecting only the remaining gaps."""
    for _ in range(14):
        check()
        mesh = Delaunay(points)
        triangles = mesh.simplices
        n = np.int64(len(points))
        a, b = np.sort(segments, axis=1).T
        u = triangles.astype(np.int64)
        v = np.roll(u, 1, axis=1)
        edges = np.minimum(u, v) * n + np.maximum(u, v)
        missing = (a != b) & ~np.isin(a * n + b, edges)
        if not missing.any():
            return points, segments, triangles
        a, b = a[missing], b[missing]
        left, right = points[a], points[b]
        mid = (left + right) * 0.5
        tree = cKDTree(points)
        delta = right - left
        length = np.linalg.norm(delta, axis=1)
        added, pieces = [], []
        for j, candidates in enumerate(tree.query_ball_point(mid, length * 0.5)):
            if j % 512 == 0:
                check()
            # Splitting at just the first contact can consume one Delaunay pass per contact.
            along = []
            for k in candidates:
                if k == a[j] or k == b[j]:
                    continue
                dx, dy = points[k] - left[j]
                if abs(dx * delta[j, 1] - dy * delta[j, 0]) < 1e-11 * length[j]:
                    along.append((dx * delta[j, 0] + dy * delta[j, 1], k))
            if along:
                interior = [k for _, k in sorted(along)]
            else:
                interior = [n + len(added)]
                added.append(mid[j])
            pieces.extend(pairwise([a[j], *interior, b[j]]))
        segments = np.vstack((segments[~missing], pieces))
        if added:
            points, ids = np.unique(np.vstack([points, added]).round(12), axis=0, return_inverse=True)
            segments = ids[segments]
    raise ValueError("구리면 경계 분할 실패 · 메시 간격을 변경해 주세요.")


def _predivide(points, segments, check):
    """Split outline segments with an occupied diameter disc before global triangulation."""
    check()
    tree = cKDTree(points)
    left, right = points[segments.T]
    done = []
    limit = 2 * len(points)
    for _ in range(10):
        check()
        mid = (left + right) / 2
        u, v = (right - left).T
        length = np.hypot(u, v)
        distance, at = tree.query(mid)
        split = distance < length * (0.5 - 1e-8)
        if not split.any() or len(points) + split.sum() > limit:
            break  # _recover checks all remaining constraints, including new neighbours.
        done.append(segments[~split])
        i, j = segments[split].T
        k = at[split]
        dx, dy = (points[k] - left[split]).T
        # Splitting beside a nearly tangent electrode by halves can put many outline
        # points closer than Qhull can separate. Project onto the edge, keeping the seed.
        add = abs(dx * v[split] - dy * u[split]) > 1e-11 * length[split]
        insert = mid[split]
        direction = right[split] - left[split]
        t = (dx * u[split] + dy * v[split]) / length[split] ** 2
        near = (abs(dx * v[split] - dy * u[split]) < 0.15 * length[split] ** 2) & (t > 0.1) & (t < 0.9)
        insert[near] = left[split][near] + t[near, None] * direction[near]
        k[add] = len(points) + np.arange(add.sum())
        points = np.vstack((points, insert[add].round(12)))
        segments = np.column_stack((i, k, k, j)).reshape(-1, 2)
        left, right = points[segments.T]
    return points, np.vstack([*done, segments])


def _triangulate(poly, seeds, pitch, check, adaptive=False):
    # Recover every boundary segment before selecting interior triangles.
    rings = sh.get_rings(sh.segmentize(poly, pitch))
    coords, group = sh.get_coordinates(rings, return_index=True)
    ends = np.flatnonzero(group[:-1] == group[1:])
    points = np.vstack([coords, seeds]).round(12)
    segments = np.column_stack((ends, ends + 1))
    if adaptive:
        points, segments = _predivide(points, segments, check)
    points, inverse = np.unique(points, axis=0, return_inverse=True)
    segments = inverse[segments]
    # Whether a segment is an edge is settled by the points next to it. Where those are a small
    # part of the sheet, the outline is split among them first, and the whole sheet is then
    # triangulated once instead of once more for each round of splits.
    if not adaptive:
        outline = np.unique(segments)
        reach = 2.5 * max(pitch, float(np.linalg.norm(np.diff(points[segments], axis=1), axis=2).max()))
        band = np.isfinite(cKDTree(points[outline]).query(points, distance_upper_bound=reach)[0])
        if 4 * band.sum() < len(points):
            local = np.cumsum(band) - 1
            near, split, _ = _recover(points[band], local[segments], check)
            if len(near) > band.sum():
                points, ids = np.unique(np.vstack([points, near]), axis=0, return_inverse=True)
                segments = ids[len(ids) - len(near) :][split]
    points, segments, triangles = _recover(points, segments, check)
    centers = points[triangles].mean(axis=1)
    inside = sh.contains_xy(poly, *centers.T)
    faces = triangles[inside]
    # Qhull may emit slivers along a collinear hull. Reject faces thinner than
    # the outline precision and verify that the mesh still covers the copper.
    a, b, c = points[faces].transpose(1, 0, 2)
    u, v = b - a, c - a
    area2 = abs(u[:, 0] * v[:, 1] - v[:, 0] * u[:, 1])
    longest = np.maximum.reduce([np.linalg.norm(d, axis=1) for d in (u, v, v - u)])
    keep = area2 > longest * 2e-10
    if not np.isclose(0.5 * area2[keep].sum(), poly.area, rtol=1e-5, atol=1e-18):
        raise ValueError("메시와 구리면 면적이 일치하지 않습니다.")
    return points, faces[keep]


def _capacity(n):
    """Logarithmic capacity of a regular n-gon of unit circumradius."""
    return 2 * sin(pi / n) * gamma(1 / n) / (2 ** (1 + 2 / n) * sqrt(pi) * gamma(0.5 + 1 / n))


_CAPACITY = np.array([1.0] * 3 + [_capacity(n) for n in range(3, 513)])


def _ring_element(log_ratio):
    """Conductances of the annulus between a contact disc and its ring of nodes, for unit sheet conductance.

    log_ratio is ln(KAPPA * ring radius / disc radius) per contact. Returns the conductance from
    the disc to each ring node, and between two ring nodes by their offset along the ring.
    """
    n = RING
    m = np.arange(1, n // 2 + 1)
    lam = np.empty((len(log_ratio), n))
    lam[:, 0] = 2 * pi / (n * log_ratio)
    lam[:, 1 : n // 2 + 1] = np.asarray(MODES) / np.tanh(np.outer(log_ratio, m))
    lam[:, n // 2 + 1 :] = lam[:, n // 2 - 1 : 0 : -1]
    offset = np.arange(n)
    return lam[:, 0], -(lam @ np.cos(2 * pi * np.outer(offset, offset) / n)) / n


def _circles(centres, radius, count, turn=0.0):
    """count[i] points on a circle around centres[i], the first one turn steps past the x axis."""
    owner = np.repeat(np.arange(len(count)), count)
    step = np.arange(len(owner)) - (np.cumsum(count) - count)[owner]
    angle = (step + turn) * (2 * pi / count[owner])
    return centres[owner] + radius[owner, None] * np.column_stack((np.cos(angle), np.sin(angle))), owner


def _hits(tree, centres, radius):
    """Tree points within radius[i] of centres[i], and the index i of each hit."""
    empty = np.empty(0, dtype=np.intp)
    if tree is None or not len(centres):
        return empty, empty
    found = tree.query_ball_point(centres, radius, return_sorted=False)
    size = np.fromiter(map(len, found), dtype=np.intp, count=len(found))
    if not size.any():
        return empty, empty
    points = np.concatenate([np.asarray(f, dtype=np.intp) for f in found if f])
    return points, np.repeat(np.arange(len(centres)), size)


def _frame(centres, frames, offset, size, turn=0.0):
    """Points about size apart on the outline at a distance offset around each rectangle, and their owner.

    A row of frames holds the half sides of a rectangle and the cosine and sine of its rotation.
    """
    w, h, co, si = frames.T
    quarter = 0.5 * pi * offset
    # A side and the arc around the corner at its end, four times.
    length = np.stack((2 * w, quarter, 2 * h, quarter) * 2, axis=1)
    count = np.ceil(length / size[:, None] - 1e-9).astype(int)
    count[:, ::2] = np.maximum(count[:, ::2], 1)
    count = count.ravel()
    piece = np.repeat(np.arange(len(count)), count)
    part = (np.arange(len(piece)) - (np.cumsum(count) - count)[piece] + turn) / count[piece]
    owner, quadrant = piece // 8, piece % 8 // 2
    swap = quadrant % 2 == 1
    a, b, d = np.where(swap, h[owner], w[owner]), np.where(swap, w[owner], h[owner]), offset[owner]
    arc = piece % 2 == 1
    angle = 0.5 * pi * part
    x = np.where(arc, -a - d * np.sin(angle), a - 2 * a * part)
    y = b + d * np.where(arc, np.cos(angle), 1.0)
    turned = 0.5 * pi * quadrant
    x, y = x * np.cos(turned) - y * np.sin(turned), x * np.sin(turned) + y * np.cos(turned)
    co, si = co[owner], si[owner]
    return centres[owner] + np.column_stack((x * co - y * si, x * si + y * co)), owner


def _beyond(points, centres, frames):
    """Distance from each point to its rectangle, zero inside it."""
    w, h, co, si = frames.T
    dx, dy = (points - centres).T
    along, across = np.abs(dx * co + dy * si) - w, np.abs(dy * co - dx * si) - h
    return np.hypot(np.maximum(along, 0.0), np.maximum(across, 0.0))


def _nearest(wall, points, xy, surface, frames):
    """The contact that owns the outline node nearest to each point, and the distance to that contact.

    wall holds a tree of outline nodes and the contact of each one. A contact ends at its
    rectangle in frames, or else at the circle of its radius in surface.
    """
    tree, of = wall
    k = of[tree.query(points)[1]]
    away = np.where(
        frames[k, 0] > 0,
        _beyond(points, xy[k], frames[k]),
        np.hypot(*(points - xy[k]).T) - surface[k],
    )
    return k, away


def _rectangles(centres, frames):
    w, h, co, si = frames.T[:, :, None]
    x, y = w * (1, -1, -1, 1), h * (1, 1, -1, -1)
    return sh.polygons(np.stack((x * co - y * si, x * si + y * co), axis=2) + centres[:, None])


def _discs(xy, electrodes, radii):
    """Drop discs inside a larger disc of their own electrode and separate those of different electrodes."""
    radii = radii.copy()
    keep = np.ones(len(xy), dtype=bool)
    order = np.argsort(-radii, kind="stable")
    order = order[radii[order] > 0]
    if len(order):
        tree = cKDTree(xy)
        found = tree.query_ball_point(xy[order], (2 + NEAR) * radii[order])
        for k, near in zip(order, found, strict=True):
            if len(near) < 2 or not keep[k]:
                continue
            for j in near:
                if j == k or not keep[j] or radii[j] > radii[k]:
                    continue
                distance = float(np.hypot(*(xy[j] - xy[k])))
                if electrodes[j] == electrodes[k]:
                    inside = distance + radii[j] <= radii[k] * (1 + 1e-9)
                    keep[j] = not inside or (radii[j] == radii[k] and j < k)
                    continue
                need = NEAR * max(radii[j], NEAR * radii[k])
                if radii[k] + radii[j] + need > distance:
                    radii[j] = min(radii[j], distance / (2 + NEAR))
                    radii[k] = max(distance - radii[j] - NEAR * max(radii[j], NEAR * radii[k]), 0.0)
    return keep, radii


def _separate(xy, electrodes, radii, frames):
    """Contacts that can be meshed side by side.

    A rectangle keeps its shape while it is clear of the other electrodes, and becomes the disc
    of its radius otherwise. A disc gives way to a rectangle and to a larger disc of another
    electrode, and a contact inside a larger one of its own electrode is dropped.
    """
    radii = radii.copy()
    keep = np.ones(len(xy), dtype=bool)
    boxed = (frames[:, :2] > 0).all(axis=1)
    index = np.flatnonzero(boxed)
    if len(index):
        short = frames[index, :2].min(axis=1)
        shapes = _rectangles(xy[index], frames[index])
        tree = sh.STRtree(shapes)
        a, b = tree.query(shapes, predicate="dwithin", distance=NEAR * short)
        touch = electrodes[index[a]] != electrodes[index[b]]
        boxed[index[a[touch]]] = boxed[index[b[touch]]] = False
        points = sh.points(xy)
        j, b = tree.query(points, predicate="dwithin", distance=NEAR * short.max())
        touch = (electrodes[j] != electrodes[index[b]]) & (
            sh.distance(points[j], shapes[b]) < NEAR * short[b]
        )
        boxed[index[b[touch]]] = False
        index = np.flatnonzero(boxed)
    if len(index):
        shapes = _rectangles(xy[index], frames[index])
        tree = sh.STRtree(shapes)
        loose = np.flatnonzero(~boxed)
        j, b = tree.query(points[loose], predicate="dwithin", distance=(1 + NEAR) * radii[loose])
        j, k = loose[j], index[b]
        other = electrodes[j] != electrodes[k]
        room = sh.distance(points[j[other]], shapes[b[other]]) / (1 + NEAR)
        np.minimum.at(radii, j[other], room)
        own = ~other
        j, k = j[own], k[own]
        w, h, co, si = frames[k].T
        dx, dy = (xy[j] - xy[k]).T
        within = (np.abs(dx * co + dy * si) <= w - radii[j] + 1e-12) & (
            np.abs(dy * co - dx * si) <= h - radii[j] + 1e-12
        )
        keep[j[within]] = False
    loose = np.flatnonzero(keep & ~boxed)
    kept, radii[loose] = _discs(xy[loose], electrodes[loose], radii[loose])
    keep[loose[~kept]] = False
    frames = np.where(boxed[:, None], frames, 0.0)
    radii = np.where(boxed, np.hypot(*frames[:, :2].T), radii)
    return xy[keep], electrodes[keep], radii[keep], frames[keep]


def _clearance(poly, xy):
    """Distance from each point to the nearest copper edge."""
    coords, ring = sh.get_coordinates(sh.get_rings(poly), return_index=True)
    ends = np.flatnonzero((ring[:-1] == ring[1:]) & (coords[:-1] != coords[1:]).any(axis=1))
    tree = sh.STRtree(sh.linestrings(np.stack((coords[ends], coords[ends + 1]), axis=1)))
    (source, _), distance = tree.query_nearest(sh.points(xy), return_distance=True, all_matches=False)
    edge = np.empty(len(xy))
    edge[source] = distance
    return edge


def _gaps(xy, electrodes, radii, reach, bend, exact=None):
    """Distance from each centre to the nearest edge of another contact, and of another electrode.

    Also returns the longest side that resolves the gaps from a contact to the other electrodes.
    The field across a gap much narrower than the bend radii next to it is linear, so sides may
    be longer than such a gap. Distances beyond reach need not be found, and exact corrects the
    distances of pairs with a rectangle.
    """
    count = len(xy)
    free = np.full(count, np.inf)
    apart = np.full(count, np.inf)
    side = np.full(count, np.inf)
    if count < 2:
        return free, apart, side
    tree = cKDTree(xy)

    def update(rows, cols):
        other = rows != cols
        rows, cols = rows[other], cols[other]
        values = np.hypot(*(xy[cols] - xy[rows]).T) - radii[cols]
        if exact:
            values = exact(rows, cols, values)
        np.minimum.at(free, rows, values)
        other = electrodes[rows] != electrodes[cols]
        rows, cols, values = rows[other], cols[other], values[other]
        np.minimum.at(apart, rows, values)
        gap = np.maximum(values - radii[rows], 0.0)
        mean = np.sqrt(gap * np.minimum(bend[rows], bend[cols]))
        np.minimum.at(side, rows, np.maximum(FRACTION * gap, ARC * mean))

    width = min(count, 9)
    distance, index = tree.query(xy, k=width)
    update(np.repeat(np.arange(count), width), index.ravel())
    if width < count:
        # A wide contact beyond the nearest centres can still have the nearest edge.
        limit = np.minimum(free, reach)
        common = min(radii.max(), 3 * np.quantile(radii, 0.9))
        search = limit + common
        unsafe = np.flatnonzero(distance[:, -1] < search)
        more, by = _hits(tree, xy[unsafe], search[unsafe])
        update(unsafe[by], more)
        wide = np.flatnonzero(radii > common)
        near, by = _hits(tree, xy[wide], radii[wide] + limit.max())
        j = wide[by]
        close = np.hypot(*(xy[near] - xy[j]).T) < radii[j] + limit[near]
        update(near[close], j[close])
    return free, apart, side


def _corners(poly):
    """Turns over 60 degrees, closing each ring independently."""
    points, group = sh.get_coordinates(sh.get_rings(poly), return_index=True)
    edge = np.flatnonzero(group[1:] == group[:-1])
    vectors = points[edge + 1] - points[edge]
    first = np.flatnonzero(np.diff(group[edge], prepend=-1))
    previous = np.roll(vectors, 1, axis=0)
    previous[first] = previous[np.roll(first, -1)]
    dot = np.einsum("ij,ij->i", previous, vectors)
    sharp = dot < 0.5 * np.hypot(*previous.T) * np.hypot(*vectors.T)
    return points[edge[sharp]]


def _graded(poly, pitch, xy, check, cells):
    """Split square cells near contacts and outline segments, including holes and slots."""
    check()
    x0, y0, x1, y1 = poly.bounds
    span = np.array((x1 - x0, y1 - y0))
    # Start coarse, even when a full-pitch lattice would not fit in memory.
    if poly.length / pitch + sh.get_num_coordinates(poly) > cells:
        raise ValueError(TOO_LARGE)
    step = 8 * pitch
    while np.ceil(span / step).prod() > cells:
        step *= 2
    nx, ny = np.ceil(span / step).astype(int)
    centers = (np.mgrid[:nx, :ny].reshape(2, -1).T + 0.5) * step + (x0, y0)
    boundary = cKDTree(sh.get_coordinates(sh.segmentize(poly, pitch)))
    features = cKDTree(np.vstack((xy, _corners(poly))))
    offsets = np.array([[-1, -1], [1, -1], [-1, 1], [1, 1]])
    finished = []
    remaining = cells
    while step > 1.5 * pitch and len(centers):
        check()
        # Keep a band of fine cells on the copper side of holes as well as the crossing cells.
        edge = np.isfinite(boundary.query(centers, distance_upper_bound=1.5 * step)[0])
        inside = sh.contains_xy(poly, *centers.T)
        near = np.isfinite(features.query(centers, distance_upper_bound=5 * step)[0])
        split = edge | (inside & near)
        finished.append(centers[inside & ~split])
        remaining -= len(finished[-1])
        parents = centers[split]
        step /= 2
        # Count only children that can contain a seed in the bounding box.
        parts = []
        available = remaining
        for shift in offsets * (step / 2):
            child = parents + shift
            margin = (step - pitch) / 2
            child = child[(child[:, 0] < x1 + margin) & (child[:, 1] < y1 + margin)]
            available -= len(child)
            if available < 0:
                raise ValueError(TOO_LARGE)
            parts.append(child)
        centers = np.vstack(parts)
    return np.vstack([*finished, centers])


def _lattice(poly, pitch, xy, check, cells, adaptive):
    """Grid seeds at the mesh pitch, halved step by step around a compact group of contacts."""
    x0, y0, x1, y1 = poly.bounds
    origin = np.array((x0 + pitch * 0.5, y0 + pitch * 0.5))
    if adaptive:
        grid = [_graded(poly, pitch, xy, check, cells)]
    else:
        grid = [np.mgrid[origin[0] : x1 : pitch, origin[1] : y1 : pitch].reshape(2, -1).T]
    low, high = xy.min(axis=0), xy.max(axis=0)
    span = float((high - low).max())
    target = max(span / 8, pitch / 8)
    levels = ceil(log2(pitch / target) - 1e-9) if target < pitch else 0
    for level in range(1, levels + 1):
        step = pitch / 2**level
        margin = span / 2 + 4 * step
        first = np.ceil((np.maximum(low - margin, (x0, y0)) - origin) / step).astype(int)
        last = np.floor((np.minimum(high + margin, (x1, y1)) - origin) / step).astype(int)
        if (last < first).any():
            continue
        i, j = np.mgrid[first[0] : last[0] + 1, first[1] : last[1] + 1].reshape(2, -1)
        fresh = (i % 2 != 0) | (j % 2 != 0)
        grid.append(origin + step * np.column_stack((i[fresh], j[fresh])))
    return np.vstack(grid), pitch / 2**levels


def sheet(
    poly,
    contacts,
    conductance,
    pitch,
    start,
    check,
    notes=None,
    budget=BUDGET,
    cells=CELLS,
    *,
    adaptive=False,
    background=0.0,
    vertices=False,
):
    """Mesh one copper polygon and return its conductances between electrodes and free vertices.

    contacts holds (x, y, electrode, radius) rows, and rows of one electrode form one terminal.
    A disc with clear copper around it joins the mesh through an analytic ring element. Any other
    disc becomes a polygon of the same logarithmic capacity inside a locally refined mesh, and a
    contact of zero radius stays a single mesh vertex. A fifth item (half width, half height,
    cosine, sine) makes the contact a rotated rectangle, whose radius is that of the disc used
    in its place where it is not clear of another electrode. The mesh around the electrodes is
    coarser, with a remark in notes, where refining it takes more than budget seeds.
    Oversized stacks use a separate background pitch and condensed contact patches.
    Patch solves also need the coordinates and vertex IDs of the boundary nodes.
    """
    xy = np.array([c[:2] for c in contacts], dtype=float)
    electrodes = np.array([c[2] for c in contacts], dtype=np.int64)
    radii = np.array([c[3] for c in contacts], dtype=float)
    frames = np.array([c[4] if len(c) > 4 and c[4] else (0.0, 0.0, 1.0, 0.0) for c in contacts])
    x0, y0, x1, y1 = poly.bounds
    grid_pitch = max(background, pitch)
    if (background or not adaptive) and (x1 - x0) * (y1 - y0) / grid_pitch**2 > cells:
        raise ValueError(TOO_LARGE)
    simplified = poly.simplify(min(pitch / 50, 4e-6), preserve_topology=True)
    if sh.intersects_xy(simplified, *xy.T).all():
        poly = simplified
    sh.prepare(poly)
    xy, electrodes, radii, frames = _separate(xy, electrodes, radii, frames)
    patches = {}
    if background:
        from . import clusters

        xy, electrodes, radii, frames, patches = clusters.group(
            poly, xy, electrodes, radii, frames, check
        )
    count = len(xy)
    singles = count - sum(len(groups) for groups, _ in patches.values())
    boxed = frames[:, 0] > 0
    framed = np.flatnonzero(boxed)
    disc = (radii > 0) & ~boxed
    exact = None
    if len(framed):
        shapes = sh.points(xy)
        shapes[framed] = _rectangles(xy[framed], frames[framed])
        solid = np.where(boxed, 0.0, radii)

        def exact(rows, cols, values):
            pair = np.flatnonzero(boxed[rows] | boxed[cols])
            i, j = rows[pair], cols[pair]
            values[pair] = sh.distance(shapes[i], shapes[j]) - solid[i] - solid[j] + radii[i]
            return values

    edge = _clearance(poly, xy)
    room = 1.2 if background else ROOM
    wide = np.maximum(REACH * grid_pitch, room * radii)
    # Gaps beyond these change neither the ring of a disc nor the sides of a polygon.
    reach = radii + np.maximum(np.where(boxed, 0.0, (wide - radii) / SHARE), pitch / FRACTION)
    short = 2 * frames[:, :2].min(axis=1)
    bend = np.where(boxed, short / 2, radii)
    free, apart, chord = _gaps(xy, electrodes, radii, reach, bend, exact)
    gap = np.maximum(free - radii, 0.0)
    rho = np.minimum.reduce([wide, radii + SHARE * gap, 0.85 * edge])
    macro = disc & (rho >= room * radii)
    rho[singles:] = radii[singles:]
    macro[singles:] = True
    clear = np.maximum(apart - radii, 1e-12)
    around = 4 * frames[framed, :2].sum(axis=1)
    grid, step = _lattice(poly, grid_pitch, xy, check, cells, adaptive and not background)
    if background:
        step = min(pitch, 0.05e-3)
        if len(poly.interiors):
            # Resolve current crowding around antipads inside the coarse far field.
            bounds = sh.bounds(sh.get_rings(poly)[1:])
            low, high = bounds[:, :2], bounds[:, 2:]
            width = high - low
            radius = width.min(axis=1) / 2
            use = (width.max(axis=1) < 3 * radius) & (radius < 3 * grid_pitch)
            count_ = 16 if grid_pitch <= 0.2e-3 else 12
            if use.sum() * count_ + len(grid) > cells:
                raise ValueError(TOO_LARGE)
            collar, _ = _circles(
                (low[use] + high[use]) / 2, radius[use] * 1.25, np.full(use.sum(), count_), 0.5
            )
            grid = np.vstack((grid, collar))
    grid = grid[sh.contains_xy(poly, *grid.T)]
    grid_tree = cKDTree(grid) if len(grid) else None
    coarse = 1.5 if background else 1.0
    for _ in range(12):
        ringed = np.flatnonzero(macro)
        plain = np.flatnonzero(disc & ~macro)
        ring_xy, ring_of = _circles(xy[ringed], rho[ringed], np.full(len(ringed), RING))
        while True:
            check()
            # A polygonal electrode has the logarithmic capacity of its disc, and stays clear of the next one.
            sides = 2 * pi * radii / np.maximum(np.minimum(chord * coarse, pitch), 1e-12)
            sides = np.clip(np.ceil(np.maximum(sides, np.sqrt(12.8 * radii / clear))), PLAIN, SIDES)
            sides = sides.astype(int)
            outline = radii / _CAPACITY[sides]
            side = np.maximum(chord[framed] * coarse, around / (4 * SIDES))
            side = np.minimum(side, np.minimum(short[framed] / PARTS, pitch))
            if sides[plain].sum() + (around / side).sum() > budget and coarse < 16:
                # Too many electrodes to refine the mesh around each of them as far as that.
                coarse *= 1.5
                continue
            rim, rim_of = _frame(xy[framed], frames[framed], np.zeros(len(framed)), side)
            extra = [_circles(xy[plain], outline[plain], sides[plain])[0], rim]
            owner = [np.repeat(plain, sides[plain]), framed[rim_of]]
            total = fixed = len(extra[0]) + len(rim)
            more = coarse >= 16
            surface = np.where(macro, rho, outline)
            wall_of = np.concatenate((*owner, ringed[ring_of]))
            wall = cKDTree(np.vstack((*extra, ring_xy))), wall_of
            cover = np.zeros(count)
            # Rings of seeds around each electrode, their spacing growing to that of the grid. They
            # end where another contact is nearer, which has seeds of its own.
            halo = plain if background else np.concatenate((plain, ringed))
            inner = surface[halo]
            radius = inner.copy()
            base = 2 * pi * radius / np.where(macro, RING, sides)[halo]
            size = base.copy()
            active = np.flatnonzero(size < step)
            half = 0.5
            while len(active) and (more or total <= budget):
                radius[active] += 0.85 * size[active]
                depth = radius[active] - inner[active]
                size[active] = np.minimum(step, base[active] + GRADE * coarse * depth)
                number_ = np.maximum(RING, np.ceil(2 * pi * radius[active] / size[active])).astype(int)
                points, source = _circles(xy[halo[active]], radius[active], number_, half)
                k, away = _nearest(wall, points, xy, surface, frames)
                keep = (k == halo[active][source]) | (away >= OVERLAP * depth[source])
                extra.append(points[keep])
                owner.append(halo[active][source[keep]])
                total += len(extra[-1])
                alive = np.bincount(source[keep], minlength=len(active)) > 0
                active = active[(size[active] < step) & alive]
                half = 0.5 - half
            cover[halo] = radius - inner + 0.5 * step
            if background and len(ringed):
                # A staggered ring resolves the field between a patch and the coarse exterior.
                distances = rho[ringed] * 1.5
                shell, by = _circles(xy[ringed], distances, np.full(len(ringed), RING), 0.5)
                k, away = _nearest(wall, shell, xy, surface, frames)
                keep = (k == ringed[by]) | (away >= 0.85 * (distances[by] - rho[ringed[by]]))
                extra.append(shell[keep])
                owner.append(ringed[by[keep]])
                cover[ringed] = 0.7 * rho[ringed]
            margin = np.zeros(len(framed))
            size = side.copy()
            active = np.flatnonzero(size < step)
            half = 0.5
            while len(active) and (more or total <= budget):
                margin[active] += 0.85 * size[active]
                size[active] = np.minimum(step, side[active] + GRADE * coarse * margin[active])
                at = framed[active]
                points, source = _frame(xy[at], frames[at], margin[active], size[active], half)
                k, away = _nearest(wall, points, xy, surface, frames)
                keep = (k == at[source]) | (away >= OVERLAP * margin[active][source])
                extra.append(points[keep])
                owner.append(at[source[keep]])
                total += len(extra[-1])
                alive = np.bincount(source[keep], minlength=len(active)) > 0
                active = active[(size[active] < step) & alive]
                half = 0.5 - half
            cover[framed] = margin + 0.5 * step
            if more or total <= budget:
                break
            coarse *= 1.5
        extra, owner = np.vstack(extra), np.concatenate(owner)
        loose = np.arange(len(extra)) >= fixed
        inside = sh.contains_xy(poly, *extra.T)
        extra, owner, loose = extra[inside], owner[inside], loose[inside]
        # Only its own nodes may lie on or inside a ring, or along the sides of a polygon.
        zone = np.where(macro, (1.08 if background else GUARD) * rho, outline * (1 + pi / sides))
        fenced = np.flatnonzero(disc)
        drop = np.zeros(len(grid), dtype=bool)
        drop[_hits(grid_tree, xy[fenced], zone[fenced])[0]] = True
        at, by = _hits(grid_tree, xy[framed], radii[framed] + 0.5 * side)
        drop[at[_beyond(grid[at], xy[framed[by]], frames[framed[by]]) <= 0.5 * side[by]]] = True
        if len(wall_of) and len(grid):
            # The grid starts where the seeds of the nearest contact end.
            k, away = _nearest(wall, grid, xy, surface, frames)
            drop |= away <= cover[k]
        if len(extra):
            # The outline of another electrode stays whole, however close it is.
            extra_tree = cKDTree(extra)
            foreign = np.zeros(len(extra), dtype=bool)
            at, by = _hits(extra_tree, xy[fenced], zone[fenced])
            k = fenced[by]
            foreign[at[(owner[at] != k) & (loose[at] | (electrodes[owner[at]] == electrodes[k]))]] = (
                True
            )
            at, by = _hits(extra_tree, xy[framed], radii[framed] + 0.5 * side)
            k = framed[by]
            near = (owner[at] != k) & (_beyond(extra[at], xy[k], frames[k]) <= 0.5 * side[by])
            foreign[at[near & (loose[at] | (electrodes[owner[at]] == electrodes[k]))]] = True
            extra = extra[~foreign]
        cloud, triangles = _triangulate(
            poly,
            np.vstack((xy, ring_xy, extra, grid[~drop])),
            max(pitch, background / 2),
            check,
            adaptive,
        )
        cloud_tree = cKDTree(cloud)
        distance, at = cloud_tree.query(xy)
        if (distance > 1e-11).any():
            raise ValueError("구리면 접점 분할 실패 · 메시 간격을 변경해 주세요.")
        vertex = np.full(len(cloud), -1, dtype=np.int64)
        # Every mesh vertex inside a polygonal electrode belongs to it.
        inside, by = _hits(cloud_tree, xy[plain], outline[plain] + 3e-12)
        if len(inside):
            k = plain[by]
            delta = cloud[inside] - xy[k]
            sector = 2 * pi / sides[k]
            angle = np.mod(np.arctan2(delta[:, 1], delta[:, 0]), sector) - sector / 2
            within = np.hypot(*delta.T) * np.cos(angle) <= outline[k] * np.cos(sector / 2) + 3e-12
            vertex[inside[within]] = electrodes[k[within]]
        inside, by = _hits(cloud_tree, xy[framed], radii[framed] + 3e-12)
        if len(inside):
            k = framed[by]
            within = _beyond(cloud[inside], xy[k], frames[k]) <= 3e-12
            vertex[inside[within]] = electrodes[k[within]]
        vertex[at] = electrodes
        # A ring element replaces the fan of triangles between a disc centre and its ring.
        failed = np.zeros(count, dtype=bool)
        ring_at = np.empty(0, dtype=np.intp)
        fan = np.zeros(len(triangles), dtype=bool)
        if len(ringed):
            distance, ring_at = cloud_tree.query(ring_xy)
            lost = (distance > 1e-11) | (vertex[ring_at] >= 0)
            failed[ringed[ring_of[lost]]] = True
            ring_owner = np.full(len(cloud), -1, dtype=np.intp)
            ring_owner[ring_at[~lost]] = ringed[ring_of[~lost]]
            centre = np.full(len(cloud), -1, dtype=np.intp)
            centre[at[ringed]] = ringed
            hub = centre[triangles]
            fan = (hub >= 0).any(axis=1)
            faces, hub = triangles[fan], hub[fan]
            col = hub.argmax(axis=1)
            rows = np.arange(len(faces))
            k = hub[rows, col]
            good = (
                ((hub >= 0).sum(axis=1) == 1)
                & (ring_owner[faces[rows, (col + 1) % 3]] == k)
                & (ring_owner[faces[rows, (col + 2) % 3]] == k)
            )
            failed[k[~good]] = True
            failed[ringed[np.bincount(k[good], minlength=count)[ringed] != RING]] = True
        if not failed.any():
            break
        if failed[singles:].any():
            raise ArithmeticError(clusters.INVALID)
        macro &= ~failed
    else:
        raise ValueError("구리면 접점 분할 실패 · 메시 간격을 변경해 주세요.")
    if coarse > (1.5 if background else 1) and notes is not None:
        notes.add("접점이 밀집한 구리면 · 접점 주변 메시를 줄여 계산")
    loose = vertex < 0
    vertex[loose] = start + np.arange(loose.sum())
    if not np.isin(electrodes, vertex[triangles]).all():
        raise ValueError("구리면 접점 분할 실패 · 메시 간격을 변경해 주세요.")
    a, b, c = cloud[triangles].transpose(1, 0, 2)
    u, v = b - a, c - a
    twice_area = np.abs(u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0])
    if not len(twice_area) or np.any(twice_area <= 0):
        raise ValueError("구리면에 면적이 0인 요소가 있습니다.")
    idx = vertex[triangles]
    parts = []
    for k in range(3):
        i, j = (k + 1) % 3, (k + 2) % 3
        p, q, r = (cloud[triangles[:, h]] for h in (i, j, k))
        weight = 0.5 * conductance * np.einsum("ij,ij->i", p - r, q - r) / twice_area
        keep = (idx[:, i] != idx[:, j]) & (weight != 0.0) & ~fan
        parts.append(np.column_stack((idx[keep, i], idx[keep, j], weight[keep])))
    if len(ringed):
        nodes = vertex[ring_at].reshape(len(ringed), RING)
        if patches:
            parts.extend(clusters.links(nodes, patches, conductance, ringed, check))
            nodes = nodes[ringed < singles]
            ringed = ringed[ringed < singles]
        spokes, ring = _ring_element(np.log(KAPPA * rho[ringed] / radii[ringed]))
        hubs = np.repeat(electrodes[ringed], RING)
        parts.append(np.column_stack((hubs, nodes.ravel(), np.repeat(conductance * spokes, RING))))
        i, j = np.triu_indices(RING, 1)
        between = (conductance * ring[:, j - i]).ravel()
        parts.append(np.column_stack((nodes[:, i].ravel(), nodes[:, j].ravel(), between)))
    result = start + int(loose.sum()), np.vstack(parts), len(triangles)
    return (*result, cloud, vertex) if vertices else result
