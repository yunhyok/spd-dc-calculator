import numpy as np
import pytest

from spd_dc import local_fem as fem

# Synthetic filled trapezoid. Different pitches, barrel materials and gaps on its two faces.
CELL = (145, 108, 96, 112, 17, 23, 14, 20, 21, 48, 52, 56)
SQUARE = (86, 86, 86, 86, 17, 17, 13, 22, 22, 54, 54, 54)
MODES = ("standard", "precision")


@pytest.mark.parametrize(
    "analysis, expected",
    [
        ("standard", (635.44, 417.82, 155.87, 155.87, 417.82, 882.61)),
        ("precision", (819.30, 494.64, 134.31, 134.31, 494.65, 1015.08)),
    ],
)
def test_junction_against_finer_mesh(analysis, expected):
    # Reference calculation with 13 radial rings, 9 metal slices in 3-D and a
    # zero-mean pseudoinverse reduction. Branch order is 01, 02, 03, 12, 13, 23.
    edges = fem.admittance(analysis, CELL)
    assert isinstance(edges, tuple) and edges is fem.admittance(analysis, CELL)
    np.testing.assert_allclose(edges, expected, rtol=0.015)
    assert sum(edges[1:5]) == pytest.approx(sum(expected[1:5]), rel=0.005)


@pytest.mark.parametrize("analysis", MODES)
def test_filled_square_at_one_trace_width(analysis):
    # The side spacing equals the trace width. All four sides must be equivalent.
    g = np.array(fem.admittance(analysis, SQUARE))
    np.testing.assert_allclose(g[[0, 1, 4, 5]], g[0], rtol=1e-4)
    assert g[2] == pytest.approx(g[3], rel=1e-4)
    assert g[0] > g[2] > 0
    y = np.zeros((4, 4))
    y[np.triu_indices(4, 1)] = -g
    y += y.T
    y -= np.diag(y.sum(axis=1))
    eigenvalues = np.linalg.eigvalsh(y)
    assert abs(eigenvalues[0]) < 1e-10
    assert eigenvalues[1] > 0


@pytest.mark.parametrize("analysis", MODES)
def test_port_reversal_and_geometric_and_material_scaling(analysis):
    x, a, b, w, r, s, t, h, k, u, v, metal = CELL
    back = (x, b, a, w, s, r, t, k, h, v, u, metal)
    g = np.array(fem.admittance(analysis, CELL))
    # Unstructured triangular meshes on the reflected geometry can choose different diagonals.
    np.testing.assert_allclose(fem.admittance(analysis, back), g[[5, 1, 3, 2, 4, 0]], rtol=1e-4)
    scaled = tuple(2 * length for length in CELL[:9]) + CELL[9:]
    np.testing.assert_allclose(fem.admittance(analysis, scaled), 2 * g, rtol=1e-4)
    metals = CELL[:9] + tuple(3 * conductivity for conductivity in CELL[9:])
    np.testing.assert_allclose(fem.admittance(analysis, metals), 3 * g, rtol=1e-10)


def test_linear_field_through_extruded_copper():
    # A square split on its diagonal, with a unit drop across the thickness.
    points = np.array([[0, 0], [7, 0], [7, 7], [0, 7]])
    faces = np.array([[0, 1, 2], [0, 2, 3]])
    k, m = fem._forms(points, faces)
    y = fem._prisms(k, m, length=3, slices=5) * 41
    current = y @ np.repeat(np.linspace(1, 0, 6), 4)
    np.testing.assert_allclose(current[4:-4], 0, atol=1e-12)
    assert current[:4].sum() == pytest.approx(41 * 49 / 3)
    assert current[-4:].sum() == pytest.approx(-41 * 49 / 3)


def test_remove_existing_axial_resistance_including_ground_lead():
    # Reduction of a star with four unequal spokes has a closed form.
    def star(resistance):
        g = 1 / resistance
        return np.diag(g) - np.outer(g, g) / g.sum()

    leads = np.array([0.3, 0.8, 0.1, 0.7])
    spokes = np.array([1.0, 2.0, 3.0, 4.0])
    measured = star(spokes + leads)
    expected = -star(spokes)[np.triu_indices(4, 1)]
    np.testing.assert_allclose(fem._deembed(measured, leads), expected, rtol=1e-12)
    with pytest.raises(ArithmeticError):
        fem._deembed(measured, leads + 10)
    measured[0, 1] += 0.1
    with pytest.raises(ArithmeticError):
        fem._deembed(measured, leads)


@pytest.mark.parametrize(
    "index, value",
    [
        (0, 1e8),
        (1, 30),
        (2, None),
        (3, 40),
        (3, 1e100),
        (4, 0),
        (5, -1),
        (6, np.nan),
        (8, 1e6),
        (11, np.inf),
    ],
)
def test_reject_invalid_or_unbounded_cell_before_meshing(index, value, monkeypatch):
    def no_mesh(*args):
        pytest.fail("Allocated a mesh before validating the geometry")

    monkeypatch.setattr(fem, "_mesh", no_mesh)
    dimensions = (*CELL[:index], value, *CELL[index + 1 :])
    with pytest.raises(ValueError):
        fem.admittance("precision", dimensions)


def test_unknown_mode_or_dimension_count():
    with pytest.raises(ValueError):
        fem.admittance("unknown", CELL)
    with pytest.raises(ValueError):
        fem.admittance("standard", CELL[:-1])
