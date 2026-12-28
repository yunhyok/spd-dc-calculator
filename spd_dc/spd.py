"""Read-only SPD index. Keep only byte offsets for the large geometry sections."""

import re
from array import array
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from math import isfinite, radians, tan
from pathlib import Path

_VALUE = re.compile(r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)([a-zA-Zµμ]*)")
_SCALE = {
    "": 1,
    "t": 1e12,
    "g": 1e9,
    "meg": 1e6,
    "k": 1e3,
    "m": 1e-3,
    "mm": 1e-3,
    "mil": 25.4e-6,
    "cm": 0.01,
    "in": 0.0254,
    "inch": 0.0254,
    "u": 1e-6,
    "um": 1e-6,
    "n": 1e-9,
    "nm": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
}
_ATTR = re.compile(r'(?:^|\s)(\w+)\s*=\s*("[^"]*"|[^\s]+)')
_PIN = re.compile(r"(?:\S+\.)?(Node[^:\s]+)::(\S+)", re.IGNORECASE)
_SIGNED_PIN = re.compile(rb"\+[ \t]+(?:\S+\.)?node[^:\s]+::\S", re.IGNORECASE)
_KIND = re.compile(r"[^\W\d_]+")
DEFAULT_PAD_LAYER = "defaultliblayer"


def number(value):
    match = _VALUE.fullmatch(value)
    if match:
        scale = match[2].lower().replace("μ", "u").replace("µ", "u")
        if scale in _SCALE:
            result = float(match[1]) * _SCALE[scale]
            if isfinite(result):
                return result
    raise ValueError(f"SPD 수치 또는 단위 확인 필요 · {value}")


def attributes(line):
    return {k.lower(): v.strip('"') for k, v in _ATTR.findall(line)}


def positional(line):
    """Fields of a record without its Key = Value pairs."""
    return _ATTR.sub("", line).split()


def decode(line):
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        return line.decode("cp949")


def _continues(line, section=None):
    """Whether a line that starts with "+" continues the previous one.

    A continuation is a "+" followed by blank space. NET and pin names such as
    +3V3 start with the same character, and a .Connect pin may be named "+".
    """
    if section not in (b".connect", b".netlist"):
        return True
    if line[1:2].strip():
        return False
    return not (section == b".connect" and _SIGNED_PIN.match(line))


def raw_record(data, pos):
    end = data.find(b"\n", pos)
    while end >= 0:
        next_pos = end + 1
        while data[next_pos : next_pos + 1] in (b" ", b"\t"):
            next_pos += 1
        if data[next_pos : next_pos + 1] != b"+":
            break
        end = data.find(b"\n", next_pos)
    return data[pos : end if end >= 0 else len(data)]


def record(data, pos):
    text = decode(raw_record(data, pos))
    return re.sub(r"\n[ \t]*\+", " ", text).strip() if "\n" in text else text.strip()


@dataclass(slots=True, frozen=True)
class Pin:
    name: str
    node: str


@dataclass
class Layer:
    z: float
    thickness: float
    attrs: dict
    trace_angle: float | None = None  # None distinguishes an absent setting from an explicit 90°.

    def trace_widths(self, trace):
        """Drawn start and end widths in metres, and whether the SPD default supplied the start."""
        raw = trace.get("width", self.attrs.get("width"))
        start = number(raw) if raw is not None else 100 * 1e-6
        end = number(trace["endingwidth"]) if "endingwidth" in trace else start
        if min(start, end) <= 0:
            raise ValueError("배선 폭은 양수여야 합니다.")
        return start, end, raw is None

    @property
    def trace_slope(self):
        """One side's lateral run per unit thickness. Mirroring keeps the same area."""
        if self.trace_angle is None or self.trace_angle == 90:
            return 0.0
        return tan(radians(abs(90 - self.trace_angle)))


