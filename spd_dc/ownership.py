"""Identify isolated, unlabelled copper from the physical contacts on its own layer."""

import mmap
from array import array
from collections import defaultdict
from dataclasses import replace
from itertools import chain
from math import cos, radians, sin

import numpy as np
import shapely as sh

from .sheet import _outline, copper
from .spd import DEFAULT_PAD_LAYER, ContactIndex, attributes, number, record, width_um

# Ownership is a property of the drawing, independent of the requested FE mesh.
PITCH = 1e-5


def _pad(board, name, layer, x, y, angle):
    pad = board.pads.get(name)
    if not pad:
        return sh.Point(x, y), 0
    key = pad.layer(layer)
    if key in pad.boxes:
        w, h = pad.boxes[key]
        pts = np.array([[-w, -h], [w, -h], [w, h], [-w, h]])
    elif key in pad.polygons:
        pts = np.array(pad.polygons[key]).reshape(-1, 2)
    else:
        return sh.Point(x, y), max(pad.outer, pad.radii.get(key, 0.0))
    co, si = cos(angle), sin(angle)
    return sh.Polygon(pts @ [[co, si], [-si, co]] + (x, y)), 0


def _footprints(board, data, layers, unnamed, check):
    """Nodes, via lands and traces, including NETs with no named pour on this layer."""
    features = {layer: [] for layer in layers}
    layer_ids = {name: i for i, name in enumerate(board.layers)}
    net_ids = {name: i for i, name in enumerate(board.nets)}
    planes = {n: i for n, i in layer_ids.items() if n.lower().startswith("plane")}
    contacts = board.contacts
    indexing = unnamed is not None
    objects = board.objects
    if not indexing:
        # A Finish change cannot move a drill or its antipad.
        planes = {}
        unnamed = ()
        objects = contacts.objects
    columns = defaultdict(list)
    for net, offsets in chain(objects.items(), [(None, unnamed)]):
        nodes, via_nodes, wires = {}, {}, array("Q")
        relevant = array("Q")
        for k, pos in enumerate(offsets):
            if k % 32768 == 0:
                check()
            if not data[pos : pos + 32].lstrip().lower().startswith(b"node"):
                wires.append(pos)
                continue
            line = record(data, pos)
            a = attributes(line)
            layer = a.get("layer")
            if layer not in layer_ids or (layer not in layers and not planes):
                continue
            name = line.split(None, 1)[0].partition("::")[0]
            if "x" not in a or "y" not in a:
                raise ValueError(f"Node 좌표 확인 필요 · {name}")
            x, y = number(a["x"]), number(a["y"])
            if planes:
                via_nodes[name] = layer_ids[layer], x, y
            if not net or layer not in layers or a.get("contact") == "0":
                continue
            if indexing:
                relevant.append(pos)
            angle = radians(number(a.get("absoluterotation", "0")))
            nodes[name] = layer, x, y, a.get("padstack"), angle
            features[layer].append((net, *_pad(board, a.get("padstack"), layer, x, y, angle)))
        if not nodes and not via_nodes:
            continue
        spans = defaultdict(int)
        for k, pos in enumerate(wires):
            if k % 32768 == 0:
                check()
            line = record(data, pos)
            a = attributes(line)
            if line.lower().startswith("via"):
                pad = a.get("padstack", "~DefaultPadStack")
                u, v = (a.get(key, "").partition("::")[0] for key in ("uppernode", "lowernode"))
                if indexing and (u in nodes or v in nodes):
                    relevant.append(pos)
                if planes and u in via_nodes and v in via_nodes:
                    i, x, y = via_nodes[u]
                    j, bx, by = via_nodes[v]
                    if (x, y) == (bx, by):
                        # Merge adjacent segments but keep gaps between disjoint blind barrels.
                        spans[pad, x, y] |= (1 << (max(i, j) + 1)) - (1 << min(i, j))
                    elif i != j:
                        za, zb = board.layers[list(layer_ids)[i]].z, board.layers[list(layer_ids)[j]].z
                        for name, t in planes.items():
                            if min(i, j) <= t <= max(i, j):
                                f = (board.layers[name].z - za) / (zb - za)
                                spans[pad, x + f * (bx - x), y + f * (by - y)] |= 1 << t
                for key in (u, v):
                    end = nodes.get(key)
                    if end and end[3] != pad:
                        layer, x, y, _, angle = end
                        features[layer].append((net, *_pad(board, pad, layer, x, y, angle)))
            elif line.lower().startswith("trace"):
                p, q = (
                    nodes.get(a.get(key, "").partition("::")[0])
                    for key in ("startingnode", "endingnode")
                )
                if p and q and p[0] == q[0]:
                    layer = p[0]
                    try:
                        w, w2, _ = board.layers[layer].trace_widths(a, contacts.finish)
                    except ValueError:
                        continue  # build reports the width on the trace's own NET.
                    if indexing:
                        relevant.append(pos)
                        contacts.widths.update((width_um(w), width_um(w2)))
                    shape = sh.LineString([p[1:3], q[1:3]])
                    if w != w2:
                        shape = sh.union_all(
                            [
                                sh.Point(xy).buffer(r / 2, quad_segs=32)
                                for xy, r in ((p[1:3], w), (q[1:3], w2))
                            ]
                        ).convex_hull
                        w = 0
                    features[layer].append((net, shape, w / 2))
        if relevant:
            contacts.objects[net] = relevant
        for (pad, x, y), mask in spans.items():
            if pad in board.pads and board.pads[pad].anti:
                columns[pad, mask].append((x, y, net_ids.get(net, -1)))
    # Share identical drill tables between repeated planes, including in worker processes.
    cache = {}
    for name, i in planes.items():
        spec = []
        for key in columns:
            pad, mask = key
            p = board.pads[pad]
            r = p.anti.get(name, p.anti.get(DEFAULT_PAD_LAYER, 0.0) if p.layer(name) != name else 0.0)
            if r > 0 and mask & (1 << i):
                spec.append((key, r))
        if not spec:
            continue
        spec = tuple(spec)
        if spec not in cache:
            cache[spec] = np.array([(x, y, r, n) for key, r in spec for x, y, n in columns[key]])
        board.drills[name] = cache[spec]
    return features


