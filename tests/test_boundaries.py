from itertools import pairwise

import numpy as np
from shapely import Polygon, box

from spd_dc.sheet import _triangulate, copper


def test_near_tangent_seed_is_retained_beside_a_slanted_hole():
    a = np.array([0.007, 0.015])
    edge = np.array([10.8, 11.6]) * 1e-6
    normal = np.array([-edge[1], edge[0]])
    hole = Polygon([a, a + edge, a + edge + normal, a + normal])
    poly = box(-0.05, -0.04, 0.05, 0.04) - hole
    foot = a + 0.313 * edge
    seed = foot - normal / np.linalg.norm(normal) * 0.62e-9
    vertices, faces = _triangulate(poly, seed[None], 1e-3, lambda: None, adaptive=True)
    used = vertices[np.unique(faces)]
    for point in (seed, foot):
        assert np.linalg.norm(used - point, axis=1).min() < 1e-12


def test_bulk_outline_cuts_only_earlier_copper_and_preserves_islands():
    records = [
        b"Box0- 0 0 20 20\n",
        b"Box1+ 0 0 10 10\n",
        b"Box2- 1 1 8 8\n",
        b"Box3+ 2 2 6 6\n",
        b"Box4- 3 3 4 4\n",
    ]
    offsets = np.cumsum([0] + list(map(len, records))).tolist()
    data = b"".join(records) + b"Box5- 20 20 1 1\n"
    expected, _ = copper(data, offsets, 0.1, lambda: None)
    bulk, _ = copper(data, offsets + [offsets[-1]] * 2048, 0.1, lambda: None)
    assert bulk.equals(expected) and bulk.area == 56


def test_many_contacts_on_one_outline_edge():
    # The number of contacts exceeds the recovery pass limit.
    end = np.array([0.3e-3, -0.4e-3])
    side = np.array([0.2e-3, 0.15e-3])
    polygon = Polygon([(0, 0), end, end + side, side])
    chain = np.linspace((0, 0), end, 65).round(12)
    points, faces = _triangulate(polygon, chain[1:-1], 1e-3, lambda: None)
    ids = {tuple(p): k for k, p in enumerate(points)}
    edges = {frozenset(edge) for face in faces for edge in pairwise([*face, face[0]])}
    vertices = [ids[tuple(p)] for p in chain]
    for i, j in pairwise(vertices):
        assert frozenset((i, j)) in edges
