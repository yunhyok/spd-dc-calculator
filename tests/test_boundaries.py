from itertools import pairwise

import numpy as np
from shapely import Polygon

from spd_dc.sheet import _triangulate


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
