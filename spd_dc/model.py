"""Reduce same-NET copper to traces, barrels, sheets and local four-terminal junctions."""

import heapq
import itertools
import threading
import time
from array import array
from collections import Counter, defaultdict
from dataclasses import KW_ONLY, dataclass, field, replace
from functools import cache
from math import cos, dist, gcd, hypot, inf, isfinite, log1p, pi, radians, sin, sqrt

import numpy as np
import shapely as sh
from scipy.optimize import brentq
from scipy.sparse import csr_array
from scipy.spatial import cKDTree
from scipy.special import ellipe, ellipk

from . import impedance, large, tiles
from .junctions import replace_junctions
from .resources import ALONE, GIB, Limits, memory
from .route import lengths
from .sheet import ADAPT_AT, copper, sheet
from .spd import attributes, number, record

ANALYSIS_MODES = {"standard": "일반 해석", "precision": "정밀 해석"}
DEFAULT_PITCH = {"standard": 0.175, "precision": 0.05}
# How far the corners of four traces may be from a filled rectangle: the smaller of a share of the
# drawn width and a length in metres, which is what rounding to a micrometre moves them by. The
# diagonals that are drawn over a slit that narrow close it, so there is one piece of copper.
# It is never less than a thousandth of the drawn width, which is more for traces wider than 3 mm.
SNAP = 0.05
GRID = 3e-6
FINE = 1e-3
# Corners that are not rounded are no further off than this, which is all that 0.5.0 allowed.
EXACT = 1e-12
# What coordinates are whole numbers of: a picometre, or a ten-millionth of a mil.
UNITS = (EXACT, 2.54 * EXACT)
# What they are written in, up to a power of ten: metres or mils.
WRITTEN = (1.0, 2.54e-5)
# The fewest digits that a number is written with: what C prints where it is not told how many.
DIGITS = 6
# The steps that a drawing may be kept to before it is written, or to so many of one of them:
# powers of ten of a metre and of a mil.
LATTICES = sorted((unit * 10.0**-k for unit in (1.0, 2.54) for k in range(4, 12)), reverse=True)


@dataclass(frozen=True)
class Settings:
    temperature: float = 25.0
    _: KW_ONLY  # A former positional width must never become a mesh pitch.
    pitch_mm: float | None = None
    analysis: str = "standard"
    adaptive: bool = True
    finish_um: tuple[tuple[float, float], ...] = ()
    angles_deg: tuple[tuple[str, float], ...] = ()

    def __post_init__(self):
        if not isinstance(self.analysis, str) or self.analysis not in ANALYSIS_MODES:
            raise ValueError("해석 방식을 확인해 주세요.")
        if not isinstance(self.adaptive, bool):
            raise ValueError("적응형 메시 설정을 확인해 주세요.")
        if self.pitch_mm is None:
            object.__setattr__(self, "pitch_mm", DEFAULT_PITCH[self.analysis])
        if not (-273.15 < self.temperature < 2000 and 0 < self.pitch_mm < 1000):
            raise ValueError("온도와 메시 간격을 확인해 주세요.")
        seen = set()
        for drawn, actual in self.finish_um:
            if any(type(w) not in (int, float) or not isfinite(w) or w <= 0 for w in (drawn, actual)):
                raise ValueError("선폭은 0보다 큰 숫자로 입력해 주세요.")
            if drawn in seen:
                raise ValueError("도면 선폭이 중복되었습니다.")
            seen.add(drawn)
        for name, angle in self.angles_deg:
            if (
                not isinstance(name, str)
                or not name
                or type(angle) not in (float, int)
                or not 0 < angle < 180
            ):
                raise ValueError("배선 단면 각도는 0°보다 크고 180°보다 작아야 합니다.")
        if len(dict(self.angles_deg)) != len(self.angles_deg):
            raise ValueError("같은 층의 배선 단면 각도가 중복되었습니다.")

    @property
    def finish(self):
        """Drawn µm to physical metres. Standard analysis always uses the drawing."""
        if self.analysis != "precision":
            return {}
        return {drawn: actual * 1e-6 for drawn, actual in self.finish_um}

    @property
    def angles(self):
        return dict(self.angles_deg) if self.analysis == "precision" else {}

    def trace_layers(self, board):
        """The stackup for this analysis, leaving the drawing and its angles intact."""
        angles = self.angles
        if not angles:
            return board.layers
        layers = board.layers.copy()
        for name, angle in angles.items():
            if name not in layers:
                raise ValueError(f"배선 단면 각도를 지정한 층이 없습니다 · {name}")
            layers[name] = replace(layers[name], trace_angle=angle)
        return layers


@dataclass
class Circuit:
    nodes: dict = field(default_factory=dict)
    edges: list = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    notes: set = field(default_factory=set)
    size: int = 0
    graph: csr_array | None = None
    weak: tuple | np.ndarray = ()  # devices that large.bridges kept out of graph
    length: list | None = None  # route.lengths of the terminals of route, where build was given one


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


