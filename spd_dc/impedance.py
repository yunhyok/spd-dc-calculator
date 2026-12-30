"""Characteristic impedance of a trace, from the stackup and the copper above and below it."""

from functools import lru_cache
from itertools import pairwise
from math import sqrt

import numpy as np
import shapely as sh

from .network import MODES, solve
from .sheet import _outline
from .spd import record

ETA0 = 376.730313668  # ohms, the impedance of free space
UNKNOWN = "특성 임피던스 미산출 구간 · 유전율을 알 수 없는 Medium"
# Cells across the smallest dimension at a corner of the conductor, their growth with the
# distance from it, and how many times the dimensions away a side without a plane is closed.
FINE, GROWTH, FAR = 32, 0.1, 40
LIMIT = 1_000_000  # outlines of copper that a process keeps: about a gigabyte of them
CROWDED = "다른 NET의 구리 도형이 100만 개를 넘는 도면"

_planes = {}  # (drawing, layer) -> tree of the outlines that add copper there, and the NET of each


def _lines(stops, focus, fine):
    """Grid lines at the stops and between them, close together near the focus."""
    lines = [stops[0]]
    for a, b in pairwise(stops):
        x = [a]
        while x[-1] < b:
            x.append(x[-1] + (fine + GROWTH * min(abs(x[-1] - f) for f in focus)) / (1 + GROWTH))
        lines.extend(a + (b - a) * (np.array(x[1:]) - a) / (x[-1] - a))
        lines[-1] = b
    return np.array(lines)


@lru_cache(maxsize=4096)
def line(width, thickness, fill, below, above):
    """Ohms of a rectangular conductor that lies alone between or over wide planes.

    below and above are the dielectric layers on that side as (thickness, permittivity), from
    the conductor outward, and whether a plane ends them. Beyond the last one of a side without
    a plane is air. fill is the permittivity beside the conductor on its own layer.

    The capacitance of the cross-section is solved on a grid, once as it is and once in air:
    the two give the impedance of a line without loss whose wave is transverse. The grid makes
    the capacitance a little too large, and the impedance about 0.1 % too small.
    """
    gaps = [sum(t for t, _ in slabs) for slabs, plane in (below, above) if plane]
    reach = FAR * (width + thickness + min(gaps))
    half = width / 2
    # A dimension next to nothing does not make steps too small to add up.
    fine = max(min(half, thickness, *gaps) / FINE, reach * 1e-12)
    levels, slabs = [0.0], []  # from the lowest plane, or the closed end of the air, upward
    for t, permittivity in [*([] if below[1] else [(reach, 1.0)]), *reversed(below[0])]:
        levels.append(levels[-1] + t)
        slabs.append(permittivity)
    foot = levels[-1]
    for t, permittivity in [(thickness, fill), *above[0], *([] if above[1] else [(reach, 1.0)])]:
        levels.append(levels[-1] + t)
        slabs.append(permittivity)
    xs = _lines([0.0, half, half + reach], [half], fine)
    ys = _lines(levels, [foot, foot + thickness], fine)
    dx, dy = np.diff(xs), np.diff(ys)
    ids = np.arange(len(xs) * len(ys)).reshape(len(xs), len(ys))
    # Half of the cross-section: the middle of the conductor is at x = 0.
    metal = (xs[:, None] <= half) & (ys >= foot) & (ys <= foot + thickness)
    planes = np.zeros_like(metal)
    planes[:, [0, -1]] = True
    row = np.asarray(slabs)[np.searchsorted(levels, (ys[1:] + ys[:-1]) / 2) - 1]

    def ohm(permittivity):
        # The triangles of a grid of rectangles give each grid line the cells on its two sides.
        across = np.pad(permittivity * dy, 1)
        along = np.pad(np.outer(dx, permittivity), ((1, 1), (0, 0)))
        edges = np.concatenate(
            [
                np.column_stack(
                    [
                        ids[:-1].ravel(),
                        ids[1:].ravel(),
                        np.outer(1 / dx, across[:-1] + across[1:]).ravel(),
                    ]
                ),
                np.column_stack(
                    [ids[:, :-1].ravel(), ids[:, 1:].ravel(), ((along[:-1] + along[1:]) / dy).ravel()]
                ),
            ]
        )
        # Permittivity for conductance, at twice its weight for the half that is solved: the
        # resistance is the permittivity of free space over the capacitance of the whole line.
        return solve(ids.size, edges, ids[metal], ids[planes], MODES[0])[0, 0]

    air = ohm(np.ones_like(row))
    # One dielectric all around only scales the capacitance in air.
    return ETA0 * sqrt(air * (air / slabs[0] if len(set(slabs)) == 1 else ohm(row)))