@dataclass
class Pad:
    outer: float
    inner: float
    attrs: dict
    radii: dict = field(default_factory=dict)
    boxes: dict = field(default_factory=dict)
    polygons: dict = field(default_factory=dict)
    anti: dict = field(default_factory=dict)
    other: set = field(default_factory=set)  # Layers whose regular pad shape is not modeled
    offsets: set = field(default_factory=set)  # Layers whose regular pad is shifted off the node

    def layer(self, name):
        """Key of the pad definition for a layer. A per-layer definition overrides DefaultLibLayer."""
        for key in (name, DEFAULT_PAD_LAYER):
            if key in self.radii or key in self.other:
                return key
        return None


@dataclass
class Board:
    path: Path
    stamp: tuple
    nets: dict = field(default_factory=dict)
    inactive: set = field(default_factory=set)
    components: dict = field(default_factory=dict)  # Component -> RefDes -> NET -> pins
    terminals: dict = field(default_factory=dict)  # NET -> Node names of its component pins
    layers: dict = field(default_factory=dict)
    pads: dict = field(default_factory=dict)
    metals: dict = field(default_factory=dict)
    patches: dict = field(default_factory=dict)
    objects: dict = field(default_factory=lambda: defaultdict(lambda: array("Q")))
    shapes: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(lambda: array("Q"))))
    package: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    islands: dict = field(default_factory=dict)  # NET -> section -> resolved copper
    conflicts: dict = field(default_factory=dict)  # NET -> first multi-NET island
    drills: dict = field(default_factory=dict)  # Plane layer -> via antipads (x, y, radius, NET index)
    skipped: dict = field(default_factory=dict)  # NET -> kinds of layout objects left out
    temperature: float | None = None  # .Temp in degrees Celsius

    @property
    def angle_summary(self):
        angles = [v.trace_angle for v in self.layers.values() if v.trace_angle is not None]
        if not angles:
            return "배선 단면 기본 90°"
        tilted = sum(a != 90 for a in angles)
        if not tilted:
            return f"배선 단면 90° · SPD 지정 {len(angles)}층"
        return f"배선 단면 경사 {tilted}층 · SPD 지정 {len(angles)}층"

    def verify(self):
        if stamp(self.path) != self.stamp:
            raise ValueError("SPD가 변경되었습니다. 다시 열어 주세요.")


