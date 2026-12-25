"""Reduce same-NET copper to 1-D traces/barrels and 2-D conducting sheets."""

import itertools
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from math import cos, dist, isfinite, log1p, pi, radians, sin

import numpy as np
import shapely as sh
from scipy.spatial import cKDTree

from .sheet import copper, sheet
from .spd import attributes, number, record


@dataclass(frozen=True)
class Settings:
    temperature: float = 25.0
    width_um: float = 100.0
    pitch_mm: float = 0.35

    def __post_init__(self):
        if not (
            -273.15 < self.temperature < 2000 and 0 < self.width_um < 1e6 and 0 < self.pitch_mm < 1000
        ):
            raise ValueError("온도, 배선 폭, 메시 간격을 확인해 주세요.")


@dataclass
class Circuit:
    nodes: dict = field(default_factory=dict)
    edges: list = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    notes: set = field(default_factory=set)
    size: int = 0


def _positive(value):
    if value <= 0 or not isfinite(value):
        raise ValueError("도체 치수와 전도도는 양수여야 합니다.")
    return value


def _sigma(board, attrs, options, notes, default=5.8e7):
    if "conductivity" in attrs:
        return _positive(number(attrs["conductivity"]))
    name = attrs.get("material", "")
    table = board.metals.get(name.casefold())
    if not table:
        if name:
            notes.add(f"{name} 물성 없음 · 기본 전도도 사용")
        return _positive(default)
    if not table[0][0] <= options.temperature <= table[-1][0]:
        notes.add(f"{name} 온도표 범위 밖 · 끝값 사용")
    t, s = zip(*table, strict=False)
    return _positive(float(np.interp(options.temperature, t, s)))


def _endpoint(a, key, net):
    raw, _, other = a[key].partition("::")
    if other and other != net:
        raise ValueError(f"다른 NET의 Node 참조 · {raw}")
    return raw


def _wire(circuit, i, j, length, w1, w2, sigma_t):
    if i == j:
        return
    _positive(w1)
    _positive(w2)
    # Integrate 1/width along a linear taper.
    width = w1 if w1 == w2 else (w2 - w1) / log1p((w2 - w1) / w1)
    circuit.edges.append((i, j, sigma_t * width / _positive(length)))


