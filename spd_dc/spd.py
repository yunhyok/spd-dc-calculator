"""Read-only SPD index. Keep only byte offsets for the large geometry sections."""

import re
from array import array
from collections import defaultdict
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path

_VALUE = re.compile(r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)([a-zA-Zµμ]*)")
_SCALE = {
    "": 1,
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
    "k": 1e3,
    "meg": 1e6,
    "g": 1e9,
}
_ATTR = re.compile(r'(?:^|\s)(\w+)\s*=\s*("[^"]*"|[^\s]+)')
_PIN = re.compile(r"(?:\S+\.)?(Node[^:\s]+)::(\S+)", re.IGNORECASE)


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


def decode(line):
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        return line.decode("cp949")


def record(data, pos):
    end = data.find(b"\n", pos)
    while end >= 0:
        next_pos = end + 1
        while data[next_pos : next_pos + 1] in (b" ", b"\t"):
            next_pos += 1
        if data[next_pos : next_pos + 1] != b"+":
            break
        end = data.find(b"\n", next_pos)
    text = decode(data[pos : end if end >= 0 else len(data)])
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


@dataclass
class Pad:
    outer: float
    inner: float
    attrs: dict
    radii: dict = field(default_factory=dict)
    boxes: dict = field(default_factory=dict)


@dataclass
class Board:
    path: Path
    stamp: tuple
    nets: dict = field(default_factory=dict)
    inactive: set = field(default_factory=set)
    components: dict = field(default_factory=dict)  # Component -> RefDes -> NET -> pins
    layers: dict = field(default_factory=dict)
    pads: dict = field(default_factory=dict)
    metals: dict = field(default_factory=dict)
    patches: dict = field(default_factory=dict)
    objects: dict = field(default_factory=lambda: defaultdict(lambda: array("Q")))
    shapes: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(lambda: array("Q"))))
    package: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    ambiguous: set = field(default_factory=set)

    def verify(self):
        if stamp(self.path) != self.stamp:
            raise ValueError("SPD가 변경되었습니다. 다시 열어 주세요.")


def stamp(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


def _metadata(board, block):
    depth = 0.0
    metal = pad = pad_layer = pins = None
    group = None
    for line in block:
        parts = line.split()
        key = parts[0].lower()
        if key == ".package":
            if board.package:
                raise ValueError("단일 .Package 도면만 지원합니다.")
            board.package = dict(attributes(line), name=parts[1])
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
            pad_layer = parts[1]
        elif key == ".endpaddef":
            pad_layer = None
        elif key == ".endpadstackdef":
            pad = None
        elif pad and pad_layer and key == "regular":
            geom = parts[1].lower()
            values = _ATTR.sub("", line).split()[2:]
            if geom == "circle":
                pad.radii[pad_layer] = number(values[0])
            elif geom in ("square", "box", "roundedrect_x", "roundedrect_y"):
                w = number(values[0])
                h = w if geom == "square" else number(values[1])
                pad.radii[pad_layer] = min(w, h) / 2
                pad.boxes[pad_layer] = (w / 2, h / 2)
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
    if group is not None or pins is not None or pad is not None or metal is not None:
        raise ValueError("끝나지 않은 SPD 섹션이 있습니다.")
    if not board.layers or not board.components or not board.objects:
        raise ValueError("적층, NET별 Node, .Connect 정보가 있는 텍스트 SPD를 열어 주세요.")
    for rows in board.metals.values():
        rows.sort()


def scan(path, progress=lambda percent, text: None):
    path = Path(path).resolve()
    board = Board(path, stamp(path))
    size = board.stamp[0]
    meta = []
    unassigned = defaultdict(list)
    pos = next_update = 0
    shape = section = None
    continuing = False
    with path.open("rb", buffering=1024 * 1024) as stream:
        for raw in stream:
            off = pos
            pos += len(raw)
            if pos >= next_update:
                progress(
                    int(pos * 100 / size), f"SPD 색인 작성 · {pos / 1e6:,.0f} / {size / 1e6:,.0f} MB"
                )
                next_update = pos + 8_000_000
            line = raw.lstrip()
            if not line or line.startswith(b"*"):
                continue
            if line.startswith(b"+"):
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
                continue
            key = line.split(None, 1)[0].lower()
            if key == b".shape":
                shape = decode(line.split()[1])
                continue
            if key in (b".connect", b".netlist", b".metalmodel", b".padstackdef"):
                section = key
            if (
                section
                or key == b".package"
                or key.startswith((b"signal", b"plane", b"medium", b"patch"))
            ):
                meta.append(decode(line).strip())
                continuing = True
            if key in (b".endc", b".endconnect", b".endnetlist", b".endmetalmodel", b".endpadstackdef"):
                section = None
    if shape is not None or section is not None:
        raise ValueError("SPD 섹션이 잘렸습니다.")
    for name, offsets in unassigned.items():
        owners = [sections for sections in board.shapes.values() if name in sections]
        if len(owners) == 1:
            owners[0][name] = array("Q", sorted([*owners[0][name], *offsets]))
        elif owners:
            board.ambiguous.add(name)
        elif "소속 NET 없는 Shape 제외" not in board.notes:
            board.notes.append("소속 NET 없는 Shape 제외")
    board.objects = {decode(k): v for k, v in board.objects.items()}
    board.shapes = {decode(k): dict(v) for k, v in board.shapes.items()}
    _metadata(board, meta)
    board.verify()
    return board
