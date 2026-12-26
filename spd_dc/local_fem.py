"""Four-terminal DC model of a filled trace junction with a solid via at each corner."""

from functools import lru_cache
from math import hypot, isfinite, pi, sin, sqrt
from numbers import Real

import numpy as np
import shapely as sh
from scipy.sparse import coo_array, diags, kron
from scipy.spatial import Delaunay, QhullError

from .network import superlu

RINGS = 8
NZ = 5  # slices across the metal thickness in the prism model
ANGLE = 2 * pi / (4 * RINGS)
DISC = sqrt(ANGLE / sin(ANGLE))  # polygon radius giving the same area as a circular via
HALO = DISC + 1 / RINGS  # one more row of seeds outside the via
PAIRS = np.triu_indices(4, 1)


def _forms(points, faces):
    """Linear triangular stiffness and mass matrices for a sheet or a via cross-section."""
    a, b, c = points[faces].transpose(1, 0, 2)
    u, v = b - a, c - a
    area = 0.5 * abs(u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0])
    gradients = np.stack((b - c, c - a, a - b), axis=1)
    row = np.repeat(faces, 3, axis=1).ravel()
    col = np.tile(faces, (1, 3)).ravel()

    def matrix(entries):
        return coo_array((entries.ravel(), (row, col)), shape=(len(points),) * 2).tocsc()

    area = area[:, None, None]
    k = matrix((gradients @ gradients.transpose(0, 2, 1)) / (4 * area))
    m = matrix(area * (np.eye(3) + 1) / 12)
    return k, m


def _mesh(corners, width, radii):
    # The caller verifies that the traces fill the hull. Add their rounded outer edges.
    plate = sh.MultiPoint(corners).convex_hull.buffer(width / 2, quad_segs=2 * RINGS)
    step = width / (2 * RINGS)
    x0, y0, x1, y1 = plate.bounds
    nx, ny = int((x1 - x0) / step), int((y1 - y0) / step)
    axes = np.arange(-nx, nx + 1) * step, np.arange(-ny, ny + 1) * step
    grid = np.array(np.meshgrid(*axes)).reshape(2, -1).T + plate.centroid.coords[0]
    grid = grid[sh.contains_xy(plate.buffer(-0.43 * step), *grid.T)]
    distance = np.linalg.norm(grid[:, None] - corners, axis=2)
    outside = np.all(distance > 1.2 * radii + 0.5 * step, axis=1)
    groups = [grid[outside], np.asarray(plate.segmentize(step).exterior.coords)[:-1], corners]
    for center, radius in zip(corners, radii, strict=True):
        for j in range(1, RINGS + 1):
            angles = np.arange(4 * j) * 2 * pi / (4 * j)
            xy = np.column_stack((np.cos(angles), np.sin(angles)))
            groups.append(center + DISC * radius * j / RINGS * xy)
        angles = (np.arange(4 * RINGS) + 0.5) * ANGLE
        groups.append(center + HALO * radius * np.column_stack((np.cos(angles), np.sin(angles))))
    points = np.unique(np.vstack(groups).round(8), axis=0)
    faces = Delaunay(points).simplices
    a, b, c = points[faces].transpose(1, 0, 2)
    u, v = b - a, c - a
    area2 = abs(u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0])
    # Qhull can emit zero-area triangles along the straight sides.
    faces = faces[area2 > 2e-10 * width**2]
    k, m = _forms(points, faces)
    if abs(m.sum() / plate.area - 1) > 1e-7:
        raise ArithmeticError("Local copper mesh area mismatch")
    contacts = []
    for center, radius in zip(corners, radii, strict=True):
        inside = np.linalg.norm(points - center, axis=1) <= DISC * radius + width * 1e-8
        ids, local = np.unique(faces[inside[faces].all(axis=1)], return_inverse=True)
        kv, mv = _forms(points[ids], local.reshape(-1, 3))
        if abs(mv.sum() / (pi * radius**2) - 1) > 1e-6:
            raise ArithmeticError("Local via mesh area mismatch")
        contacts.append((ids, kv, mv))
    return k, m, contacts


def _sheet(k, contacts, conductance, impedance):
    # Robin contact to each via midplane. Integrate over the entire via cross-section.
    matrix = k * conductance
    rhs = np.zeros((k.shape[0], 4))
    for i, (ids, _, mass) in enumerate(contacts):
        local = mass.tocoo() / impedance[i]
        matrix += coo_array((local.data, (ids[local.row], ids[local.col])), shape=k.shape)
        rhs[ids, i] = np.asarray(local.sum(axis=1)).ravel()
    return np.diag(rhs.sum(axis=0)) - rhs.T @ superlu(matrix).solve(rhs)


def _prisms(k, m, length, slices):
    """Tensor product of triangular elements with linear elements along z."""
    dz = length / slices
    ends = np.full(slices + 1, 2.0)
    ends[[0, -1]] = 1
    side = np.ones(slices)
    mass = diags([2 * ends, side, side], [0, 1, -1]) * (dz / 6)
    stiffness = diags([ends, -side, -side], [0, 1, -1]) / dz
    return kron(mass, k, format="csc") + kron(stiffness, m, format="csc")