def subtract_drills(board, net, layer, surface, analysis, check):
    """Plane antipads apply across NETs, even for unselected through vias."""
    drills = board.drills[layer]
    x, y, r, other = drills.T
    x0, y0, x1, y1 = surface.bounds
    index = next((i for i, n in enumerate(board.nets) if n == net), -2)
    use = (other != index) & (x + r >= x0) & (x - r <= x1) & (y + r >= y0) & (y - r <= y1)
    if not use.any():
        return surface
    check()
    holes = sh.buffer(sh.points(x[use], y[use]), r[use], quad_segs=8 if analysis == "precision" else 6)
    union = sh.disjoint_subset_union_all if sh.geos_version >= (3, 12) else sh.union_all
    mask = union(holes)
    check()
    result = sh.set_precision(surface.difference(mask), 1e-10)
    sh.prepare(result)
    return result


def _assign(board, layer, section, parts, features, check):
    owners = defaultdict(set)
    bridges = defaultdict(list)
    sh.prepare(parts)
    # Query discs and tracks against boundary segments as well as their centre lines.
    rings, parent = sh.get_rings(parts, return_index=True)
    xy, ring = sh.get_coordinates(rings, return_index=True)
    starts = np.flatnonzero(ring[1:] == ring[:-1])
    edges = sh.STRtree(sh.linestrings(np.stack((xy[starts], xy[starts + 1]), axis=1)))
    piece = parent[ring[starts]]
    for off in range(0, len(features), 20000):
        check()
        group = features[off : off + 20000]
        _, geometry, radius = zip(*group, strict=True)
        geoms = sh.set_precision(geometry, 1e-10)
        i, j = sh.STRtree(geoms).query(parts, predicate="intersects")
        r = np.asarray(radius)
        wide = np.flatnonzero(r > 0)
        a, b = edges.query(geoms[wide], predicate="dwithin", distance=r[wide] + 1e-12)
        for island, feature in set(zip(piece[b], wide[a], strict=True)) - set(zip(i, j, strict=True)):
            owners[island].add(group[feature][0])
            bridges[island].append(geoms[feature].buffer(r[feature], quad_segs=32))
        for island, feature in zip(i, j, strict=True):
            owners[island].add(group[feature][0])
            # Include the land when just its rim touches the pour, not its centre.
            if (
                r[feature] == 0
                and geoms[feature].area
                and not parts[island].covers(geoms[feature].centroid)
            ):
                bridges[island].append(geoms[feature])
    attached = defaultdict(list)
    conflicts = 0
    for i, names in owners.items():
        if len(names) > 1:
            conflicts += 1
            pt = parts[i].representative_point()
            reason = (
                f"미지정 도체가 여러 NET에 접촉 · {layer} · X {pt.x * 1e3:g} Y {pt.y * 1e3:g} mm"
                f" · {', '.join(sorted(names)[:5])}"
            )
            for net in names:
                board.conflicts.setdefault(net, reason)
        else:
            (net,) = names
            attached[net].extend([parts[i], *bridges[i]])
    for net, pieces in attached.items():
        board.shapes.setdefault(net, {}).setdefault(section, array("Q"))
        board.islands.setdefault(net, {})[section] = sh.union_all(pieces)
    board.notes.append(
        f"{layer} 미지정 도체 · 단일 NET {len(owners) - conflicts:,}개"
        f" · 미접촉 {len(parts) - len(owners):,}개 제외 · 복수 NET {conflicts:,}개"
    )


