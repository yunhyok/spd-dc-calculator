"""Plane outlines and a conforming linear triangular DC sheet model (SI units)."""

from itertools import groupby

import numpy as np
import shapely as sh
from scipy.spatial import Delaunay, cKDTree

from .spd import number, record


def _outline(line, pitch):
    token, text = line.split(None, 1)
    values = [number(x) for x in text.split() if x[0] in ".+-0123456789"]
    shape = token.lower()
    if shape.startswith("box"):
        x, y, w, h = values
        obj = sh.box(x, y, x + w, y + h)
    elif shape.startswith("circle"):
        x, y, r = values
        if r <= 0:
            raise ValueError("Circle 반지름 오류")
        obj = sh.Point(x, y).buffer(r, quad_segs=max(4, min(32, int(4 * r / pitch))))
    elif shape.startswith("polygon"):
        obj = sh.Polygon(np.array(values).reshape(-1, 2))
    else:
        raise ValueError(f"지원하지 않는 영역 · {token}")
    if not obj.is_valid:
        obj = sh.make_valid(obj)
    return obj


def copper(data, offsets, pitch, check):
    """Order matters for a copper island added back inside a void."""

    def objects():
        for j, pos in enumerate(offsets):
            if j % 512 == 0:
                check()
            line = record(data, pos)
            yield line.split(None, 1)[0].endswith("-"), _outline(line, pitch)

    area = sh.Polygon()
    for cut, group in groupby(objects(), key=lambda obj: obj[0]):
        pieces = sh.union_all([obj for _, obj in group])
        area = area.difference(pieces) if cut else area.union(pieces)
    area = sh.set_precision(area, 1e-10)
    sh.prepare(area)
    return area


def _triangulate(poly, seeds, pitch, check):
    # Recover every boundary segment before selecting interior triangles.
    rings = sh.get_rings(sh.segmentize(poly, pitch))
    coords, group = sh.get_coordinates(rings, return_index=True)
    ends = np.flatnonzero(group[:-1] == group[1:])
    points, inverse = np.unique(np.vstack([coords, seeds]).round(12), axis=0, return_inverse=True)
    segments = np.column_stack((inverse[ends], inverse[ends + 1]))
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
            break
        left, right = points[a[missing]], points[b[missing]]
        mid = (left + right) * 0.5
        # A contact on the boundary must split it at the actual contact coordinate.
        tree = cKDTree(points)
        delta = right - left
        length = np.linalg.norm(delta, axis=1)
        for j, candidates in enumerate(tree.query_ball_point(mid, length * 0.5)):
            for k in candidates:
                p = points[k]
                if np.array_equal(p, left[j]) or np.array_equal(p, right[j]):
                    continue
                dx, dy = p - left[j]
                if abs(dx * delta[j, 1] - dy * delta[j, 0]) < 1e-11 * length[j]:
                    mid[j] = p
                    break
        points, ids = np.unique(np.vstack([points, mid]).round(12), axis=0, return_inverse=True)
        new = ids[n:]
        segments = np.vstack(
            (
                ids[segments[~missing]],
                np.column_stack((ids[a[missing]], new)),
                np.column_stack((new, ids[b[missing]])),
            )
        )
    else:
        raise ValueError("구리면 경계 분할 실패 · 메시 간격을 변경해 주세요.")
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


def sheet(poly, contacts, conductance, pitch, start, check):
    """Map finite contact areas to electrode vertices, then assemble cotangent weights."""
    xy = np.array([c[:2] for c in contacts])
    electrodes = np.array([c[2] for c in contacts], dtype=np.intp)
    radii = np.array([c[3] for c in contacts])
    tree = cKDTree(xy)
    neighbor = tree.query(xy, k=2)[0][:, 1]
    radii = np.minimum(radii, 0.45 * neighbor)
    pitch = min(pitch, max(np.ptp(xy, axis=0).max() / 8, pitch / 8))
    x0, y0, x1, y1 = poly.bounds
    if (x1 - x0) * (y1 - y0) / pitch**2 > 500_000:
        raise ValueError("구리면 메시가 너무 큽니다. 메시 간격을 늘려 주세요.")
    grid = np.mgrid[x0 + pitch * 0.5 : x1 : pitch, y0 + pitch * 0.5 : y1 : pitch].reshape(2, -1).T
    angle = np.arange(8) * (np.pi / 4)
    rays = np.column_stack((np.cos(angle), np.sin(angle)))
    ring = xy[:, None] + radii[:, None, None] * rays
    outer = xy[:, None] + np.minimum(2.2 * radii, neighbor * 0.48)[:, None, None] * rays
    simplified = poly.simplify(min(pitch / 50, 4e-6), preserve_topology=True)
    if sh.intersects_xy(simplified, *xy.T).all():
        poly = simplified
    sh.prepare(poly)
    seeds = np.vstack((grid, ring.reshape(-1, 2), outer.reshape(-1, 2)))
    seeds = seeds[sh.contains_xy(poly, *seeds.T)]
    cloud, triangles = _triangulate(poly, np.vstack((xy, seeds)), pitch, check)
    distances, near = tree.query(cloud)
    contact = distances <= radii[near] + 1e-12
    vertex = np.empty(len(cloud), dtype=np.int64)
    vertex[contact] = electrodes[near[contact]]
    vertex[~contact] = start + np.arange((~contact).sum())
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
        keep = (idx[:, i] != idx[:, j]) & (weight != 0.0)
        parts.append(np.column_stack((idx[keep, i], idx[keep, j], weight[keep])))
    return start + int((~contact).sum()), np.vstack(parts), len(triangles)