def build(board, data, net, options=Settings(), check=lambda: None):
    offsets = board.objects.get(net)
    if not offsets:
        raise ValueError("선택한 NET에 Node 데이터가 없습니다.")
    if len(offsets) > 800_000:
        raise ValueError("단일 NET의 도면 객체가 80만 개를 초과합니다. 영역을 나눈 SPD가 필요합니다.")
    circuit = Circuit(notes=set(board.notes))
    pitch = options.pitch_mm / 1000
    layers = board.layers
    sigma = {key: _sigma(board, layer.attrs, options, circuit.notes) for key, layer in layers.items()}
    planes = {}
    for shape, positions in board.shapes.get(net, {}).items():
        check()
        if shape in board.ambiguous:
            raise ValueError(f"여러 NET에 걸쳐 소속이 모호한 Shape · {shape}")
        if shape not in board.patches:
            if shape not in layers:
                raise ValueError(f"레이어에 대응하지 않는 Shape · {shape}")
            layer, attrs = shape, {}
        else:
            layer, attrs = board.patches[shape]
        surface = copper(data, positions, pitch, check)
        if surface.is_empty:
            continue
        thickness = number(attrs["thickness"]) if "thickness" in attrs else layers[layer].thickness
        gs = _positive(thickness) * _sigma(board, attrs, options, circuit.notes, sigma[layer])
        if layer in planes:
            old, old_gs = planes[layer]
            if gs != old_gs:
                raise ValueError(f"겹친 Patch의 물성이 다릅니다 · {layer}")
            surface = surface.union(old)
            sh.prepare(surface)
        planes[layer] = (surface, gs)
    points, radii, ids = [], [], {}
    pads = defaultdict(dict)
    boxes = {}
    on_layer = defaultdict(list)

    def vertex(layer, x, y, radius=0.0, contact=True):
        key = (layer, round(x, 12), round(y, 12), contact)
        if key not in ids:
            ids[key] = len(points)
            if contact and layer in planes:
                on_layer[layer].append(len(points))
            points.append((layer, x, y))
            radii.append(radius)
        i = ids[key]
        radii[i] = max(radius, radii[i])
        return i

    traces, vias = [], []
    for k, pos in enumerate(offsets):
        if k % 4096 == 0:
            check()
        line = record(data, pos)
        name = line.partition("::")[0]
        a = attributes(line)
        if name.lower().startswith("node"):
            layer = a["layer"]
            if layer not in layers:
                raise ValueError(f"적층 정보가 없는 레이어 · {layer}")
            if name in circuit.nodes:
                raise ValueError(f"중복 Node · {name}")
            pad = board.pads.get(a.get("padstack"))
            radius = pad.radii.get(layer, pad.outer) if pad else 0.0
            circuit.nodes[name] = vertex(
                layer, number(a["x"]), number(a["y"]), radius, a.get("contact") != "0"
            )
            if radius > 0 and a.get("contact") != "0":
                v = circuit.nodes[name]
                pads[layer][v] = radius
                if layer in pad.boxes:
                    w, h = pad.boxes[layer]
                    angle = radians(number(a.get("absoluterotation", "0")))
                    boxes[v] = w, h, cos(angle), sin(angle)
                    pads[layer][v] = (w * w + h * h) ** 0.5
        elif name.lower().startswith("trace"):
            traces.append(a)
        elif name.lower().startswith("via"):
            vias.append(a)
    circuit.counts.update(traces=len(traces), vias=len(vias), nodes=len(circuit.nodes))
    via_default = number(board.package.get("via_conductivity_default", "5.8e7"))
    barrels = defaultdict(dict)
    for k, a in enumerate(vias):
        if k % 4096 == 0:
            check()
        i, j = (circuit.nodes[_endpoint(a, key, net)] for key in ("uppernode", "lowernode"))
        top, x, y = points[i]
        bottom, bx, by = points[j]
        pad_name = a.get("padstack", "~DefaultPadStack")
        pad = board.pads.get(pad_name)
        if not pad or not 0 <= pad.inner < pad.outer or "backdrilledfrom" in a:
            raise ValueError(f"비아 반경 또는 백드릴 확인 필요 · {pad_name}")
        cond = _sigma(board, pad.attrs, options, circuit.notes, via_default)
        cond = _sigma(board, a, options, circuit.notes, cond)
        ga = cond * pi * (pad.outer**2 - pad.inner**2)
        if pad.inner and "innermaterial" in pad.attrs:
            inner = pad.attrs["innermaterial"]
            if inner.casefold() in board.metals:
                ga += _sigma(board, {"material": inner}, options, circuit.notes) * pi * pad.inner**2
        for v in (i, j):
            radii[v] = max(radii[v], pad.outer)
            barrels[points[v][0]][v] = radii[v]
        za, zb = layers[top].z, layers[bottom].z
        path = [(za, i), (zb, j)]
        for layer in planes.keys() & pad.radii.keys():
            z = layers[layer].z
            if min(za, zb) < z < max(za, zb):
                r = (z - za) / (zb - za)
                path.append((z, vertex(layer, x + r * (bx - x), y + r * (by - y), pad.outer)))
        path.sort()
        for (z1, u), (z2, v) in itertools.pairwise(path):
            circuit.edges.append((u, v, ga / _positive(z2 - z1)))
    active_contacts = {layer: set(members) for layer, members in on_layer.items()}
    wire_ends = Counter()
    for k, a in enumerate(traces):
        if k % 4096 == 0:
            check()
        i, j = (circuit.nodes[_endpoint(a, key, net)] for key in ("startingnode", "endingnode"))
        layer, *p = points[i]
        end, *q = points[j]
        if layer != end:
            raise ValueError("레이어가 다른 Trace 양 끝점")
        spec = layers[layer]
        raw = a.get("width", spec.attrs.get("width"))
        if raw is None:
            circuit.counts["default_width"] += 1
        w = _positive(number(raw) if raw else options.width_um * 1e-6)
        w2 = _positive(number(a["endingwidth"])) if "endingwidth" in a else w
        t = number(a["thickness"]) if "thickness" in a else spec.thickness
        gs = _positive(t) * _sigma(board, a, options, circuit.notes, sigma[layer])
        length = dist(p, q)
        if i == j:
            continue
        wire_ends.update((i, j))
        if layer not in planes or i not in active_contacts[layer] or j not in active_contacts[layer]:
            _wire(circuit, i, j, length, w, w2, gs)
            continue
        line = sh.LineString([p, q])
        area = planes[layer][0]
        if not area.intersects(line):
            _wire(circuit, i, j, length, w, w2, gs)
            continue
        # Only model centerline segments outside copper, so a plane isn't counted twice.
        for segment in sh.get_parts(line.difference(area)):
            if segment.length < 1e-12:
                continue
            endpoints = []
            widths = []
            for coord in (segment.coords[0], segment.coords[-1]):
                width = w + (w2 - w) * dist(p, coord) / length
                endpoints.append(vertex(layer, *coord, width / 2))
                widths.append(width)
            _wire(circuit, *endpoints, segment.length, *widths, gs)
    circuit.size = len(points)
    for layer, (area, gs) in planes.items():
        check()
        members = on_layer[layer]
        if len(members) < 2:
            continue
        xy = np.array([points[i][1:] for i in members])
        for poly in sh.get_parts(area):
            if poly.geom_type != "Polygon":
                continue
            sh.prepare(poly)
            inside = sh.intersects_xy(poly, *xy.T)
            near = np.flatnonzero(~inside)
            contacts = [(*xy[k], members[k], radii[members[k]]) for k in np.flatnonzero(inside)]
            if near.size:
                # Intersections with an outline may round a few ulps outside it.
                nearby = sh.dwithin(poly, sh.points(xy[near]), 1e-10)
                for k in near[nearby]:
                    edge = sh.shortest_line(poly, sh.Point(xy[k])).coords[0]
                    contacts.append((*edge, members[k], radii[members[k]]))
            if len(contacts) < 2:
                continue
            if circuit.size > 500_000:
                raise ValueError("메시 정점 수 초과 · 메시 간격을 늘려 주세요.")
            circuit.size, block, count = sheet(poly, contacts, gs, pitch, circuit.size, check)
            circuit.edges.extend(block)
            circuit.counts["sheets"] += 1
            circuit.counts["triangles"] += count
    mapped = np.arange(circuit.size)
    # Some traces have a distinct endpoint inside the conducting via barrel.
    dangling = defaultdict(list)
    for v, degree in wire_ends.items():
        if degree == 1 and not radii[v]:
            dangling[points[v][0]].append(v)
    for layer, ends in dangling.items():
        if not barrels[layer]:
            continue
        landings = list(barrels[layer])
        tree = cKDTree([points[i][1:] for i in landings])
        for v in ends:
            distance, k = tree.query(points[v][1:])
            if distance < barrels[layer][landings[k]]:
                mapped[v] = landings[k]
                circuit.counts["via_contacts"] += 1
    # Component pads are equipotential electrodes, including offset via landings.
    if pads:
        for layer, lands in pads.items():
            members = [i for (key, _, _, contact), i in ids.items() if key == layer and contact]
            tree = cKDTree([points[i][1:] for i in members])
            for i, r in lands.items():
                for k in tree.query_ball_point(points[i][1:], r + 1e-12):
                    v = members[k]
                    if i in boxes:
                        w, h, co, si = boxes[i]
                        dx = points[v][1] - points[i][1]
                        dy = points[v][2] - points[i][2]
                        if abs(dx * co + dy * si) > w + 1e-12 or abs(-dx * si + dy * co) > h + 1e-12:
                            continue
                    if v != i:
                        if v in lands or mapped[v] in lands:
                            raise ValueError("서로 다른 패드의 접촉 영역이 겹칩니다.")
                        mapped[v] = i
                        circuit.counts["pad_contacts"] += 1
    if circuit.counts["pad_contacts"] or circuit.counts["via_contacts"]:
        mapped = mapped[mapped]
        circuit.nodes = {name: int(mapped[v]) for name, v in circuit.nodes.items()}
        if circuit.edges:
            values = np.asarray(circuit.edges, dtype=float)
            values[:, :2] = mapped[values[:, :2].astype(int)]
            circuit.edges = values
    return circuit
