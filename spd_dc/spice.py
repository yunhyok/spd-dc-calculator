"""Read passive DC networks from logical .PartialCkt records, without running SPICE."""

import re
from collections import Counter
from dataclasses import dataclass, field
from math import isfinite


@dataclass(frozen=True, slots=True)
class Model:
    pins: tuple[str, ...] = ()
    edges: tuple[tuple[str, str, float, str], ...] = ()
    error: str = ""
    empty: bool = False
    nodes: frozenset[str] = frozenset()  # Top-level device nodes, including open C terminals.


@dataclass
class _Circuit:
    pins: tuple = ()
    params: dict = field(default_factory=dict)
    subs: dict = field(default_factory=dict)
    models: dict = field(default_factory=dict)
    elements: list = field(default_factory=list)
    hspice: bool = False
    error: str = ""


_SCALE = {
    "": 1,
    "t": 1e12,
    "g": 1e9,
    "meg": 1e6,
    "k": 1e3,
    "m": 1e-3,
    "u": 1e-6,
    "μ": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
    "a": 1e-18,
}
_NUMBER = re.compile(r"([+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)(meg|[tgkmuμnpfa]?)(ohms?|ω|h|f|v)?")


def _value(raw, params):
    """Only numbers and named constants. Never evaluate a model as code."""
    seen = set()
    while True:
        if (raw[:1], raw[-1:]) in (("'", "'"), ("{", "}"), ('"', '"')):
            raw = raw[1:-1]
        if raw not in params:
            break
        if raw in seen:
            raise ValueError(f"SPICE 파라미터 순환 참조 · {raw}")
        if params[raw] is None:
            raise ValueError(f"SPICE 전역 파라미터 형식 확인 필요 · {raw}")
        seen.add(raw)
        raw = params[raw]
    match = _NUMBER.fullmatch(raw)
    if match:
        value = float(match[1]) * _SCALE[match[2]]
        if isfinite(value) and (value or not re.search("[1-9]", match[1].split("e")[0])):
            return value
    raise ValueError(f"SPICE 상수 또는 단위 확인 필요 · {raw[:80]}")


def _fields(tokens):
    words, params = [], {}
    for token in tokens:
        name, sep, value = token.partition("=")
        if sep:
            if not name or not value or "=" in value:
                raise ValueError(f"SPICE 파라미터 형식 확인 필요 · {token[:80]}")
            params[name.casefold()] = value
        elif token.casefold() != "params:":
            words.append(token)
    return words, params


def _header(circuit, tokens, partial):
    words, params = _fields(tokens)
    if partial:
        kind = params.pop("type", "spd").casefold()
        if kind not in ("spd", "hspice"):
            raise ValueError(f"지원하지 않는 SPICE 형식 · {kind}")
        circuit.hspice = kind == "hspice"
        if "extnode" in params:
            words.insert(0, params.pop("extnode"))
        elif words:
            raise ValueError("ExtNode 형식 확인 필요")
    pins = tuple(word.casefold() for word in words)
    if len(set(pins)) != len(pins):
        raise ValueError("중복 SPICE 외부 핀")
    circuit.pins = pins
    circuit.params.update((key, value.casefold()) for key, value in params.items())
    return tuple(words)