def _volume(k, m, contacts, thickness, gaps, metal, via, slices):
    # Number the four equipotential far faces first. All other nodes are eliminated locally.
    parts = []

    def attach(matrix, indices):
        block = matrix.tocoo()
        parts.append((block.data, indices[block.row], indices[block.col]))

    n = k.shape[0]
    end = 4 + (NZ + 1) * n
    attach(_prisms(k, m, thickness, NZ) * metal, np.arange(4, end))
    for i, (ids, kv, mv) in enumerate(contacts):
        face = 4 + ids + (0 if i < 2 else NZ * n)
        internal = np.arange(end, end + (slices - 1) * len(ids))
        end += len(internal)
        attach(
            _prisms(kv, mv, gaps[i], slices) * via[i],
            np.concatenate((face, internal, np.full(len(ids), i))),
        )
    data, row, col = (np.concatenate(chunk) for chunk in zip(*parts, strict=True))
    matrix = coo_array((data, (row, col)), shape=(end, end)).tocsc()
    rhs = matrix[4:, :4].toarray()
    return matrix[:4, :4].toarray() - rhs.T @ superlu(matrix[4:, 4:]).solve(rhs)


def _deembed(y, series):
    """Remove axial via resistance already included by the centre-to-centre network."""
    scale = np.max(abs(y))
    if (
        not np.isfinite(scale)
        or scale <= 0
        or np.max(abs(y - y.T)) > 1e-8 * scale
        or np.max(abs(y.sum(axis=1))) > 1e-8 * scale
    ):
        raise ArithmeticError("Non-conservative local response")
    # Ground port 3. Its current is the negative sum of the other three currents, so
    # its lead contributes to every entry of the port impedance matrix.
    grounded = ((y + y.T) / 2)[:3, :3]
    z = np.linalg.inv(grounded) - np.diag(series[:3]) - series[3]
    eigenvalues = np.linalg.eigvalsh(z)
    if eigenvalues[0] <= 1e-11 * eigenvalues[-1]:
        raise ArithmeticError("Non-passive or disconnected local junction")
    lift = np.vstack((np.eye(3), -np.ones(3)))
    response = lift @ np.linalg.inv(z) @ lift.T
    weights = -((response + response.T) / 2)[PAIRS]
    if not np.all(np.isfinite(weights) & (weights > 0)):
        raise ArithmeticError("Invalid local branch conductance")
    return tuple(map(float, weights))


@lru_cache(maxsize=128)
def admittance(analysis, dimensions):
    """Six conductances in S for pairs 01, 02, 03, 12, 13, 23 of one filled junction.

    Ports 0–1 are on top, 2–3 on the bottom, in the same transverse order. Dimensions
    are separation, top and bottom pitches, width, top and bottom radii, thickness,
    top and bottom gaps (µm), then top via, bottom via and sheet conductivities (MS/m).
    Only successful six-value results are cached. Check cancellation between cells.
    """
    if analysis not in ("standard", "precision"):
        raise ValueError("Unknown local analysis")
    if not isinstance(dimensions, tuple) or len(dimensions) != 12:
        raise ValueError("Expected twelve local dimensions and material properties")
    if not all(isinstance(x, Real) and isfinite(x) and x > 0 for x in dimensions):
        raise ValueError("Expected positive finite local dimensions")
    sep, a, b, width, ri, ro, t, hi, ho, si, so, metal = map(float, dimensions)
    # Bound the seed grid and prism count before allocating. The halo must fit on the
    # sheet and each disc needs its own conforming boundary.
    if (
        not 1e-6 < width < 1e10  # coordinates are rounded to 1e-8 µm before triangulation
        or max(sep, a, b) > 4 * width
        or (1 + sep / width) * (1 + max(a, b) / width) > 10
        or max(hi / ri, ho / ro) > 3
        or 2 * HALO * max(ri, ro) > width
        or HALO * (ri + ro) >= hypot(sep, (a - b) / 2)
        or 2 * HALO * ri >= a
        or 2 * HALO * ro >= b
    ):
        raise ValueError("Unsupported local aspect ratio or via clearance")
    corners = np.array([[0, -a / 2], [0, a / 2], [sep, -b / 2], [sep, b / 2]])
    radii, gaps, via = np.repeat([[ri, ro], [hi, ho], [si, so]], 2, axis=1)
    try:
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            k, m, contacts = _mesh(corners, width, radii)
            if analysis == "standard":
                impedance = (gaps + t) / (2 * via)
                raw = _sheet(k, contacts, t * metal, impedance)
            else:
                slices = max(NZ, round(RINGS * max(hi / ri, ho / ro)))
                impedance = (gaps + t / 2) / via
                raw = _volume(k, m, contacts, t, gaps, metal, via, slices)
            area = np.array([mass.sum() for _, _, mass in contacts])
            return _deembed(raw, impedance / area)
    except (QhullError, sh.errors.GEOSException, np.linalg.LinAlgError) as exc:
        raise ArithmeticError("Local junction meshing or reduction failed") from exc
