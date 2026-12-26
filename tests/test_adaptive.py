"""Geometry-graded meshes must retain narrow paths, holes, and distinct electrodes."""

from math import acosh, pi

import numpy as np
import pytest
from shapely import Point, Polygon, box, distance, points, union_all
from shapely.affinity import translate

from spd_dc.measure import MODES
from spd_dc.network import solve
from spd_dc.sheet import _corners, _triangulate, sheet


def resistance(area, contacts, pitch, adaptive, **limits):
    n, edges, faces = sheet(area, contacts, 1.0, pitch, 2, lambda: None, adaptive=adaptive, **limits)
    return solve(n, edges, [0], [1], MODES[0], fem=True)[0, 0], faces


def test_grid_reaches_both_contacts_and_matches_wide_sheet_solution():
    copper = box(0, 0, 60e-3, 60e-3)
    contacts = [(x, 30e-3, k, 0.3e-3) for k, x in enumerate((28.5e-3, 31.5e-3))]
    expected = acosh(3 / 0.6) / pi
    regular, full = resistance(copper, contacts, 0.35e-3, False)
    adaptive, reduced = resistance(copper, contacts, 0.35e-3, True)
    assert adaptive == pytest.approx(expected, rel=0.01)
    assert adaptive == pytest.approx(regular, rel=0.002)
    assert reduced < full / 4


@pytest.mark.parametrize("adaptive, compact", [(False, False), (True, False), (True, True)])
def test_eccentric_disc_with_continuously_grounded_rim(adaptive, compact):
    # Eccentric annulus. The closest gap carries most current.
    outer, inner, shift = 5e-3, 0.2e-3, 4.4e-3
    conductance = 58e6 * 35e-6
    expected = acosh((outer**2 + inner**2 - shift**2) / (2 * outer * inner)) / (2 * pi * conductance)
    angles = np.linspace(0, 2 * pi, 360, endpoint=False)
    rim = outer * np.column_stack((np.cos(angles), np.sin(angles)))
    copper = Polygon(rim)
    contacts = [(shift, 0, 0, inner), *((x, y, 1, 0.0) for x, y in rim)]
    errors = []
    for pitch, background in ((0.175e-3, 0.35e-3), (0.05e-3, 0.20e-3)):
        size, edges, _, xy, ids = sheet(
            copper,
            contacts,
            conductance,
            pitch,
            2,
            lambda: None,
            adaptive=adaptive,
            background=background if compact else 0,
            vertices=True,
        )
        # Include vertices added by boundary recovery. The outer electrode has no gaps.
        ground = np.unique(ids[distance(points(xy), copper.boundary) < 1e-10]).tolist()
        value = solve(size, edges, [0], ground, MODES[0], fem=True)[0, 0]
        errors.append(abs(value / expected - 1))
    assert errors[1] < errors[0] < (0.04 if compact else 0.02)


def test_slotted_copper_and_hole_leave_a_narrow_bridge():
    # Coordinate unit here is mm. Two facing slots leave a 0.3 mm wide current path.
    voids = [box(10, -1, 12, 4.85), box(10, 5.15, 12, 11), Point(6, 4).buffer(1.5)]
    copper = box(0, 0, 24, 10) - union_all(voids)
    contacts = [(1, 5, 0, 0.28), (23, 5, 1, 0.28)]
    regular, full = resistance(copper, contacts, 0.1, False)
    adaptive, reduced = resistance(copper, contacts, 0.1, True)
    assert adaptive > 2 / 0.3
    assert adaptive == pytest.approx(regular, rel=0.003)
    assert reduced < full / 2
    moved, _ = resistance(
        translate(copper, 70, -43), [(x + 70, y - 43, *v) for x, y, *v in contacts], 0.1, True
    )
    assert moved == pytest.approx(adaptive, rel=0.001)


def test_corners_of_closed_outer_and_inner_loops():
    # Smooth round holes should not be treated as clusters of sharp corners.
    outer, hole = box(0, 0, 24, 10), box(4, 1, 6, 9)
    corners = _corners(outer - hole - Point(12, 5).buffer(1.5))
    assert set(map(tuple, corners)) == set(outer.exterior.coords) | set(hole.exterior.coords)


def test_perforated_plate_preserves_current_paths_between_round_holes():
    holes = [
        Point(x, y).buffer(0.47, quad_segs=8)
        for x in np.arange(2, 11.5, 1.5)
        for y in np.arange(0.75, 5.7, 1.5)
    ]
    plate = box(0, 0, 13, 6) - union_all(holes)
    contacts = [(0.6, 3, 0, 0.2), (12.4, 3, 1, 0.2)]
    regular, full = resistance(plate, contacts, 0.05, False)
    adaptive, reduced = resistance(plate, contacts, 0.05, True)
    assert adaptive == pytest.approx(regular, rel=0.003)
    assert reduced < 0.65 * full


def test_adaptive_bounds_the_actual_grid_before_allocation():
    copper = box(0, 0, 0.2, 0.2)
    cc = [(0.003, 0.01, 0, 2e-4), (0.199, 0.18, 1, 2e-4)]
    with pytest.raises(ValueError, match="너무 큽니다"):
        resistance(copper, cc, 0.2e-3, False, cells=100_000)
    r, count = resistance(copper, cc, 0.2e-3, True, cells=100_000)
    assert 0 < r < 10 and count < 100_000
    with pytest.raises(ValueError, match="너무 큽니다"):
        resistance(copper, cc, 1e-9, True, cells=100_000)
    with pytest.raises(ValueError, match="너무 큽니다"):
        resistance(copper, cc, 0.2e-3, True, cells=6_000)


def test_predivision_preserves_boundary_and_cancellation():
    poly = box(0, 0, 8, 4)
    seeds = np.array([[1.2, 0], [1.25, 0], [5, 1e-4], [6, 1e-5]])
    points, triangles = _triangulate(poly, seeds, 10, lambda: None, adaptive=True)
    assert set(map(tuple, seeds)) <= set(map(tuple, points[triangles].reshape(-1, 2)))

    def cancel():
        raise InterruptedError

    with pytest.raises(InterruptedError):
        _triangulate(poly, seeds, 10, cancel, adaptive=True)
    with pytest.raises(InterruptedError):
        sheet(poly, [(1, 2, 0, 0.2), (5, 1, 1, 0.2)], 1, 0.1, 2, cancel, adaptive=True)


@pytest.mark.parametrize("width,height", [(512, 4), (45, 46)])
def test_padding_outside_the_last_row_does_not_spend_the_cell_limit(width, height):
    contacts = [(1, 1, 0, 0.2), (width - 1, height - 1, 1, 0.2)]
    value, _ = resistance(box(0, 0, width, height), contacts, 1, True, cells=width * height + 1)
    assert 0 < value < np.inf