def _definitions(lines, catalog=None):
    strict = catalog is not None
    root = _Circuit()
    partials = {}
    stack = [("", root)]
    for line in lines:
        line = re.split(r";|\s\$", line, maxsplit=1)[0].strip()
        if not line or line.startswith("*"):
            continue
        # Normalize assignments once, even on ExtNode lists with thousands of pins.
        fields = re.sub(r" ?= ?", "=", " ".join(line.replace(",", " ").split())).split()
        if not fields:
            continue
        key, *args = (v.casefold() for v in fields)
        partial = key == ".partialckt"
        if partial and len(stack) > 1:
            if strict:
                raise ValueError("이전 SPICE 회로가 끝나기 전에 .PartialCkt가 시작되었습니다.")
            stack[1][1].error = "끝나지 않은 SPICE 회로"
            del stack[1:]
        name, circuit = stack[-1]
        try:
            if partial or key == ".subckt":
                pool = partials if partial else circuit.subs
                name = args[0] if args else ""
                duplicate = name in pool
                pool[name] = circuit = _Circuit()
                stack.append((name, circuit))
                if not name or duplicate:
                    raise ValueError(f"중복 또는 누락된 SPICE 회로 이름 · {name}")
                if strict and sum(t.startswith("extnode=") for t in args[1:]) > 1:
                    raise ValueError("중복 SPICE ExtNode")
                pins = _header(circuit, fields[2:], partial)
                if strict and len(stack) == 2:
                    if name in catalog:
                        raise ValueError(f"중복 SPICE 회로 이름 · {name}")
                    catalog[name] = (fields[1], pins, circuit)
                    if not partial:
                        if not pins:
                            raise ValueError(f".SUBCKT 외부 핀 누락 · {name}")
                        circuit.hspice = True
            elif key in (".endpartialckt", ".endp", ".ends", ".endsubckt"):
                if strict and len(stack) == 1:
                    raise ValueError(f"시작 선언이 없는 SPICE 종료 행 · {key}")
                if len(stack) > 1:
                    stack.pop()
                    if (key in (".endp", ".endpartialckt")) != (partials.get(name) is circuit):
                        raise ValueError(f"SPICE 회로 종료 형식 확인 필요 · {name}")
                    if args and args != [name]:
                        raise ValueError(f"SPICE 회로 종료 이름 또는 옵션 확인 필요 · {name}")
            elif key == ".param":
                words, params = _fields(args)
                if words or not params:
                    raise ValueError(f".Param 형식 확인 필요 · {line[:80]}")
                circuit.params.update(params)
            elif key == ".model" and args:
                name = args[0]
                if strict and (len(args) < 2 or name in circuit.models):
                    raise ValueError(f"중복 또는 불완전한 SPICE .model · {name}")
                circuit.models[name] = "" if name in circuit.models else " ".join(args[1:])
            elif strict and key.startswith("."):
                raise ValueError(f"지원하지 않는 SPICE 명령 · {key}")
            elif strict or len(stack) > 1:
                circuit.elements.append((fields[0], args))
        except ValueError as exc:
            if strict:
                raise
            if circuit is root and key == ".param":
                # A broken override must not reuse an earlier value in an otherwise valid model.
                for token in args:
                    if "=" in token:
                        root.params[token.partition("=")[0]] = None
            circuit.error = str(exc)
    if len(stack) > 1:
        if strict:
            raise ValueError(f"끝나지 않은 SPICE 회로 · {stack[-1][0]}")
        stack[1][1].error = "끝나지 않은 SPICE 회로"
    return root, partials


def _passive(kind, tokens, params, hspice):
    words, attrs = _fields(tokens)
    if kind in attrs:
        words.append(attrs.pop(kind))
    if len(words) != 1:
        raise ValueError("R, L, C 소자값 확인 필요")
    value = _value(words[0], params)
    if value < 0:
        raise ValueError("음수 R, L, C 값")
    if kind == "r":
        scale = _value(attrs.pop("scale", "1"), params)
        multiplier = _value(attrs.pop("m", "1"), params)
        if min(scale, multiplier) <= 0:
            raise ValueError("저항 SCALE, M은 양수여야 합니다.")
        ohm = value * scale / multiplier
        if value and not ohm:
            raise ValueError("저항 수치 범위 초과")
    else:
        attrs.pop("ic", None)
        # Sigrity's native L includes 0.1 mΩ at DC unless R_0 is specified.
        ohm = _value(attrs.pop("r_0", "0" if hspice else "0.0001"), params) if kind == "l" else None
    if attrs:
        raise ValueError(f"지원하지 않는 SPICE 속성 · {next(iter(attrs))}")
    return ohm


def _switch(tokens, models, sources, params):
    if len(tokens) not in (3, 4) or (len(tokens) == 4 and tokens[3] not in ("on", "off")):
        raise ValueError("고정 제어 전압의 SW 접점만 지원")
    p, n, name = tokens[:3]
    model = re.fullmatch(r"sw\s*\((.*)\)", models.get(name, ""))
    if not model:
        raise ValueError(f"SW 접점 모델 확인 필요 · {name}")
    words, attrs = _fields(model[1].split())
    if words or attrs.keys() - {"ron", "roff", "vt", "vh"}:
        raise ValueError(f"지원하지 않는 SW 속성 · {name}")
    voltage = sources.get((p, n))
    if voltage is None:
        raise ValueError("SW 고정 제어 전압 누락 · ON/OFF 초기값만으로 판정 불가")
    offset = voltage - _value(attrs.get("vt", "0"), params)
    hysteresis = _value(attrs.get("vh", "0"), params)
    if hysteresis < 0 or abs(offset) <= hysteresis:
        raise ValueError("SW 제어 전압으로 접점 상태 판정 불가")
    state = "ron" if offset > 0 else "roff"
    if state not in attrs:
        raise ValueError(f"SW {state.upper()} 누락")
    return _value(attrs[state], params)


