"""Read-only SPD index. Keep only byte offsets for the large geometry sections."""

import re
from array import array
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import cached_property, lru_cache
from math import inf, isfinite, log, radians, tan
from mmap import ACCESS_READ, mmap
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
_PIN = re.compile(r"(?:\S+\.)?(Node[^:\s]+)(?::{1,2}([^:\s]\S*))?(?=\s|$)", re.IGNORECASE)
_SIGNED_PIN = re.compile(rb"\+[ \t]+(?:\S+\.)?node[^:\s]+(?=[:\s]|$)", re.IGNORECASE)
_NODE_NAME = re.compile(rb"\s*(node[^:\s]+)", re.IGNORECASE)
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


# A name from its first byte outside ASCII to its end. What ends a name is blank space, a character
# that the guide keeps out of names (16.6, page 5: space, =, comma, { }, :: and !!), the quote
# around a value, or a mark at which a row of the .NetList is cut (-> and ||). None of them is part
# of a character in UTF-8 or in CP949, and the ASCII before the first such byte reads the same in
# both. The name of a package ends before the .Node that _PIN takes from "$Package.Node": a Node
# is the same after it as on its own row. The repeats give nothing back, which keeps the memory
# of a match from growing with the length of a name.
_FOREIGN = re.compile(
    rb"[\x80-\xff]"
    rb'(?:[^\s=,{}":!.|-]++|:(?!:)|!(?!!)|-(?!>)|\|(?!\|)|\.(?![Nn][Oo][Dd][Ee]))*+'
)
# Blank space outside ASCII, such as U+00A0. str.split() and \s cut at it and bytes.split() does not.
_BLANK = re.compile(r"[^\S\x00-\x7f]")
# A backslash that the drawing itself wrote before what would read as a byte spelled by decode().
# In either case of the letters: the names of materials are compared without regard to it.
_WRITTEN = re.compile(rb"\\(?=(?:x5c)*x[89a-f][0-9a-f])", re.IGNORECASE)
# The guide allows a name 255 characters, which are at most this many bytes.
_LONGEST = 4 * 255


def _spelled(found):
    return "".join(f"\\x{byte:02x}" for byte in found[0].encode("utf-8"))


