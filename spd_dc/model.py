"""Reduce same-NET copper to traces, barrels, sheets and local four-terminal junctions."""

import itertools
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import cache
from math import cos, dist, hypot, isfinite, log1p, pi, radians, sin

import numpy as np
import shapely as sh
from scipy.optimize import brentq
from scipy.spatial import cKDTree
from scipy.special import ellipe, ellipk

from .junctions import replace_junctions
from .resources import ALONE, Limits
from .sheet import ADAPT_AT, copper, sheet
from .spd import attributes, number, record

ANALYSIS_MODES = {"standard": "일반 해석", "precision": "정밀 해석"}
DEFAULT_PITCH = {"standard": 0.175, "precision": 0.05}


@dataclass(frozen=True)
class Settings:
    temperature: float = 25.0
    width_um: float = 100.0
    pitch_mm: float | None = None
    analysis: str = "standard"
    adaptive: bool = True

    def __post_init__(self):
        if not isinstance(self.analysis, str) or self.analysis not in ANALYSIS_MODES:
            raise ValueError("해석 방식을 확인해 주세요.")
        if not isinstance(self.adaptive, bool):
            raise ValueError("적응형 메시 설정을 확인해 주세요.")
        if self.pitch_mm is None:
            object.__setattr__(self, "pitch_mm", DEFAULT_PITCH[self.analysis])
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


def _covered_diagonals(points, wires, check):
    """Find links already covered by the four equal-width sides of a filled rectangle."""
    covered = set()
    for k, ((i, width, metal), links) in enumerate(wires.items()):
        if k % 4096 == 0:
            check()
        if len(links) < 3:
            continue
        p = points[i][1:]
        for j, edges in links.items():
            other = wires[j, width, metal]
            if i >= j or len(other) < 3:
                continue
            q = points[j][1:]
            for u, v in itertools.combinations(links.keys() & other.keys(), 2):
                a, b = points[u][1:], points[v][1:]
                # Equal diagonals with a common midpoint identify a rectangle at any rotation.
                if (
                    abs(p[0] + q[0] - a[0] - b[0]) <= 1e-12
                    and abs(p[1] + q[1] - a[1] - b[1]) <= 1e-12
                    and abs(dist(p, q) - dist(a, b)) <= 1e-12
                    and 0 < min(dist(p, a), dist(p, b)) <= width + 1e-12
                ):
                    covered.update(edges)
                    break
    return covered


@cache
def _disc_radius(w, h):
    """Radius of the disc with the logarithmic capacity of a rectangle with half sides w and h.

    Far from the pad, the copper around both electrodes carries the same field.
    """
    a, b = 2 * max(w, h), 2 * min(w, h)

    def side(m):
        return float(ellipe(m) - (1 - m) * ellipk(m))

    m = 0.5 if a == b else brentq(lambda m: side(m) / side(1 - m) - a / b, 0.5, 1 - 1e-12, xtol=1e-15)
    return a / (4 * side(m))


def _land(pad, layer, attrs, notes):
    """Inscribed and contact radius of a pad on a layer, and its rectangle if it has one."""
    key = pad.layer(layer)
    if key is None:
        return pad.outer, pad.outer, None
    if key in pad.offsets:
        notes.add("패드 오프셋 미반영")
    if key not in pad.radii:
        notes.add("지원하지 않는 패드 형상 · 비아 반경으로 대체")
        return pad.outer, pad.outer, None
    if key not in pad.boxes:
        return pad.radii[key], pad.radii[key], None
    w, h = pad.boxes[key]
    angle = radians(number(attrs.get("absoluterotation", "0")))
    return pad.radii[key], _disc_radius(w, h), (w, h, cos(angle), sin(angle))