def _expand(root, partial, *, strict=False):
    edges = []
    nodes = set()
    count = 0

    def visit(circuit, parents, bound, overrides, prefix, active):
        nonlocal count
        if circuit.error:
            raise ValueError(circuit.error)
        if id(circuit) in active or len(active) >= 64:
            raise ValueError("SPICE 하위 회로 순환 또는 깊이 초과")
        if not circuit.elements:
            raise ValueError("SPICE 회로 내용 없음")
        params = parents[-1][0] | circuit.params | overrides
        models = parents[-1][2] | circuit.models
        scopes = (*parents, (params, circuit.subs, models))
        # Spaces cannot occur in an SPD node token. Keep each instance's internal nodes distinct.
        scope = f"x{count} " if prefix else ""

        def node(pin):
            return bound.get(pin, pin if pin == "0" else scope + pin)

        sources = {}
        controls = set()
        uses = Counter(circuit.pins)
        uses["0"] += 1  # Ground can be shared by every X instance, never the private control node.
        names = set()
        for name, args in circuit.elements:
            key = name.casefold()
            if key in names:
                raise ValueError(f"중복 SPICE 소자 · {name}")
            names.add(key)
            if key.startswith("v"):
                if len(args) not in (3, 4) or (len(args) == 4 and args[2] != "dc"):
                    raise ValueError(f"지원하지 않는 전압원 · {name}")
                p, n = args[:2]
                if p == n or (p, n) in sources:
                    raise ValueError(f"제어 전압원 연결 확인 필요 · {name}")
                voltage = _value(args[-1], params)
                sources[p, n], sources[n, p] = voltage, -voltage
            if key.startswith("s") and len(args) >= 4:
                controls.add(frozenset(args[2:4]))
            if key.startswith("x"):
                words, _ = _fields(args)
                uses.update(words[:-1])
            elif not key.startswith("k"):
                uses.update(args[:2])
        for name, args in circuit.elements:
            count += 1
            if count > 250_000:
                raise ValueError("SPICE 하위 회로 전개 한도 초과")
            kind = name[0].casefold()
            label = prefix + name
            try:
                if kind == "x":
                    words, attrs = _fields(args)
                    # Scope follows the definition, not the call site.
                    for i in reversed(range(len(scopes))):
                        if words and words[-1] in scopes[i][1]:
                            sub = scopes[i][1][words.pop()]
                            break
                    else:
                        raise ValueError("SPICE 하위 회로를 찾을 수 없음")
                    if len(words) != len(sub.pins):
                        raise ValueError("SPICE 하위 회로 핀 수 불일치")
                    if strict:
                        if "m" in attrs:
                            raise ValueError("SPICE 하위 회로의 배수 M은 지원하지 않습니다.")
                        for key in attrs:
                            if key not in sub.params:
                                raise ValueError(f"하위 회로에 선언되지 않은 파라미터 · {key}")
                    if not prefix:
                        nodes.update(words)
                    actual = dict(zip(sub.pins, map(node, words), strict=True))
                    values = {k: str(_value(v, params)) for k, v in attrs.items()}
                    visit(
                        sub,
                        scopes[: i + 1],
                        actual,
                        values,
                        label + "/",
                        active | {id(circuit)},
                    )
                    continue
                if len(args) < 3:
                    raise ValueError("SPICE 소자 형식 확인 필요")
                a, b, *tail = args
                if not prefix and kind != "k":
                    nodes.update((a, b))
                if kind in ("r", "l", "c"):
                    ohm = _passive(kind, tail, params, partial.hspice)
                elif kind == "k":
                    # Mutual inductance induces no voltage at steady current.
                    if len(tail) != 1 or not all(v.startswith("l") and v in names for v in (a, b)):
                        raise ValueError("상호 인덕턴스 연결 확인 필요")
                    if abs(_value(tail[0], params)) > 1:
                        raise ValueError("상호 인덕턴스 계수 확인 필요")
                    continue
                elif kind == "s":
                    ohm = _switch(tail, models, sources, params)
                elif kind == "v":
                    # A constant control may reference a pin, but cannot drive a passive path.
                    if (
                        not circuit.pins
                        or min(uses[a], uses[b]) != 1
                        or frozenset((a, b)) not in controls
                    ):
                        raise ValueError("절연된 SW 제어 전압원만 지원")
                    continue
                else:
                    raise ValueError("지원하지 않는 SPICE 소자")
                if ohm is not None:
                    if ohm < 0 or not isfinite(ohm) or (ohm and not isfinite(1 / ohm)):
                        raise ValueError("저항 수치 범위 초과")
                    edges.append((node(a), node(b), ohm, label))
            except ValueError as exc:
                raise ValueError(f"{name} · {exc}") from None

    visit(partial, ((root.params, root.subs, root.models),), {}, {}, "", set())
    if partial.pins and nodes.isdisjoint(partial.pins):
        raise ValueError("SPICE ExtNode와 소자 연결 노드 불일치")
    return Model(partial.pins, tuple(edges), nodes=frozenset(nodes))