def stamp(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


def _metadata(board, block):
    depth = 0.0
    angles = {}
    metal = pad = pad_layer = pins = None
    group = None
    for line in block:
        parts = line.split()
        key = parts[0].lower()
        try:
            if key == ".package":
                if board.package:
                    raise ValueError("단일 .Package 도면만 지원합니다.")
                board.package = dict(attributes(line), name=parts[1])
            elif key == ".temp":
                try:
                    value = float(_VALUE.match(parts[1])[1])
                except (IndexError, TypeError):
                    value = None
                if value is not None and -273.15 < value < 2000:
                    board.temperature = value
                else:
                    board.notes.append(".Temp 값을 읽을 수 없어 설정 온도 사용")
            elif key == ".connect":
                if len(parts) < 3 or pins is not None:
                    raise ValueError(f".Connect 형식 확인 필요 · {line[:80]}")
                ref, component = parts[1:3]
                refs = board.components.setdefault(component, {})
                if ref in refs:
                    raise ValueError(f"중복 RefDes · {ref}")
                refs[ref] = pins = {}
            elif key in (".endc", ".endconnect"):
                pins = None
            elif pins is not None:
                for node, net in _PIN.findall(line):
                    pin = Pin(parts[0], node)
                    pins.setdefault(net, []).append(pin)
                    board.terminals.setdefault(net, set()).add(node)
                    board.nets.setdefault(net, "Signal")
            elif key == ".netlist":
                group = "Signal"
            elif key == ".endnetlist":
                group = None
            elif group is not None:
                name = re.split(r"::|\|\||->", parts[0])[0]
                if not name or key in ("groundnets", "powernets", "risetime", "%coupling"):
                    continue
                if "->" in line:
                    target = re.split(r"::|\|\||\s", line.split("->", 1)[1].strip())[0].lower()
                    group = {"powernets": "PWR", "groundnets": "GND"}.get(target, "Signal")
                board.nets[name] = group
                if "::unselected" in line.lower():
                    board.inactive.add(name)
            elif key == ".metalmodel":
                board.metals[parts[1].casefold()] = metal = []
            elif key == ".endmetalmodel":
                metal = None
            elif metal is not None:
                metal.append((number(parts[0]), number(parts[1])))
            elif key == ".padstackdef":
                a = attributes(line)
                radii = []
                for value in parts[2:4]:
                    if not _VALUE.fullmatch(value):
                        break
                    radii.append(number(value))
                board.pads[parts[1]] = pad = Pad(*(radii + [0.0, 0.0])[:2], a)
            elif key == ".paddef":
                pad_layer = DEFAULT_PAD_LAYER if parts[1].lower() == DEFAULT_PAD_LAYER else parts[1]
            elif key == ".endpaddef":
                pad_layer = None
            elif key == ".endpadstackdef":
                pad = None
            elif pad and pad_layer and key == "anti" and parts[1].lower() == "circle":
                a = attributes(line)
                if not any(number(a.get(k, "0")) for k in ("offsetx", "offsety")):
                    pad.anti[pad_layer] = number(parts[2])
            elif pad and pad_layer and key == "regular":
                geom = parts[1].lower()
                a = attributes(line)
                values = positional(line)[2:]
                if geom == "circle":
                    pad.radii[pad_layer] = number(values[0])
                elif geom in ("square", "box", "roundedrect_x", "roundedrect_y"):
                    w = number(values[0])
                    h = w if geom == "square" else number(values[1])
                    if min(w, h) <= 0:
                        raise ValueError(f"패드 크기 확인 필요 · {line[:80]}")
                    pad.radii[pad_layer] = min(w, h) / 2
                    pad.boxes[pad_layer] = (w / 2, h / 2)
                else:
                    pad.other.add(pad_layer)
                    if geom == "polygon" and len(values) >= 6 and len(values) % 2 == 0:
                        pad.polygons[pad_layer] = tuple(map(number, values))
                if any(number(a.get(k, "0")) for k in ("offsetx", "offsety")):
                    pad.offsets.add(pad_layer)
            elif key == ".trapezoidaltraceangle":
                a = attributes(line)
                if len(a) != len(_ATTR.findall(line)):
                    raise ValueError(f"중복 배선 단면 각도 속성 · {line[:120]}")
                layer = a.get("layer")
                raw = a.get("angle", "").strip().removesuffix("°")
                match = _VALUE.fullmatch(raw)
                if not layer or not match or match[2].lower() not in ("", "deg"):
                    raise ValueError(f"배선 단면 각도 형식 확인 필요 · {line[:120]}")
                angle = float(match[1])
                if not 0 < angle < 180:
                    raise ValueError(f"배선 단면 각도 범위 0° 초과 180° 미만 · {layer} · {raw}")
                if layer in angles:
                    raise ValueError(f"중복 배선 단면 각도 · {layer}")
                angles[layer] = angle
            elif key.startswith("patch"):
                a = attributes(line)
                if "layer" in a and "shape" in a:
                    board.patches[a["shape"]] = (a["layer"], a)
            elif key.startswith(("signal", "plane", "medium")):
                a = attributes(line)
                if "thickness" not in a:
                    continue
                t = number(a["thickness"])
                if t <= 0:
                    raise ValueError(f"잘못된 적층 두께 · {parts[0]}")
                if not key.startswith("medium"):
                    if parts[0] in board.layers:
                        raise ValueError(f"중복 레이어 · {parts[0]}")
                    board.layers[parts[0]] = Layer(depth + t / 2, t, a)
                    if "shape" in a:
                        board.patches[a["shape"]] = (parts[0], a)
                depth += t
        except IndexError:
            raise ValueError(f"SPD 형식 확인 필요 · {line[:80]}") from None
    if group is not None or pins is not None or pad is not None or metal is not None:
        raise ValueError("끝나지 않은 SPD 섹션이 있습니다.")
    if not board.layers or not board.components or not board.objects:
        raise ValueError("적층, NET별 Node, .Connect 정보가 있는 텍스트 SPD를 열어 주세요.")
    for layer, angle in angles.items():
        if layer not in board.layers:
            raise ValueError(f"배선 단면 각도의 도체층 확인 필요 · {layer}")
        board.layers[layer].trace_angle = angle
    for rows in board.metals.values():
        rows.sort()


def scan(path, progress=lambda percent, text: None):
    path = Path(path).resolve()
    board = Board(path, stamp(path))
    size = board.stamp[0]
    meta = []
    unassigned = defaultdict(list)
    unnamed = array("Q")
    solids = set()
    skipped = defaultdict(Counter)
    pos = next_update = 0
    shape = section = None
    continuing = package = False
    with path.open("rb", buffering=1024 * 1024) as stream:
        for raw in stream:
            off = pos
            pos += len(raw)
            if pos >= next_update:
                progress(
                    pos * 90 / size, f"SPD 색인 작성   ·   {pos / 1e6:,.0f} / {size / 1e6:,.0f} MB"
                )
                next_update = pos + 8_000_000
            line = raw.lstrip()
            if not off:
                line = line.removeprefix(b"\xef\xbb\xbf").lstrip()
            if not line or line.startswith(b"*"):
                continue
            if line.startswith(b"+") and _continues(line, section):
                if continuing:
                    meta[-1] += " " + decode(line[1:]).strip()
                continue
            continuing = False
            if shape is not None:
                if line[:9].lower() == b".endshape":
                    shape = None
                else:
                    token = line.split(None, 1)[0]
                    _, sep, net = token.partition(b"::")
                    if net.endswith((b"+", b"-")):
                        net = net[:-1]
                    if sep and net:
                        board.shapes[net][shape].append(off)
                    else:
                        unassigned[shape].append(off)
                        if not token.endswith(b"-"):
                            solids.add(shape)
                continue
            if section is None and line[:5].lower().startswith((b"node", b"trace", b"via")):
                token = line.split(None, 1)[0]
                net = token.partition(b"::")[2]
                if not net and token.lower().startswith((b"trace", b"via")):
                    attached = set(re.findall(rb"(?i)node[^\s:]+::([^\s]+)", line))
                    if len(attached) == 1:
                        net = attached.pop()
                    elif b"=" in line and "NET을 식별할 수 없는 배선 제외" not in board.notes:
                        board.notes.append("NET을 식별할 수 없는 배선 제외")
                if net:
                    board.objects[net].append(off)
                elif token.lower().startswith((b"node", b"via")):
                    unnamed.append(off)
                continue
            token = line.split(None, 1)[0]
            key = token.lower()
            if key == b".shape":
                shape = decode(line.split()[1])
                continue
            if key in (b".connect", b".netlist", b".metalmodel", b".padstackdef"):
                section = key
            if (
                section
                or key in (b".package", b".temp", b".trapezoidaltraceangle")
                or key.startswith((b"signal", b"plane", b"medium", b"patch"))
            ):
                meta.append(decode(line).strip())
                continuing = True
            elif package and b"::" in token and not key.startswith(b"."):
                # A layout object of a kind this model does not read, such as a ClippedTrace.
                name, _, net = decode(token).partition("::")
                kind = _KIND.match(name)
                if net and kind:
                    skipped[net][kind[0]] += 1
            if key == b".package":
                package = True
            elif key == b".endpackage":
                package = False
            if key in (b".endc", b".endconnect", b".endnetlist", b".endmetalmodel", b".endpadstackdef"):
                section = None
    if shape is not None or section is not None:
        raise ValueError("SPD 섹션이 잘렸습니다.")
    board.objects = {decode(k): v for k, v in board.objects.items()}
    board.shapes = {decode(k): dict(v) for k, v in board.shapes.items()}
    board.skipped = {net: dict(kinds) for net, kinds in skipped.items()}
    _metadata(board, meta)
    for name, offsets in unassigned.items():
        if name in solids:
            continue
        # A common void cuts earlier pours only. Later positive islands must survive.
        for sections in board.shapes.values():
            if name in sections:
                sections[name] = array("Q", sorted([*sections[name], *offsets]))
    if solids or (
        any(k.lower().startswith("plane") for k in board.layers)
        and any(p.anti for p in board.pads.values())
    ):
        from .ownership import resolve

        resolve(board, {k: v for k, v in unassigned.items() if k in solids}, unnamed, progress)
    board.verify()
    progress(100, "도면 색인 완료")
    return board