def _utf8(raw):
    """UTF-8 for the bytes of a name that is not ASCII."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    try:
        other = raw.decode("cp949")
    except UnicodeDecodeError:
        if text is not None:
            return raw
        # Neither. What is UTF-8 in it stays, and every other byte is spelled as \xhh. So are the
        # bytes of blank space outside ASCII: text is cut into words there, and the rows, which
        # are indexed by their bytes, are not.
        return _BLANK.sub(_spelled, raw.decode("utf-8", "backslashreplace")).encode("utf-8")
    # Both read a few names, and UTF-8 goes first. Where one of the two would put blank space into
    # the name (the syllable c2 a0 of CP949 is U+00A0 in UTF-8), the name is read as its whole
    # line was read before, so that the line is cut into the same words.
    if text is None or _BLANK.search(text) or _BLANK.search(other):
        return other.encode("utf-8")
    return raw


_known = lru_cache(maxsize=4096)(_utf8)  # A drawing repeats few names on many lines.


def _respelled(found):
    raw = found[0]
    return _known(raw) if len(raw) <= _LONGEST else _utf8(raw)


def decode(line):
    r"""Text of a line or of a name. No sequence of bytes is refused.

    The guide calls the file ASCII and says nothing of other bytes. A line that is UTF-8 is read
    as that. Any other line is read name by name: UTF-8, else CP949, else UTF-8 with each byte
    that is neither, and blank space outside ASCII, spelled as \xhh. A name is therefore the same
    text on every line, whatever else the line holds, and names of different bytes are different
    texts. Two exceptions: a text that is spelled in UTF-8 here and in CP949 there is one name,
    and a name in which one of the two would read blank space is CP949 on a line that is not
    UTF-8 (see _utf8).

    The spelling is plain text for the tables, the log, the settings and Excel. A surrogate
    escape is none of that: Qt drops it and UTF-8 refuses it. Latin-1 would give a byte the text
    that UTF-8 gives to two others. To keep \xhh from being the text of anything else, a
    backslash that the drawing itself wrote before such a group is spelled \x5c.
    """
    if 92 in line:  # a backslash
        line = _WRITTEN.sub(rb"\\x5c", line)
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        return _FOREIGN.sub(_respelled, line).decode("utf-8")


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


def width_um(metres):
    """Match equivalent SPD units at the same 1 pm resolution as trace junctions."""
    return round(metres * 1e6, 6)


@dataclass
class Layer:
    z: float
    thickness: float
    attrs: dict
    trace_angle: float | None = None  # None distinguishes an absent setting from an explicit 90°.

    def trace_widths(self, trace, finish=None):
        """Wide faces in metres, and whether the SPD default supplied the drawn start."""
        raw = trace.get("width", self.attrs.get("width"))
        start = number(raw) if raw is not None else 100 * 1e-6
        end = number(trace["endingwidth"]) if "endingwidth" in trace else start
        if min(start, end) <= 0:
            raise ValueError("배선 폭은 양수여야 합니다.")
        if finish:
            # Look up both original ends independently, even when a new width is also a key.
            start = finish.get(width_um(start), start)
            end = finish.get(width_um(end), end)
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
class ContactIndex:
    """Width-independent input to the assignment of unlabelled copper."""

    sections: dict
    shapes: dict
    notes: list
    objects: dict = field(default_factory=dict)
    widths: set = field(default_factory=set)
    finish: dict = field(default_factory=dict)


@dataclass
class Board:
    path: Path
    stamp: tuple
    nets: dict = field(default_factory=dict)
    inactive: set = field(default_factory=set)
    components: dict = field(default_factory=dict)  # Component -> RefDes -> NET -> pins
    terminals: dict = field(default_factory=dict)  # NET -> Node names of its component pins
    layers: dict = field(default_factory=dict)
    # From the top down: (conductor layer or None, thickness, relative permittivity of a Medium or None)
    stack: list = field(default_factory=list)
    solids: dict = field(default_factory=dict)  # Shape section -> NET -> rows that add copper
    pads: dict = field(default_factory=dict)
    metals: dict = field(default_factory=dict)
    dielectrics: dict = field(default_factory=dict)  # model -> (frequency in MHz, permittivity) rows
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
    contacts: ContactIndex | None = None
    spice_lines: list = field(default_factory=list)
    connect_options: dict = field(default_factory=dict)  # (Component, RefDes) -> .Connect attributes
    placements: dict = field(default_factory=dict)  # RefDes -> mounting layer
    assignments: dict = field(default_factory=dict)  # Component -> user models for this drawing only

    @cached_property
    def topology(self):
        from .paths import Topology

        return Topology(self)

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

    def trace_widths_um(self, progress=lambda percent, text: None):
        """Index only the widths used by traces, on demand, without retaining the nodes."""
        self.verify()
        widths = set()
        layer = next(iter(self.layers.values()))
        varying = len({s.attrs.get("width") for s in self.layers.values()}) > 1
        total = sum(map(len, self.objects.values()))
        done = 0

        def collect(spec, attrs):
            try:
                start, end, _ = spec.trace_widths(attrs)
            except ValueError:
                return  # The solver will report an invalid trace on its own NET.
            widths.update((width_um(start), width_um(end)))

        with self.path.open("rb") as stream, mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
            for offsets in self.objects.values():
                inherited = set()
                for k, pos in enumerate(offsets):
                    if (done + k) % 32768 == 0:
                        progress(100 * (done + k) / total, "도면 선폭 확인 중")
                    if not data[pos : pos + 32].lstrip().lower().startswith(b"trace"):
                        continue
                    a = attributes(record(data, pos))
                    if varying and "width" not in a:
                        inherited.add(a.get("startingnode", "").partition("::")[0])
                        if "endingwidth" in a:
                            collect(layer, {"width": a["endingwidth"]})
                    else:
                        collect(layer, a)
                if inherited:
                    for k, pos in enumerate(offsets):
                        if k % 32768 == 0:
                            progress(100 * (done + len(offsets)) / total, "층별 선폭 확인 중")
                        if not data[pos : pos + 32].lstrip().lower().startswith(b"node"):
                            continue
                        line = record(data, pos)
                        name = line.split(None, 1)[0].partition("::")[0]
                        if name in inherited:
                            spec = self.layers.get(attributes(line).get("layer"))
                            if spec:
                                collect(spec, {})
                            inherited.remove(name)
                            if not inherited:
                                break
                done += len(offsets)
        self.verify()
        progress(100, "도면 선폭 확인 완료")
        return sorted(widths)


def stamp(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


def _permittivity(board, attrs):
    """Relative permittivity of a Medium, or None where the drawing does not tell it."""
    try:
        value = number(attrs["permittivity"])
    except (KeyError, ValueError):
        rows = board.dielectrics.get(attrs.get("material", "").casefold())
        if not rows:
            return None
        # A table by frequency: the row nearest 1 GHz.
        value = min(rows, key=lambda row: abs(log(row[0] / 1000)) if row[0] > 0 else inf)[1]
    return value if value >= 1 else None


def _metadata(board, block):
    depth = 0.0
    angles = {}
    unqualified = defaultdict(list)
    metal = pad = pad_layer = pins = None
    group = None
    table = None  # rows of a .DielectricModel, up to the first line that is not two numbers
    for line in block:
        parts = line.split()
        key = parts[0].lower()
        if table is not None:
            try:
                table.append((number(parts[0]), number(parts[1])))
                continue
            except (ValueError, IndexError):
                table = None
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
                options = attributes(line)
                if options:
                    board.connect_options[component, ref] = options
            elif key in (".endc", ".endconnect"):
                pins = None
            elif pins is not None:
                for node, net in _PIN.findall(line[len(parts[0]) :]):
                    pin = Pin(parts[0], node)
                    if not net:
                        unqualified[node].append((pins, pin))
                        continue
                    pins.setdefault(net, []).append(pin)
                    board.terminals.setdefault(net, set()).add(node)
                    board.nets.setdefault(net, "Signal")
            elif key == ".component" and len(parts) >= 2:
                attrs = attributes(line)
                board.placements[parts[1]] = attrs.get("startlayer", attrs.get("attachlayer", ""))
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
            elif key == ".dielectricmodel":
                if len(parts) > 1:
                    board.dielectrics[parts[1].casefold()] = table = []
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
                board.stack.append((None if key.startswith("medium") else parts[0], t, a))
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
    # A .Material section may follow the layers that name its models.
    board.stack = [(name, t, None if name else _permittivity(board, a)) for name, t, a in board.stack]
    return unqualified


def _resolve_pins(board, pending, unnamed, progress):
    """An unqualified reference can be an NC pad or a package Node with a unique NET."""
    with board.path.open("rb") as stream, mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
        for offset in unnamed:
            if match := _NODE_NAME.match(data, offset):
                pending.pop(decode(match[1]), None)
            if not pending:
                return
        found = {}
        done = 0
        for net, offsets in board.objects.items():
            for offset in offsets:
                if done % 100_000 == 0:
                    progress(90, "NET 표기가 없는 핀의 Node 확인")
                done += 1
                match = _NODE_NAME.match(data, offset)
                if not match:
                    continue
                node = decode(match[1])
                if node in pending:
                    if node in found and found[node] != net:
                        raise ValueError(f"여러 NET에 있는 Node · .Connect에 NET 지정 필요 · {node}")
                    found[node] = net
        for node, references in pending.items():
            if node not in found:
                board.notes.append(f"NET 표기와 대응 Node가 없는 핀 · {node}")
                continue
            net = found[node]
            for pins, pin in references:
                pins.setdefault(net, []).append(pin)
            board.terminals.setdefault(net, set()).add(node)
            board.nets.setdefault(net, "Signal")


def _joined(first, second):
    return array("Q", sorted([*first, *second]))


def scan(path, progress=lambda percent, text: None):
    path = Path(path).resolve()
    board = Board(path, stamp(path))
    size = board.stamp[0]
    meta = []
    unassigned = defaultdict(list)
    adding = defaultdict(lambda: defaultdict(lambda: array("Q")))
    unnamed = array("Q")
    solids = set()
    skipped = defaultdict(Counter)
    pos = next_update = 0
    shape = section = None
    continuing = None
    package = tabled = False
    partial = False
    subcircuits = 0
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
            # Blank space that text strips and bytes do not, such as U+00A0 or U+3000, is a blank line.
            if not 32 < line[0] < 127 and not decode(line).strip():
                continue
            if line.startswith(b"+") and _continues(line, section):
                if continuing is not None:
                    continuing[-1] += " " + decode(line[1:]).strip()
                continue
            continuing = None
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
                        if not token.endswith(b"-"):
                            adding[shape][net].append(off)
                    else:
                        unassigned[shape].append(off)
                        if not token.endswith(b"-"):
                            solids.add(shape)
                continue
            if section is None and (partial or subcircuits or line.startswith(b".")):
                key = line.split(None, 1)[0].lower()
                if key == b".partialckt":
                    partial, subcircuits = True, 0
                elif key == b".subckt":
                    subcircuits += 1
                # A malformed model must not swallow the package or its pin table.
                if key in (b".connect", b".package", b".netlist", b".component", b".end"):
                    partial, subcircuits = False, 0
                if partial or subcircuits or key in (b".param", b".model"):
                    continuing = board.spice_lines
                    continuing.append(decode(line).strip())
                    if key in (b".endpartialckt", b".endp"):
                        partial, subcircuits = False, 0
                    elif key in (b".ends", b".endsubckt") and subcircuits:
                        subcircuits -= 1
                    continue
            if section is None and line[:5].lower().startswith((b"node", b"trace", b"via")):
                token = line.split(None, 1)[0]
                net = token.partition(b"::")[2]
                if not net and token.lower().startswith((b"trace", b"via")):
                    attached = set(re.findall(rb"(?i)node[^\s:]+::([^\s]+)", line))
                    if len(attached) > 1:  # The two ends may spell one NET in two ways.
                        attached = set({decode(name): name for name in attached}.values())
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
                if len(line.split()) < 2:
                    raise ValueError("SPD 형식 확인 필요 · 이름 없는 .Shape")
                shape = decode(line.split()[1])
                continue
            if key in (b".connect", b".netlist", b".metalmodel", b".padstackdef"):
                section = key
            # The rows of a dielectric model run to the next command.
            if key[:1] == b"." and key[1:2].isalpha():
                tabled = key == b".dielectricmodel"
            if (
                section
                or tabled
                or key in (b".package", b".temp", b".trapezoidaltraceangle", b".component")
                or key.startswith((b"signal", b"plane", b"medium", b"patch"))
            ):
                meta.append(decode(line).strip())
                continuing = meta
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
    # A NET whose name is UTF-8 on some lines and CP949 on others is one NET. Keep the rows of
    # both spellings, in the order of the drawing.
    objects, shapes = {}, {}
    for raw, offsets in board.objects.items():
        net = decode(raw)
        objects[net] = _joined(objects[net], offsets) if net in objects else offsets
    for raw, sections in board.shapes.items():
        own = shapes.setdefault(decode(raw), {})
        for name, offsets in sections.items():
            own[name] = _joined(own[name], offsets) if name in own else offsets
    board.objects, board.shapes = objects, shapes
    for name, nets in adding.items():
        own = board.solids[name] = {}
        for raw, offsets in nets.items():
            net = decode(raw)
            own[net] = _joined(own[net], offsets) if net in own else offsets
    board.skipped = {net: dict(kinds) for net, kinds in skipped.items()}
    pending = _metadata(board, meta)
    if pending:
        _resolve_pins(board, pending, unnamed, progress)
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