def build(
    board,
    data,
    net,
    options=Settings(),
    check=lambda: None,
    team=None,
    limit=None,
    progress=lambda part: None,
    *,
    log=None,
):
    """Circuit of one NET. Its copper polygons are meshed in the threads of team, within limit."""
    team, limit = team or ALONE, limit or Limits()
    offsets = board.objects.get(net)
    if not offsets:
        raise ValueError("선택한 NET에 Node 데이터가 없습니다.")
    if len(offsets) > limit.objects:
        raise ValueError(
            f"단일 NET의 도면 객체가 {limit.objects // 10_000:,}만 개를 초과합니다. 영역을 나눈 SPD가 필요합니다."
        )
    # Parts of the work up to the copper outlines, the Node records and the wiring.
    drawn, read, wired = (0.1, 0.25, 0.3) if board.shapes.get(net) else (0.0, 0.8, 1.0)
    circuit = Circuit(notes=set(board.notes))
    for kind, count in board.skipped.get(net, {}).items():
        circuit.notes.add(f"해석 제외 객체 · {kind} {count:,}개")
    pitch = options.pitch_mm / 1000
    layers = board.layers
    sigma = {key: _sigma(board, layer.attrs, options, circuit.notes) for key, layer in layers.items()}
    planes = {}
    shapes = board.shapes.get(net, {})
    if log and shapes:
        log(f"구리면 윤곽 생성 · Shape {len(shapes):,}개")
    for k, (shape, positions) in enumerate(shapes.items()):
        check()
        progress(drawn * k / len(shapes))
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
    lands = defaultdict(lambda: defaultdict(list))
    on_layer = defaultdict(list)
    touching = set()  # contact vertices on a layer with copper of this NET
    pinned, linked = set(), set()  # component pins, and ends of traces and via barrels
    discs = {}  # contact radius of a rectangular pad, by vertex
    pads, segments = defaultdict(list), defaultdict(list)  # copper bounds for junction isolation
    feed, landing = {}, {}  # half width of the widest modeled trace, and of any trace, by vertex
    terminals = board.terminals.get(net, ())

    def vertex(layer, x, y, radius=0.0, contact=True):
        key = (layer, round(x, 12), round(y, 12), contact)
        if key not in ids:
            ids[key] = len(points)
            if contact and layer in planes:
                on_layer[layer].append(len(points))
                touching.add(len(points))
            points.append((layer, x, y))
            radii.append(radius)
        i = ids[key]
        radii[i] = max(radius, radii[i])
        return i

    wires = defaultdict(dict)

    def wire(i, j, length, w1, w2, sigma_t, metal):
        _wire(circuit, i, j, length, w1, w2, sigma_t)
        if i != j:
            linked.update((i, j))
            # Match equivalent SPD units without rounding the dimensions used for resistance.
            width = round(w1, 12)
            if width == round(w2, 12):
                same = wires[i, width, metal].setdefault(j, [])
                same.append(len(circuit.edges) - 1)
                wires[j, width, metal][i] = same
            # A trace feeds copper over its own width.
            for v, half in ((i, w1 / 2), (j, w2 / 2)):
                feed[v] = max(feed.get(v, 0.0), half)

    traces, vias = [], []
    for k, pos in enumerate(offsets):
        if k % 4096 == 0:
            check()
            progress(drawn + (read - drawn) * k / len(offsets))
        line = record(data, pos)
        name = line.partition("::")[0]
        a = attributes(line)
        if name.lower().startswith("node"):
            layer = a["layer"]
            if layer not in layers:
                raise ValueError(f"적층 정보가 없는 레이어 · {layer}")
            if name in circuit.nodes:
                raise ValueError(f"중복 Node · {name}")
            contact = a.get("contact") != "0"
            pad = board.pads.get(a.get("padstack"))
            if a.get("padstack") and not pad:
                circuit.notes.add("정의되지 않은 PadStack 참조 Node")
            radius, disc, box = _land(pad, layer, a, circuit.notes) if pad else (0.0, 0.0, None)
            v = circuit.nodes[name] = vertex(layer, number(a["x"]), number(a["y"]), radius, contact)
            if name in terminals:
                pinned.add(v)
            if radius > 0 and contact:
                lands[layer][v].append((hypot(*box[:2]) if box else radius, box))
                pads[layer].append((v, radius, box))
                discs[v] = max(discs.get(v, 0.0), disc)
        elif name.lower().startswith("trace"):
            traces.append(a)
        elif name.lower().startswith("via"):
            vias.append(a)
    circuit.counts.update(traces=len(traces), vias=len(vias), nodes=len(circuit.nodes))
    progress(read)
    if log and (shapes or len(offsets) >= 4096):
        log(f"배선망 구성 · Trace {len(traces):,} · Via {len(vias):,}")
    via_default = number(board.package.get("via_conductivity_default", "5.8e7"))
    barrels = defaultdict(dict)
    via_ends = {}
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
        for layer in planes:
            z = layers[layer].z
            if min(za, zb) < z < max(za, zb) and pad.layer(layer) is not None:
                r = (z - za) / (zb - za)
                path.append((z, vertex(layer, x + r * (bx - x), y + r * (by - y), pad.outer)))
        path.sort()
        # Only a single, straight, solid barrel can terminate a local four-port plate.
        gap = abs(zb - za) - (layers[top].thickness + layers[bottom].thickness) / 2
        simple = len(path) == 2 and not pad.inner and gap > 0 and dist((x, y), (bx, by)) < 1e-12
        for end, (_, v) in enumerate(path):
            layer = points[v][0]
            key = pad.layer(layer)
            # A Regular land bounds the copper around a via, not the conducting barrel.
            reach = hypot(*pad.boxes[key]) if key in pad.boxes else pad.radii.get(key, 0.0)
            pads[layer].append((v, max(pad.outer, reach), None))
            if simple and v not in via_ends and key not in pad.offsets and key not in pad.other:
                via_ends[v] = (1 - end, pad.outer, gap, cond)
            else:
                via_ends[v] = None
        for (z1, u), (z2, v) in itertools.pairwise(path):
            circuit.edges.append((u, v, ga / _positive(z2 - z1)))
            linked.update((u, v))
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
        conductivity = _sigma(board, a, options, circuit.notes, sigma[layer])
        gs = _positive(t) * conductivity
        material = a.get("material", spec.attrs.get("material", ""))
        metal = (material.casefold(), round(t, 12), conductivity)
        length = dist(p, q)
        if i == j:
            continue
        wire_ends.update((i, j))
        if via_ends:
            segments[layer].append(((i, j), max(w, w2) / 2))
        for v, half in ((i, w / 2), (j, w2 / 2)):
            landing[v] = max(landing.get(v, 0.0), half)
        if layer not in planes or i not in touching or j not in touching:
            wire(i, j, length, w, w2, gs, metal)
            continue
        line = sh.LineString([p, q])
        area = planes[layer][0]
        if not area.intersects(line):
            wire(i, j, length, w, w2, gs, metal)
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
            wire(*endpoints, segment.length, *widths, gs, metal)
    covered = _covered_diagonals(points, wires, check)
    parent = list(range(len(points)))

    def find(v):
        while parent[v] != v:
            parent[v] = v = parent[parent[v]]
        return v

    def join(keep, v, kind):
        a, b = find(keep), find(v)
        if a != b:
            parent[b] = a
            circuit.counts[kind] += 1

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
                join(landings[k], v, "via_contacts")
    # Component pads are equipotential electrodes, including offset via landings.
    for layer, group in lands.items():
        check()
        members = [i for (key, _, _, contact), i in ids.items() if key == layer and contact]
        tree = cKDTree([points[i][1:] for i in members])
        for i, regions in group.items():
            for reach, box in regions:
                for k in tree.query_ball_point(points[i][1:], reach + 1e-12):
                    v = members[k]
                    if box:
                        w, h, co, si = box
                        dx = points[v][1] - points[i][1]
                        dy = points[v][2] - points[i][2]
                        if abs(dx * co + dy * si) > w + 1e-12 or abs(-dx * si + dy * co) > h + 1e-12:
                            continue
                    join(i, v, "pad_contacts")
    mapped = np.array([find(v) for v in range(len(points))], dtype=np.int64)
    if covered:
        circuit.counts["covered_traces"] = len(covered)
        circuit.notes.add(f"구리 중복 · 직사각형 내부 대각선 배선 {len(covered):,}개 제외")
    # Simple series routes have no vertex with a via and two incident traces.
    if sum(1 for v, d in wire_ends.items() if d >= 2 and via_ends.get(v)) >= 4:
        merged = np.flatnonzero(mapped != np.arange(len(points)))
        blocked = pinned | set(discs) | set(merged) | set(mapped[merged])
        if log:
            log("4단자 접속부 판정 및 국부 해석")
        replace_junctions(
            circuit,
            points,
            wires,
            wire_ends,
            via_ends,
            blocked,
            planes,
            layers,
            segments,
            pads,
            covered,
            options.analysis,
            check,
        )
    if covered:
        circuit.edges = [edge for index, edge in enumerate(circuit.edges) if index not in covered]
    wires.clear()
    via_ends.clear()
    segments.clear()
    pads.clear()
    if len({int(mapped[v]) for v in pinned}) < len(pinned):
        circuit.notes.add("패드가 겹친 핀을 한 전극으로 처리")
    # Copper is only meshed around contacts that can carry current.
    live = {int(mapped[v]) for v in pinned | linked}
    extent = np.maximum(radii, [max(discs.get(v, 0.0), feed.get(v, 0.0)) for v in range(len(points))])
    for v in pinned & touching:
        # A pin without a pad still feeds copper over a finite width.
        if not extent[v] and mapped[v] == v:
            extent[v] = landing.get(v) or options.width_um * 5e-7
            circuit.notes.add("패드 없는 핀 접점 · 배선 폭의 절반을 접촉 반경으로 가정")
    # A rectangular pad keeps its outline in the copper if nothing at its node is wider.
    frames = {}
    for group in lands.values():
        for v, regions in group.items():
            boxes = {box for _, box in regions if box}
            if len(boxes) == 1:
                (box,) = boxes
                if max(radii[v], feed.get(v, 0.0)) <= min(box[:2]) * (1 + 1e-9):
                    frames[v] = box
    circuit.size = base = len(points)
    progress(wired)

    def contact(v, at):
        return (*at, int(mapped[v]), extent[v], frames.get(v))

    jobs = []
    for layer, (area, gs) in planes.items():
        check()
        members = [v for v in on_layer[layer] if int(mapped[v]) in live]
        if len(members) < 2:
            continue
        xy = np.array([points[i][1:] for i in members])
        for poly in sh.get_parts(area):
            if poly.geom_type != "Polygon":
                continue
            sh.prepare(poly)
            inside = sh.intersects_xy(poly, *xy.T)
            near = np.flatnonzero(~inside)
            contacts = [contact(members[k], xy[k]) for k in np.flatnonzero(inside)]
            if near.size:
                # Intersections with an outline may round a few ulps outside it.
                nearby = sh.dwithin(poly, sh.points(xy[near]), 1e-10)
                for k in near[nearby]:
                    edge = sh.shortest_line(poly, sh.Point(xy[k])).coords[0]
                    contacts.append(contact(members[k], edge))
            if len({c[2] for c in contacts}) < 2:
                continue
            jobs.append((len(jobs) + 1, layer, poly, contacts, gs))
    meshed = [0]

    def mesh(job):
        # Every sheet numbers its free vertices from the same base, so their order does not matter.
        number, layer, poly, contacts, gs = job
        x0, y0, x1, y1 = poly.bounds
        adaptive = options.adaptive and (x1 - x0) * (y1 - y0) >= min(ADAPT_AT, limit.cells) * pitch**2
        if log:
            log(
                f"메시 시작 {number}/{len(jobs)} · {layer} · 접점 {len(contacts):,}"
                f" · {'적응형' if adaptive else '균일'}"
            )
        result = sheet(
            poly,
            contacts,
            gs,
            pitch,
            base,
            check,
            circuit.notes,
            limit.budget,
            limit.cells,
            adaptive=adaptive,
        )
        meshed[0] += 1
        if log:
            log(f"메시 완료 {number}/{len(jobs)} · {layer} · 삼각형 {result[2]:,}")
        progress(wired + (1 - wired) * meshed[0] / len(jobs))
        return *result, adaptive

    blocks = [np.asarray(circuit.edges, dtype=float).reshape(-1, 3)]
    for size, block, count, adaptive in team.map(mesh, jobs, check):
        fresh = block[:, :2] >= base
        block[:, :2][fresh] += circuit.size - base
        circuit.size += size - base
        if circuit.size > limit.vertices:
            raise ValueError("메시 정점 수 초과 · 메시 간격을 늘려 주세요.")
        blocks.append(block)
        circuit.counts["sheets"] += 1
        if adaptive:
            circuit.counts["adaptive_sheets"] += 1
        circuit.counts["triangles"] += count
    circuit.edges = np.vstack(blocks)
    if circuit.counts["pad_contacts"] or circuit.counts["via_contacts"]:
        merged = np.arange(circuit.size)
        merged[: len(mapped)] = mapped
        circuit.nodes = {name: int(merged[v]) for name, v in circuit.nodes.items()}
        circuit.edges[:, :2] = merged[circuit.edges[:, :2].astype(np.intp)]
    progress(1.0)
    return circuit