def _whole(lengths, unit):
    """These lengths as numbers of a unit, or None where one of them is not a whole number of it."""
    counts = []
    for length in lengths:
        count = round(length / unit)
        if abs(length / unit - count) > 1e-2:
            return None
        counts.append(count)
    return counts


def _figures(length, unit):
    """How many digits a length shows when it is written in a unit, and the power of ten of the first."""
    figures, power = ("%.13e" % (length / unit)).split("e")
    return len(figures.rstrip("0")) - 1, int(power)


def _step(spots):
    """The step that these coordinates were rounded to, or more: 0.0 where they keep to none.

    Written with so many decimals, they lie whole steps apart. Written with so many digits, the
    larger ones are rounded by more: the largest by the place of its last digit, if it has as many
    digits as the one that shows the most, and none is taken to have fewer than six. A drawing
    that was kept to a coarser step of its own before it was written is off by that step as well:
    by so many of a power of ten of a metre or of a mil.
    """
    (x0, y0), step = spots[0], 0.0
    places = [abs(place) for spot in spots for place in spot]
    for unit in UNITS:
        if counts := _whole((v - first for x, y in spots for v, first in ((x, x0), (y, y0))), unit):
            step = max(step, gcd(*counts) * unit)
    if largest := max(places):
        # The largest numbers show the most digits, whichever way they were written.
        top = [place for place in sorted(places)[-256:] if place]
        for unit in WRITTEN:
            most = max(DIGITS, *(_figures(place, unit)[0] for place in top))
            step = max(step, 10.0 ** (_figures(largest, unit)[1] + 1 - most) * unit)
    if step < EXACT:
        return 0.0
    for lattice in LATTICES:
        # A step that is not twice the one that was read says nothing: nearly all numbers pass.
        if lattice < 2 * step:
            break
        # What was written is within half of its own step of where the drawing had it.
        near = step / 2 + 1e-2 * EXACT
        if all(abs(place - round(place / lattice) * lattice) <= near for place in places):
            # The step of the drawing may be so many of these: 0.025 mil is 25 thousandths.
            return step + lattice * (gcd(*(round(place / lattice) for place in places)) or 1)
    return step