def _copper(board, data, layer, check):
    """Tree of the outlines that add copper on a layer, and the NET of each."""
    key = board.path, board.stamp, layer
    found = _planes.get(key)
    if found is None:
        if any(drawing[:2] != key[:2] for drawing in _planes):
            _planes.clear()  # of a drawing that is no longer measured
        rows = [
            (net, offsets)
            for shape, own in board.solids.items()
            if board.patches.get(shape, (shape,))[0] == layer
            for net, offsets in own.items()
        ]
        kept = sum(len(owners) for _, owners in _planes.values())
        if kept + sum(len(offsets) for _, offsets in rows) > LIMIT:
            raise ValueError(CROWDED)
        outlines, nets = [], []
        for net, offsets in rows:
            for k, pos in enumerate(offsets):
                if k % 512 == 0:
                    check()
                try:
                    outlines.append(_outline(record(data, pos), 1e-4))
                except ValueError:
                    continue  # a row that its own NET reports
                nets.append(net)
        found = _planes[key] = sh.STRtree(outlines), np.array(nets, dtype=object)
    return found


def _fill(stack, k):
    """Permittivity beside a conductor: the mean of the dielectrics over and under its layer."""
    sides = []
    for step in (-1, 1):
        j = k + step
        while 0 <= j < len(stack) and stack[j][0]:
            j += step
        if not 0 <= j < len(stack):
            return 1.0  # the outermost conductor lies in air
        sides.append(stack[j][2])
    return None if None in sides else sum(sides) / 2


def ohms(board, data, net, runs, check=lambda: None, notes=None):
    """Characteristic impedance of each run of a trace in ohms, 0.0 where it has none.

    A run is (layer, x and y of its middle, width at either end). The plane over it, and the one
    under it, is the nearest layer on which an outline of another NET that adds copper covers
    the middle of the run and as much around it as the layer is away. Without a plane on either
    side, or where the permittivity of a layer between is not known, there is no impedance.
    """
    # shortcut: a cut in the copper of a plane is not read, nor the UpperRef and LowerRef of a
    # Trace row, so a trace over an antipad or a slot counts as over the plane. Read the cuts
    # (sheet.copper), or those two where a drawing has them, when that has to be told apart.
    stack = board.stack
    place = {name: k for k, (name, _, _) in enumerate(stack) if name}
    result = [0.0] * len(runs)
    by_layer = {}
    for k, run in enumerate(runs):
        by_layer.setdefault(run[0], []).append(k)
    for layer, members in by_layer.items():
        x, y, start, end = np.array([runs[k][1:] for k in members]).T
        width = (start + end) / 2
        centres = sh.points(x, y)
        sides = []  # for the side over the layer and the one under it: index in the stack, or -1
        for step in (-1, 1):
            plane = np.full(len(members), -1)
            j, away = place[layer] + step, 0.0
            while 0 <= j < len(stack) and (plane < 0).any():
                check()
                name, t, _ = stack[j]
                if name and away > 0:
                    tree, owners = _copper(board, data, name, check)
                    left = np.flatnonzero(plane < 0)
                    area = sh.buffer(centres[left], width[left] / 2 + away, quad_segs=4)
                    asked, found = tree.query(area, predicate="within")
                    plane[left[asked[owners[found] != net]]] = j
                away += t
                j += step
            sides.append(plane)
        for k, up, down, w, taper in zip(members, *sides, width, start != end, strict=True):
            if up < 0 and down < 0 or w <= 0:
                continue
            ends = []
            for step, plane in ((1, down), (-1, up)):
                stop = plane if plane >= 0 else (-1 if step < 0 else len(stack))
                between = range(place[layer] + step, stop, step)
                ends.append(
                    (
                        tuple(
                            (stack[j][1], _fill(stack, j) if stack[j][0] else stack[j][2])
                            for j in between
                        ),
                        plane >= 0,
                    )
                )
            fill = _fill(stack, place[layer])
            if fill is None or any(e is None for slabs, _ in ends for _, e in slabs):
                if notes is not None:
                    notes.add(UNKNOWN)
                continue
            # Three figures of a width, and two of the mean width of a taper: the steps of a
            # teardrop are not a cross-section each.
            check()
            result[k] = line(float(f"{w:.{2 if taper else 3}g}"), stack[place[layer]][1], fill, *ends)
    return result
