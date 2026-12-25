import numpy as np
import pytest

from spd_dc.network import MODES, solve

LL, LM, ML, MM = MODES
STAR = [(i, 4, 1 / r) for i, r in enumerate([2, 6, 4, 12])]


@pytest.mark.parametrize(
    "mode, expected",
    [
        (LL, [[4.5]]),
        (LM, [[5.5, 13.5]]),
        (ML, [[5], [9]]),
        (MM, [[6, 14], [10, 18]]),
    ],
)
def test_lumped_arms_are_parallel_and_unmeasured_arms_are_open(mode, expected):
    result = solve(5, iter(STAR), [0, 1], [2, 3], mode)
    np.testing.assert_allclose(result, expected)


def test_parallel_edges_reversed_edges_and_self_loops():
    edges = np.array([(0, 1, 0.25), (1, 0, 0.75), (1, 1, 50), (1, 2, 0.5)])
    np.testing.assert_allclose(solve(3, edges, [0], [2], LL), [[3]])


def test_distinct_pins_at_same_vertex_keep_order_and_multiplicity():
    actual = solve(5, STAR, [2, 0, 2], [3, 2], MM)
    np.testing.assert_allclose(actual, [[16, 0], [14, 6], [16, 0]])
    np.testing.assert_array_equal(solve(5, STAR, [0, 1], [2, 1], LL), [[0]])
    np.testing.assert_allclose(solve(5, STAR, [0, 1], [2, 1], LM), [[5.5, 0]])
    np.testing.assert_allclose(solve(5, STAR, [0, 1], [2, 1], ML), [[4.4], [0]])


def test_disconnected_components_and_isolated_terminals():
    edges = [(0, 1, 1.0), (2, 3, 0.5)]
    actual = solve(6, edges, [0, 2, 4], [1, 3, 4, 5], MM)
    inf = np.inf
    np.testing.assert_allclose(actual, [[1, inf, inf, inf], [inf, 2, inf, inf], [inf, inf, 0, inf]])
    np.testing.assert_allclose(solve(6, edges, [0, 2], [1, 3], LL), [[2 / 3]])
    np.testing.assert_array_equal(solve(2, [], [0], [1], LL), [[inf]])
    np.testing.assert_array_equal(solve(1, [], [0], [0], LL), [[0]])


def test_mesh_matches_independent_point_to_point_dc_solutions():
    rng = np.random.default_rng(42)
    edges = [(a, b, rng.uniform(1, 100)) for a in range(11) for b in (a + 1, (a + 4) % 12)]
    lap = np.zeros((12, 12))
    for i, j, g in edges:
        lap[i, i] += g
        lap[j, j] += g
        lap[i, j] -= g
        lap[j, i] -= g

    src, dst = [10, 3, 7, 0], [2, 1, 3, 6, 0]
    expected = np.zeros((len(src), len(dst)))
    for row, a in enumerate(src):
        for col, b in enumerate(dst):
            current = np.eye(12)[a] - np.eye(12)[b]
            voltage = np.linalg.solve(lap[:-1, :-1], current[:-1])
            expected[row, col] = current[:-1] @ voltage

    np.testing.assert_allclose(solve(12, edges, src, dst, MM), expected, rtol=1e-12)


@pytest.mark.parametrize(
    "size, edges, source, destination, mode",
    [
        (0, [], [0], [1], LL),
        (2, [], [], [1], LL),
        (2, [], [0], [2], LL),
        (2, [], [-1], [1], LL),
        (2, [], [0.5], [1], LL),
        (2, [], [0], [1], "unknown"),
        (2, [(0, 2, 1)], [0], [1], LL),
        (2, [(0.1, 1, 1)], [0], [1], LL),
        (2, [(0, 1, 0)], [0], [1], LL),
        (2, [(0, 1, -1)], [0], [1], LL),
        (2, [(0, 1, np.nan)], [0], [1], LL),
        (2, [(0, 1, np.inf)], [0], [1], LL),
    ],
)
def test_invalid_inputs(size, edges, source, destination, mode):
    with pytest.raises(ValueError):
        solve(size, edges, source, destination, mode)


def test_cancellation_propagates():
    def stop():
        raise InterruptedError

    with pytest.raises(InterruptedError):
        solve(5, STAR, [0, 1], [2, 3], MM, stop)


def test_obtuse_sheet_triangle():
    # Unit sheet conductivity, vertices (0, 0), (2, 0), (1, 0.5).
    edges = [(0, 1, -0.375), (1, 2, 1), (2, 0, 1)]
    with pytest.raises(ValueError):
        solve(3, edges, [0], [1], LL)
    result = solve(3, edges, [0, 2], [1, 2], MM, fem=True)
    np.testing.assert_allclose(result, [[8, 2.5], [2.5, 0]])


def test_signed_weights_cannot_report_negative_resistance():
    with pytest.raises(ArithmeticError):
        solve(2, [(0, 1, -2)], [0], [1], LL, fem=True)


def test_tiny_pair_resistance_survives_large_common_drop():
    actual = solve(3, [(0, 1, 1), (1, 2, 1e12)], [0, 1], [2], MM)
    np.testing.assert_allclose(actual, [[1 + 1e-12], [1e-12]], rtol=1e-11, atol=0)