def _common(board, data, section, offsets, check):
    """In a mixed film only pass the relevant later cuts to each named pour."""
    cuts = array("Q")
    voids = []
    for k, pos in enumerate(offsets):
        if k % 512 == 0:
            check()
        line = record(data, pos)
        if line.split(None, 1)[0].endswith("-"):
            cuts.append(pos)
            voids.append(_outline(line, PITCH))
    if not cuts:
        return
    tree = sh.STRtree(voids)
    for shapes in board.shapes.values():
        if section not in shapes:
            continue
        hits = set()
        for k, pos in enumerate(shapes[section]):
            if k % 512 == 0:
                check()
            if pos > cuts[-1]:
                break
            line = record(data, pos)
            if not line.split(None, 1)[0].endswith("-"):
                hits.update(cuts[j] for j in tree.query(_outline(line, PITCH)) if cuts[j] > pos)
        if hits:
            shapes[section] = array("Q", sorted([*shapes[section], *hits]))


def with_finish(board, finish, check, progress):
    """Recheck all NETs together, preserving the original drawing for later runs."""
    source = board.contacts
    finish = {w: v for w, v in finish.items() if w in source.widths}
    if finish == source.finish:
        return board
    view = replace(
        board,
        shapes={net: shapes.copy() for net, shapes in source.shapes.items()},
        notes=source.notes.copy(),
        islands={},
        conflicts={},
        contacts=replace(source, finish=finish),
    )

    def update(percent, stage):
        check()
        progress(0, "Finish 선폭 · 미지정 도체 접촉 확인")

    resolve(view, source.sections, None, update)
    return view


def resolve(board, sections, unnamed, progress):
    by_layer = defaultdict(list)
    for section in sections:
        layer = board.patches.get(section, (section,))[0]
        if layer in board.layers:
            by_layer[layer].append(section)
        else:
            board.notes.append(f"도체층 미확인 미지정 도형 제외 · {section}")
    with (
        board.path.open("rb") as stream,
        mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data,
    ):

        def check():
            progress(percent, stage)

        percent, stage = 91, "구리면 접촉 및 비아 안티패드 확인"
        if by_layer and board.contacts is None:
            # Common cuts depend on film order, not trace widths. Keep only the offset tables.
            known = {key: sections[key] for keys in by_layer.values() for key in keys}
            for key, offsets in known.items():
                _common(board, data, key, offsets, check)
            board.contacts = ContactIndex(
                known, {net: shapes.copy() for net, shapes in board.shapes.items()}, board.notes.copy()
            )
        features = _footprints(board, data, by_layer, unnamed, check)
        for k, (layer, keys) in enumerate(by_layer.items()):
            percent, stage = 95 + 4 * k / len(by_layer), f"미지정 도체 접촉 확인 · {layer}"
            check()
            films = [copper(data, sections[key], PITCH, check) for key in keys]
            parts = sh.get_parts(films[0] if len(films) == 1 else sh.union_all(films))
            for net, shapes in board.shapes.items():
                for section, offsets in shapes.items():
                    if board.patches.get(section, (section,))[0] == layer:
                        g = copper(data, offsets, PITCH, check)
                        features[layer].extend((net, p, -1) for p in sh.get_parts(g))
            _assign(board, layer, keys[0], parts[sh.area(parts) > 0], features.pop(layer), check)