def parse(lines: list[str]) -> dict[str, Model]:
    """Return one local-node DC model per .PartialCkt, retaining errors per definition."""
    root, partials = _definitions(lines)
    result = {}
    for name, circuit in partials.items():
        try:
            result[name] = _expand(root, circuit)
        except ValueError as exc:
            empty = not (circuit.elements or circuit.error or circuit.subs or circuit.models)
            result[name] = Model(circuit.pins, error=str(exc), empty=empty)
    return result


def _library(text):
    lines = []
    current = []
    for raw in text.removeprefix("\ufeff").splitlines():
        line = re.split(r";|\s\$", raw, maxsplit=1)[0].strip()
        if not line or line.startswith(("*", "$")):
            continue
        line = re.sub(r"(?i)(?<!\S)params:(?=\S)", "params: ", line)
        if line.startswith("+"):
            if not current or len(line) == 1:
                raise ValueError("SPICE 이어쓰기 행 확인 필요")
            current.append(line[1:].strip())
        else:
            if current:
                lines.append(" ".join(current))
            current = [line]
    if current:
        lines.append(" ".join(current))
    if lines and lines[-1].casefold() == ".end":
        lines.pop()
    catalog = {}
    root, _ = _definitions(lines, catalog)
    if catalog and root.elements:
        raise ValueError(f"회로 선언 밖에 SPICE 소자가 있습니다 · {root.elements[0][0]}")
    return root, catalog


def headers(text: str) -> list[tuple[str, tuple[str, ...]]]:
    """Selectable top-level definitions in source order, preserving display spelling."""
    _, catalog = _library(text)
    return [(name, pins) for name, pins, _ in catalog.values()]


def convert(text: str, pins: tuple[str, ...], name: str = "") -> Model:
    """Bind a manual body by name or a library definition by explicit board pin order."""
    if not pins or any(not p or re.search(r"[\s,=;]", p) for p in pins):
        raise ValueError("PCB 핀 이름을 확인해 주세요.")
    pins = tuple(p.casefold() for p in pins)
    if len(set(pins)) != len(pins):
        raise ValueError("중복 PCB 핀")
    root, catalog = _library(text)
    if name:
        if name.casefold() not in catalog:
            raise ValueError(f"SPICE 회로를 찾을 수 없습니다 · {name}")
        _, _, circuit = catalog[name.casefold()]
    elif len(catalog) > 1:
        raise ValueError("라이브러리에 회로가 여러 개입니다. 적용할 회로를 선택해 주세요.")
    elif catalog:
        _, _, circuit = next(iter(catalog.values()))
    else:
        circuit, root = root, _Circuit()
    if not circuit.pins:
        circuit.pins = pins
    if len(circuit.pins) != len(pins):
        raise ValueError(f"핀 수 불일치 · SPICE {len(circuit.pins)}개 · PCB {len(pins)}개")
    model = _expand(root, circuit, strict=True)
    mapping = dict(zip(model.pins, pins, strict=True))
    if len(model.nodes.intersection(mapping)) < min(2, len(pins)):
        raise ValueError("SPICE 소자의 연결 노드와 외부 핀 이름을 확인해 주세요.")
    if circuit.hspice and "0" not in mapping and any("0" in (a, b) for a, b, _, _ in model.edges):
        raise ValueError("SPICE 공통 접지 0을 외부 핀으로 명시해 주세요.")
    # A board pin can spell the same as an internal node. Never merge them during remapping.
    for pin in set(pins).difference(mapping):
        mapping[pin] = "internal " + pin
    edges = tuple((mapping.get(a, a), mapping.get(b, b), r, label) for a, b, r, label in model.edges)
    return Model(pins, edges, nodes=frozenset(mapping.get(n, n) for n in model.nodes))