def _covered_diagonals(points, wires, slopes, check):
    """Find links already covered by the four equal-width sides of a filled rectangle."""
    found, slacks, work = {}, {}, 0

    def pace(done):
        """Ask whether to go on, once in so much work of whatever kind."""
        nonlocal work
        work += done
        if work >= 65536:
            work = 0
            check()

    check()
    for (i, width, metal), links in wires.items():
        pace(16)
        if len(links) < 3:
            continue
        layer, *p = points[i]
        # Copper fills what was drawn: the wide face, where sloped walls make the wire narrower.
        reach = width + metal[1] * slopes.get(layer, 0.0)
        # The corners of a turned rectangle are rounded to the resolution of the drawing.
        slack = max(min(SNAP * reach, GRID), FINE * reach)
        for j in links:
            other = wires[j, width, metal]
            if i >= j or len(other) < 3:
                continue
            q = points[j][1:]
            shared = links.keys() & other.keys()
            pace(len(shared) ** 2)
            for u, v in itertools.combinations(shared, 2):
                a, b = points[u][1:], points[v][1:]
                # Equal diagonals with a common midpoint identify a rectangle at any rotation.
                if (
                    (dx := abs(p[0] + q[0] - a[0] - b[0])) <= slack
                    and (dy := abs(p[1] + q[1] - a[1] - b[1])) <= slack
                    and (skew := abs(dist(p, q) - dist(a, b))) <= slack
                    and 0 < (short := min(dist(p, a), dist(p, b))) <= reach + slack
                ):
                    fit = max(dx, dy, skew)
                    exact = fit <= EXACT and short <= reach + EXACT
                    key = i, j, width, metal
                    # Rounding alone moves the middles of the diagonals of a parallelogram apart.
                    found.setdefault(key, []).append((u, v, fit, exact, max(dx, dy)))
                    slacks[key] = slack
    if not found:
        return set()
    span = {key: dist(points[key[0]][1:], points[key[1]][1:]) for key in found}

    def sides(key, u, v):
        i, j, width, metal = key
        return [
            (s, t, width, metal) if s < t else (t, s, width, metal)
            for s, t in ((i, u), (u, j), (j, v), (v, i))
        ]

    # Where the corners are exact, a diagonal is longer than every side, and is left out as in 0.5.0.
    out, rest = set(), {}
    for key, around in found.items():
        pace(4 * len(around))
        if any(
            exact and all(side not in found or span[side] < span[key] for side in sides(key, u, v))
            for u, v, _, exact, _ in around
        ):
            out.add(key)
        else:
            rest[key] = [(fit, sides(key, u, v)) for u, v, fit, *_ in around]
    # Within the allowance more links pass for diagonals: the long sides of a thin rectangle, or the
    # side that it shares with the next one. Their lengths differ by less than the rounding, so that
    # length cannot tell them apart, and each would be covered by the others. Such a link is only
    # left out around sides that stay, so its ends are still joined, and the sides that it needs are
    # then kept. The one that needs the fewest goes first: in rows of rectangles those are the
    # diagonals of the outer row, whose outer side passes for nothing else, and the rows inside follow.
    # Of two that need as many, the one that fewer others lean on goes first, then the better rectangle.
    lean, group, shifts, torn = Counter(), {}, {}, set()

    def head(n):
        while group.setdefault(n, n) != n:
            group[n] = n = group[group[n]]
        return n

    for key, around in rest.items():
        pace(4 * len(around))
        lean.update(side for _, ring in around for side in ring if side in found)
        # Rectangles that share a corner are one part of the drawing.
        part, far = head(key[0]), shifts.get(key[0], 0.0)
        if group.get(key[1]) != part:
            group[head(key[1])] = part
        for u, v, _, _, shift in found[key]:
            if group.get(u) != part:
                group[head(u)] = part
            if group.get(v) != part:
                group[head(v)] = part
            if shift > far:
                far = shift
        shifts[key[0]] = far
    home = {n: head(n) for n in group}
    for key, around in rest.items():
        # A part where one link may need another to stay has more than one reading.
        if (part := home[key[0]]) not in torn:
            pace(4 * len(around))
            near = span[key] - slacks[key]
            if any(side in rest and span[side] >= near for _, ring in around for side in ring):
                torn.add(part)
    order = {key: n for n, key in enumerate(rest)}
    kept = set()
    # A rectangle whose corners are no further off than the rounding of the drawing may be one that
    # was turned. A link that passes only by more than that is not its diagonal, and waits. How far
    # the rounding goes is read from the corners of each part, for one part of a drawing may be
    # kept to another step than the next. A part with one reading has nothing to wait for.
    limit = {}
    if torn:
        parts = defaultdict(list)
        for n, part in home.items():
            if part in torn:
                parts[part].append(n)
        steps = {}
        for part, nodes in parts.items():
            pace(64 + 8 * len(nodes))
            # Where the corners keep to no step, how far they are off shows in the rectangles alone.
            steps[part] = max(
                _step([points[n][1:] for n in sorted(nodes)]), *(shifts.get(n, 0.0) for n in nodes)
            )
        limit = {
            key: 2 * sqrt(2) * steps[part] + EXACT for key in rest if (part := home[key[0]]) in steps
        }

    def judge(last):
        """Leave out the links whose rectangle is this good, and keep the sides that they need."""
        rings, live, uses = [], Counter(), defaultdict(list)
        for key, around in rest.items():
            pace(4 * len(around))
            if key in out or key in kept:
                continue
            bound = inf if last else limit.get(key, inf)
            for fit, ring in around:
                if fit > bound:
                    continue
                need = []
                for side in ring:
                    # A side that is shorter by more than any rounding may go as well: it has its own.
                    if side not in found or side in kept or span[side] < span[key] - slacks[key]:
                        continue
                    if side in out:
                        break
                    need.append(side)
                else:
                    live[key] += 1
                    for side in need:
                        uses[side].append(len(rings))
                    rings.append([key, need, fit, 0])
        if last:
            kept.update(key for key in rest if key not in out and key not in live)
        # A side counts as long as it may still be left out in this round itself.
        counted, heap = set(live), []
        for first in range(0, len(rings), 4096):
            pace(16384)
            for r, ring in enumerate(rings[first : first + 4096], first):
                ring[3] = sum(side in counted for side in ring[1])
                heap.append((ring[3], lean[ring[0]], ring[2], order[ring[0]], r))
        heapq.heapify(heap)

        def settle(side):
            if side in counted:
                counted.discard(side)
                for r in uses.get(side, ()):
                    ring = rings[r]
                    if ring[3] > 0 and ring[0] not in out and ring[0] not in kept:
                        ring[3] -= 1
                        heapq.heappush(heap, (ring[3], lean[ring[0]], ring[2], order[ring[0]], r))

        while heap:
            pace(16)
            cost, _, _, _, r = heapq.heappop(heap)
            key, need, _, now = rings[r]
            if cost != now or key in out or key in kept:
                continue
            out.add(key)
            counted.discard(key)
            for side in need:
                if side not in kept:
                    kept.add(side)
                    settle(side)
            # No link is left out around this one any more.
            pace(len(uses.get(key, ())))
            for r in uses.get(key, ()):
                ring = rings[r]
                if ring[3] < 0:
                    continue
                ring[3] = -1
                other = ring[0]
                if other in out or other in kept:
                    continue
                live[other] -= 1
                if not live[other]:
                    if last:
                        kept.add(other)
                    settle(other)

    if any(fit > bound for key, bound in limit.items() for fit, _ in rest[key]):
        judge(False)
    judge(True)
    covered = set()
    for i, j, width, metal in out:
        covered.update(wires[i, width, metal][j])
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
    lumped=False,
    route=None,
):
    """Circuit of one NET. Its copper polygons are meshed in the threads of team, within limit.

    With route, the Nodes of the pins of each terminal on either side, the circuit also tells for
    each two of them how long the shortest way between them is along the traces and vias as they
    are drawn, if those alone join the two.
    """
    team, limit = team or ALONE, limit or Limits()
    if net in board.conflicts:
        raise ValueError(board.conflicts[net])
    offsets = board.objects.get(net)
    if not offsets:
        raise ValueError("선택한 NET에 Node 데이터가 없습니다.")
    shapes = board.shapes.get(net, {})
    outlines = sum(map(len, shapes.values()))
    tiled = options.adaptive and lumped and outlines >= tiles.STACK_RECORDS
    object_limit = limit.objects
    if tiled:
        # The stack path streams via records instead of retaining millions of attribute maps.
        object_limit = max(object_limit, min(16_000_000, (memory()[1] - 2 * GIB) // 4096))
    if len(offsets) > object_limit:
        raise ValueError(
            f"단일 NET의 도면 객체가 {object_limit // 10_000:,}만 개를 초과합니다. 영역을 나눈 SPD가 필요합니다."
        )
    # Parts of the work up to the copper outlines, the Node records and the wiring.
    drawn, read, wired = (0.1, 0.25, 0.3) if board.shapes.get(net) else (0.0, 0.8, 1.0)
    circuit = Circuit(notes=set(board.notes))
    for kind, count in board.skipped.get(net, {}).items():
        circuit.notes.add(f"해석 제외 객체 · {kind} {count:,}개")
    pitch = options.pitch_mm / 1000
    layers = options.trace_layers(board)
    slopes = {
        key: layer.trace_slope for key, layer in layers.items() if layer.trace_angle not in (None, 90)
    }
    sigma = {key: _sigma(board, layer.attrs, options, circuit.notes) for key, layer in layers.items()}
    planes = {}
    completed = 0
    guard = threading.Lock()
    if log and shapes:
        log(f"구리면 윤곽 생성 · Shape {len(shapes):,}개")

    if tiled and log:
        log("초대형 도체 · 반복 구리면 대조")
    extras = board.islands.get(net, {})
    layout = (
        tiles.outlines(board, data, shapes, extras, check) if tiled else {key: key for key in shapes}
    )
    repeat = Counter(layout.values())

    def outline(shape):
        nonlocal completed
        check()
        layer = board.patches.get(shape, (shape,))[0]
        positions = shapes[shape]
        if log and outlines >= 4096:
            log(f"윤곽 시작 · {layer} · 도형 {len(positions):,}개")
        surface = copper(data, positions, max(pitch, 0.18e-3) if tiled else pitch, check)
        extra = extras.get(shape)
        if extra is not None:
            surface = surface.union(extra)
            sh.prepare(surface)
            circuit.notes.add(f"접촉 NET이 하나인 미지정 도체 포함 · {layer}")
        if layer in board.drills and not surface.is_empty:
            from .ownership import subtract_drills

            surface = subtract_drills(board, net, layer, surface, options.analysis, check)
            circuit.notes.add("Plane층 타 NET 비아의 원형 안티패드 적용")
        with guard:
            completed += len(positions) * repeat[shape]
            if log and outlines >= 4096:
                log(f"윤곽 완료 · {layer} · 도형 {completed:,}/{outlines:,}개")
            progress(drawn * completed / max(outlines, 1))
        return surface

    if outlines >= 4096 and len(repeat) > 1:
        surfaces = team.map(
            outline,
            repeat,
            check,
            costs=[len(shapes[k]) for k in repeat],
            capacity=min(4, len(repeat)) if tiled else len(repeat),
        )
    else:
        surfaces = map(outline, repeat)
    raw = dict(zip(repeat, surfaces, strict=True))
    for shape, original in layout.items():
        layer, attrs = board.patches.get(shape, (shape, {}))
        if layer not in layers:
            raise ValueError(f"레이어에 대응하지 않는 Shape · {shape}")
        surface = raw[original]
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
    del raw, surfaces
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
    # What is drawn from vertex to vertex, for the length of a route: every trace in full, also
    # where copper of the NET covers it, every via, and the points that a pad or a barrel joins.
    ways = [] if route else None
    runs = {}  # link of ways -> layer, middle and widths of its trace, for the impedance
    cuts = set()  # points where a trace leaves copper, which nobody drew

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

    traces, vias = [], array("Q") if tiled else []
    for k, pos in enumerate(offsets):
        if k % 4096 == 0:
            check()
            progress(drawn + (read - drawn) * k / len(offsets))
        if tiled and data[pos : pos + 32].lstrip().lower().startswith(b"via"):
            vias.append(pos)
            continue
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
            vias.append(pos if tiled else a)
    circuit.counts.update(traces=len(traces), vias=len(vias), nodes=len(circuit.nodes))
    progress(read)
    if log and (shapes or len(offsets) >= 4096):
        log(f"배선망 구성 · Trace {len(traces):,} · Via {len(vias):,}")
    via_default = number(board.package.get("via_conductivity_default", "5.8e7"))
    barrels = defaultdict(dict)
    via_ends = {}
    spans = {}
    wired_layers = (
        {points[circuit.nodes[_endpoint(a, "startingnode", net)]][0] for a in traces}
        if tiled
        else layers
    )
    for k, a in enumerate(vias):
        if k % 4096 == 0:
            check()
            if len(vias) >= 100_000:
                progress(read + 0.5 * (wired - read) * k / len(vias))
        if tiled:
            a = attributes(record(data, a))
        i, j = (circuit.nodes[_endpoint(a, key, net)] for key in ("uppernode", "lowernode"))
        top, x, y = points[i]
        bottom, bx, by = points[j]
        pad_name = a.get("padstack", "~DefaultPadStack")
        pad = board.pads.get(pad_name)
        if not pad or not 0 <= pad.inner < pad.outer or "backdrilledfrom" in a:
            raise ValueError(f"비아 반경 또는 백드릴 확인 필요 · {pad_name}")
        # Repeated blind vias usually cross no intermediate plane. Inspect the stack
        # once per pad and layer pair, keeping each via's location and overrides.
        za, zb = layers[top].z, layers[bottom].z
        span = top, bottom, pad_name
        if span not in spans:
            low, high = sorted((za, zb))
            stops = [
                (layer, layers[layer].z)
                for layer in planes
                if low < layers[layer].z < high and pad.layer(layer) is not None
            ]
            spans[span] = _sigma(board, pad.attrs, options, circuit.notes, via_default), stops
        default, stops = spans[span]
        cond = _sigma(board, a, options, circuit.notes, default)
        ga = cond * pi * (pad.outer**2 - pad.inner**2)
        if pad.inner and "innermaterial" in pad.attrs:
            inner = pad.attrs["innermaterial"]
            if inner.casefold() in board.metals:
                ga += _sigma(board, {"material": inner}, options, circuit.notes) * pi * pad.inner**2
        for v in (i, j):
            radii[v] = max(radii[v], pad.outer)
            if points[v][0] in wired_layers:
                barrels[points[v][0]][v] = radii[v]
        path = [(za, i), (zb, j)]
        for layer, z in stops:
            r = (z - za) / (zb - za)
            path.append((z, vertex(layer, x + r * (bx - x), y + r * (by - y), pad.outer)))
        path.sort()
        # Only a single, straight, solid barrel can terminate a local four-port plate.
        gap = abs(zb - za) - (layers[top].thickness + layers[bottom].thickness) / 2
        simple = len(path) == 2 and not pad.inner and gap > 0 and dist((x, y), (bx, by)) < 1e-12
        for end, (_, v) in enumerate(path):
            layer = points[v][0]
            if layer not in wired_layers:
                continue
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
            if ways is not None:
                ways.append((u, v, z2 - z1, True))
    del vias, spans
    wire_ends = Counter()
    finish = options.finish
    for k, a in enumerate(traces):
        if k % 4096 == 0:
            check()
        i, j = (circuit.nodes[_endpoint(a, key, net)] for key in ("startingnode", "endingnode"))
        layer, *p = points[i]
        end, *q = points[j]
        if layer != end:
            raise ValueError("레이어가 다른 Trace 양 끝점")
        spec = layers[layer]
        w, w2, defaulted = spec.trace_widths(a, finish)
        if defaulted:
            circuit.counts["default_width"] += 1
        t = number(a["thickness"]) if "thickness" in a else spec.thickness
        conductivity = _sigma(board, a, options, circuit.notes, sigma[layer])
        gs = _positive(t) * conductivity
        material = a.get("material", spec.attrs.get("material", ""))
        metal = (material.casefold(), round(t, 12), conductivity)
        length = dist(p, q)
        if i == j:
            continue
        if ways is not None:
            runs[len(ways)] = layer, (p[0] + q[0]) / 2, (p[1] + q[1]) / 2, w, w2
            ways.append((i, j, length, False))
        wire_ends.update((i, j))
        if via_ends:
            # Test isolation against the full footprint, not the narrower electrical width.
            segments[layer].append(((i, j), max(w, w2) / 2))
        if slopes and layer in slopes:
            # Width is the wider face. A = t * (w - t * |cot(angle)|) at either end.
            loss = t * slopes[layer]
            if min(w, w2) * (1 - 1e-14) <= 2 * loss:
                raise ValueError(
                    f"사다리꼴 배선의 좁은 면 폭이 0 이하 · {layer} · {spec.trace_angle:g}°"
                    f" · 폭 {min(w, w2) * 1e6:g} µm · 두께 {t * 1e6:g} µm"
                )
            w, w2 = w - loss, w2 - loss
            circuit.counts["angled_traces"] += 1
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
        if area.covers(line):
            continue
        # Only model centerline segments outside copper, so a plane isn't counted twice.
        for segment in sh.get_parts(line.difference(area)):
            if segment.length < 1e-12:
                continue
            endpoints = []
            widths = []
            for coord in (segment.coords[0], segment.coords[-1]):
                width = w + (w2 - w) * dist(p, coord) / length
                # No radius, which is that of a pad or a barrel: an end of the trace itself stays
                # one that a via barrel around it takes in. The copper is fed over the width.
                known = len(points)
                v = vertex(layer, *coord)
                if v == known:
                    cuts.add(v)
                feed[v] = max(feed.get(v, 0.0), width / 2)
                endpoints.append(v)
                widths.append(width)
            wire(*endpoints, segment.length, *widths, gs, metal)
    del traces
    covered = _covered_diagonals(points, wires, slopes, check)
    parent = list(range(len(points)))

    def find(v):
        while parent[v] != v:
            parent[v] = v = parent[parent[v]]
        return v

    def join(keep, v, kind):
        if ways is not None and keep != v and v not in cuts:
            # One electrode: the way across it from an end that is drawn is straight.
            ways.append((keep, v, dist(points[keep][1:], points[v][1:]), False))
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
        members = (
            on_layer[layer]
            if layer in planes
            else [i for (key, _, _, contact), i in ids.items() if key == layer and contact]
        )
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
    # A barrel takes in every trace end inside it on its layer, and every barrel that holds an end
    # does: also where several traces meet, where the Node has a pad that falls short of the via,
    # and where the Node of another via is nearer. This joins what the two rules above have left
    # apart, and comes after them so that what they join by themselves is calculated as it was.
    groups = defaultdict(list)
    for v in wire_ends:
        layer = points[v][0]
        if v not in via_ends and barrels[layer]:
            groups[layer].append(v)

    def places(vertices):
        # Filled number by number: a tuple made for each vertex sets the garbage collector off.
        out = np.empty((len(vertices), 2))
        out[:, 0] = np.fromiter((points[v][1] for v in vertices), float, len(vertices))
        out[:, 1] = np.fromiter((points[v][2] for v in vertices), float, len(vertices))
        return out

    for layer, group in groups.items():
        check()
        landings = list(barrels[layer])
        tree = cKDTree(places(landings))
        radius = np.array(list(barrels[layer].values()))
        # The tree answers with one more than the last of them where it has none left.
        reach = np.append(radius, 0.0)
        spots = places(group)
        # Each barrel is asked for the ends within its own radius, with some room for the rounding
        # of that search. An end is then looked up among the vias only as far as the widest barrel
        # that can hold it, so that one wide pad on a via does not send every end of the layer
        # through the vias around it.
        ends = cKDTree(spots)
        need = np.zeros(len(group))
        for start in range(0, len(landings), 65536):
            check()
            part = slice(start, start + 65536)
            wide = radius[part] * (1 + 1e-9)
            # Few barrels have an end in them. The ends are listed for those alone.
            some = np.flatnonzero(ends.query_ball_point(tree.data[part], wide, return_length=True))
            held = ends.query_ball_point(tree.data[part][some], wide[some])
            sizes = list(map(len, held))
            found = np.fromiter(itertools.chain.from_iterable(held), np.intp, sum(sizes))
            np.maximum.at(need, found, np.repeat(radius[part][some], sizes))
        near = np.flatnonzero(need)
        for start in range(0, len(near), 65536):
            check()
            part = near[start : start + 65536]
            # What is inside is decided by these distances, as it is in the rule for one trace.
            distances, nearest = tree.query(spots[part], k=2)
            for e, d, n in zip(part, distances, nearest, strict=True):
                k = 2
                while d[-1] < need[e] and k < len(landings):
                    k *= 2
                    d, n = tree.query(spots[e], k=k)
                for i in n[d < reach[n]]:
                    if find(landings[i]) != find(group[e]):
                        join(landings[i], group[e], "via_contacts")
    del groups
    mapped = np.array([find(v) for v in range(len(points))], dtype=np.int64)
    if ways is not None and all(n in circuit.nodes for side in route for pins in side for n in pins):
        try:
            rated = impedance.ohms(board, data, net, list(runs.values()), check, circuit.notes)
        except (ValueError, ArithmeticError, sh.errors.GEOSException) as error:
            # The resistance does not wait for what the copper of other NETs is.
            circuit.notes.add(f"특성 임피던스 미산출 · {error}"[:200])
            rated = ()
        for k, ohm in zip(runs, rated, strict=False):
            ways[k] = (*ways[k], ohm)
        ends = ([[circuit.nodes[n] for n in pins] for pins in side] for side in route)
        circuit.length = lengths(ways, *ends, check)
    ways = None
    ids.clear()
    barrels.clear()
    parent.clear()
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
        # A bare pin on a pour with no trace has no drawn width. Keep the 50 µm contact model.
        if not extent[v] and mapped[v] == v:
            extent[v] = landing.get(v) or 50e-6
            circuit.notes.add(
                "패드 없는 핀 접점 · 접촉 반경은 배선 폭의 절반, 배선도 없으면 50 µm로 가정"
            )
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
    partitions = {}
    for layer, (area, gs) in planes.items():
        check()
        members = [v for v in on_layer[layer] if int(mapped[v]) in live]
        if len(members) < 2:
            continue
        xy = np.array([points[i][1:] for i in members])
        if id(area) not in partitions:
            partitions[id(area)] = [area] if area.geom_type == "Polygon" else sh.get_parts(area)
        parts = partitions[id(area)]
        tree = sh.STRtree(sh.points(xy)) if len(parts) * len(xy) > 100_000 else None
        for poly in parts:
            if poly.geom_type != "Polygon":
                continue
            if tree is None:
                ids_in_box = np.arange(len(xy))
            else:
                # Keep the original vertex order and include nearly coincident boundary points.
                x, y, u, v = poly.bounds
                box = sh.box(x - 1e-10, y - 1e-10, u + 1e-10, v + 1e-10)
                ids_in_box = np.sort(tree.query(box))
                if len(ids_in_box) < 2:
                    continue
            sh.prepare(poly)
            inside = sh.intersects_xy(poly, *xy[ids_in_box].T)
            near = ids_in_box[~inside]
            contacts = [contact(members[k], xy[k]) for k in ids_in_box[inside]]
            if near.size:
                # Intersections with an outline may round a few ulps outside it.
                nearby = sh.dwithin(poly, sh.points(xy[near]), 1e-10)
                for k in near[nearby]:
                    edge = sh.shortest_line(poly, sh.Point(xy[k])).coords[0]
                    contacts.append(contact(members[k], edge))
            if len({c[2] for c in contacts}) < 2:
                continue
            jobs.append((len(jobs) + 1, layer, poly, contacts, gs))
    if tiled:
        # Free per-via records before allocating the global graph.
        for table in (
            points,
            radii,
            on_layer,
            touching,
            live,
            linked,
            pinned,
            lands,
            frames,
            partitions,
            planes,
        ):
            table.clear()
    costs = [1 + len(job[3]) * 40 + job[2].area / pitch**2 for job in jobs]
    # One broad, nearly empty plane can still benefit from the ordinary graded grid.
    # Use the same switch on every PC, independent of available memory or NET name.
    estimate = base + sum(40 * len(j[3]) + min(j[2].area / pitch**2, 500_000) for j in jobs)
    stack = bool(jobs) and options.adaptive and lumped and (tiled or estimate > large.DIRECT_LIMIT)
    perforated = {
        k
        for k, layer, poly, contacts, _ in jobs
        if options.adaptive
        and layer in board.drills
        and poly.area >= tiles.TILE_AREA
        and len(poly.interiors) >= 128
        and all(c[3] > 0 for c in contacts)  # The reduction by regions takes no point contact.
    }
    if perforated and not tiled:
        spacing = max(pitch, 0.65e-3 if options.analysis == "precision" else 1.2e-3)
        circuit.notes.add(f"다공 구리면 · {spacing * 1000:g} mm 영역별 2차 요소 축약")
    copies = tiles.repeated(jobs) if tiled else {}
    total = sum(cost for k, cost in enumerate(costs) if k not in copies)

    def stack_limit():
        return min(large.MAX_INDEX // 48, (memory()[1] - 2 * GIB) // 800)

    max_vertices = limit.vertices
    if stack:
        background = max(pitch, 0.2e-3 if options.analysis == "precision" else 0.35e-3)
        message = (
            f"대형 도체 · 배경 간격 {background * 1000:g} mm · 접점 국부 해석 · 다중격자 반복 풀이"
        )
        if tiled:
            spacing = max(pitch, 2e-3 if options.analysis == "precision" else 3e-3)
            message = f"초대형 도체 · {spacing * 1000:g} mm 영역별 2차 요소 축약 · 반복면 {len(copies):,}개 · 층별 전위 분리"
        circuit.notes.add(message)
        if log:
            log(message)
        max_vertices = max(max_vertices, stack_limit())
        began, cpu = time.monotonic(), time.process_time()
        active = 0
    meshed = 0
    weight = 0.0
    partial = {}
    vertices = base

    def advance():
        progress(wired + (1 - wired) * min(1.0, (weight + sum(partial.values())) / total))

    def mesh(job):
        nonlocal meshed, weight, vertices, active, max_vertices
        # Every sheet numbers its free vertices from the same base, so their order does not matter.
        number, layer, poly, contacts, gs = job
        x0, y0, x1, y1 = poly.bounds
        region = (
            tiled and (poly.area >= tiles.TILE_AREA / 10 or len(contacts) > 64)
        ) or number in perforated
        compact = stack and (len(contacts) >= 200 or poly.area >= 200_000 * pitch**2)
        adaptive = (
            region
            or compact
            or (options.adaptive and (x1 - x0) * (y1 - y0) >= min(ADAPT_AT, limit.cells) * pitch**2)
        )
        if log:
            parallel = ""
            if stack:
                with guard:
                    active += 1
                    parallel = f" · 동시 {active}면"
            log(
                f"메시 시작 {number}/{len(jobs)} · {layer} · 접점 {len(contacts):,}"
                f" · {'대형 적응형' if compact else '적응형' if adaptive else '균일'}{parallel}"
            )
        try:
            if region:

                def report(done, cells):
                    if log:
                        log(f"국부 메시 · {layer} · {done:,}/{cells:,}영역 축약")
                    if done:
                        with guard:
                            partial[number] = costs[number - 1] * done / cells
                            advance()

                step = spacing if poly.area >= tiles.TILE_AREA else max(pitch, 0.65e-3)
                result = tiles.condense(poly, contacts, gs, step, base, check, report=report)
                if not stack:
                    result = result[0], np.column_stack(result[1]), result[2]
            else:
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
                    background=background if compact else 0.0,
                )
            if tiled and not region:
                result = base, tiles.island(result[1], base), result[2]
            elif stack and not region:
                result = result[0], large.compress(result[1], result[0]), result[2]
        except Exception as exc:
            # A failed thread may have to wait minutes for other sheets to finish.
            if log:
                log(
                    f"메시 중단 {number}/{len(jobs)} · {layer} · {type(exc).__name__} · {str(exc)[:500]}"
                )
            raise
        with guard:
            siblings = [k for k, v in copies.items() if v == number - 1]
            vertices += (result[0] - base) * (1 + len(siblings))
            if tiled and vertices > max_vertices:
                # Other NETs can finish and free their workspaces during this long mesh.
                max_vertices = max(max_vertices, stack_limit())
            if vertices > max_vertices:
                raise ValueError(
                    f"메시 정점 {vertices:,}개로 한도 {max_vertices:,}개 초과 · 메시 간격을 늘려 주세요."
                )
            meshed += 1 + len(siblings)
            weight += costs[number - 1]
            partial.pop(number, None)
            if log:
                if stack:
                    active -= 1
                log(
                    f"메시 완료 {meshed}/{len(jobs)} · {layer} · 삼각형 {result[2]:,}"
                    f" · 작업 번호 {number}"
                )
            advance()
        return *result, adaptive

    blocks = [np.asarray(circuit.edges, dtype=float).reshape(-1, 3)]
    if stack:
        circuit.edges.clear()
        blocks[0] = large.compress(blocks[0], base)
    schedule = {}
    unique = [j for k, j in enumerate(jobs) if k not in copies]
    if len(unique) > 1 and total > 50_000:
        # Limit concurrent workspaces, especially when many large sheets finish together.
        free = memory()[1]
        workspace = int(max(costs) * (640 if stack else 2048))
        capacity = max(1, min(len(jobs), (free or 2 * GIB) // (2 * workspace)))
        if tiled:
            capacity = max(1, min(5, free // (3 * GIB)))
        schedule = dict(costs=[costs[j[0] - 1] for j in unique], capacity=capacity)
    results = {
        job[0] - 1: r for job, r in zip(unique, team.map(mesh, unique, check, **schedule), strict=True)
    }
    for k, original in copies.items():
        results[k] = tiles.remap(results[original], base, jobs[original][3], jobs[k][3])
    del unique
    jobs.clear()
    for k in range(len(results)):
        size, block, count, adaptive = results.pop(k)
        if stack:
            for ends in block[:2]:
                ends[ends >= base] += circuit.size - base
        else:
            fresh = block[:, :2] >= base
            block[:, :2][fresh] += circuit.size - base
        circuit.size += size - base
        blocks.append(block)
        circuit.counts["sheets"] += 1
        if adaptive:
            circuit.counts["adaptive_sheets"] += 1
        circuit.counts["triangles"] += count
    merged = circuit.counts["pad_contacts"] or circuit.counts["via_contacts"]
    if merged:
        circuit.nodes = {name: int(mapped[v]) for name, v in circuit.nodes.items()}
    if stack:
        if log:
            elapsed = max(time.monotonic() - began, 1e-6)
            log(
                f"대형 도체 메시 생성 {elapsed:.1f}초 · 평균 CPU {(time.process_time() - cpu) / elapsed:.1f}코어"
            )
            log(f"대형 도체 행렬 조립 · 정점 {circuit.size:,}개")
        circuit.graph = large.assemble(blocks, circuit.size, mapped, check)
    else:
        circuit.edges = np.vstack(blocks)
        if merged:
            ends = circuit.edges[:, :2]
            contacts = ends < len(mapped)
            ends[contacts] = mapped[ends[contacts].astype(np.intp)]
    progress(1.0)
    return circuit
