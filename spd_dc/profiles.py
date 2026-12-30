"""Validated, drawing-specific model assignments. Never write the SPD or a vendor library."""

import json
import os
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import preferences, spice

ROLES = ("일반", "Relay", "Switch")
MAX_BYTES = 64 * 1024**2


@dataclass(frozen=True)
class State:
    label: str
    text: str = ""
    name: str = ""  # selected definition in a multi-model file
    order: tuple = ()  # board pins in the order of the model's ports
    source: str = "input"  # input / spd
    opened: bool = False  # Keep the model available when the user re-enables it.

    def __post_init__(self):
        if self.source not in ("input", "spd") or type(self.opened) is not bool:
            raise ValueError("모델 종류와 개방 여부를 확인하세요.")
        if not isinstance(self.order, (tuple, list)) or not all(isinstance(p, str) for p in self.order):
            raise ValueError("도면 핀 순서가 올바르지 않습니다.")
        object.__setattr__(self, "order", tuple(self.order))


@dataclass(frozen=True)
class Device:
    role: str
    states: tuple[State, ...]
    fixed: dict = field(default_factory=dict)  # RefDes -> state name; absent means sweep


def pin_order(refs, original):
    if original and original.pins:
        return original.pins
    return tuple(
        dict.fromkeys(
            p.name.casefold() for nets in refs.values() for pins in nets.values() for p in pins
        )
    )


def models(device, refs, original):
    """Compile each state once for the component, even when it has thousands of RefDes."""
    if device.role not in ROLES or not isinstance(device.fixed, dict):
        raise ValueError("부품 역할과 고정 상태를 확인하세요.")
    if device.role == "일반":
        if len(device.states) != 1 or device.fixed:
            raise ValueError("일반 부품에는 모델 하나만 지정하세요.")
    elif len(device.states) < 2:
        raise ValueError("Relay와 Switch는 서로 다른 이름의 상태가 2개 이상 필요합니다.")
    pins = pin_order(refs, original)
    connected = {p.name.casefold() for nets in refs.values() for group in nets.values() for p in group}
    if not pins or not connected.issubset(pins):
        raise ValueError("도면의 ExtNode와 .Connect 핀을 확인하세요.")
    result = {}
    labels = set()
    for state in device.states:
        label = state.label
        if (
            not isinstance(label, str)
            or not 1 <= len(label) <= 64
            or label.strip() != label
            or not label.isprintable()
            or label == "모든 조합"
            or any(c in label for c in "=·[]")
            or label.casefold() in labels
        ):
            raise ValueError(
                "상태 이름은 중복 없이 1~64자로 지정하세요. ‘모든 조합’과 = · [ ] 기호는 사용할 수 없습니다."
            )
        labels.add(label.casefold())
        if not isinstance(state.name, str) or not isinstance(state.text, str):
            raise ValueError("SPICE 모델 형식을 확인하세요.")
        if state.opened:
            model = spice.Model(pins)
        elif state.source == "spd":
            model = original
            if not model or model.error or model.empty:
                reason = model.error if model else "SPICE 모델 없음"
                raise ValueError(f"{label} · SPD 원본 사용 불가 · {reason}")
        else:
            order = state.order or pins
            if len(order) != len(pins) or {p.casefold() for p in order} != set(pins):
                raise ValueError(f"{label} · 도면 핀을 중복 없이 한 번씩 지정하세요.")
            try:
                model = spice.convert(state.text, tuple(order), state.name)
            except ValueError as exc:
                raise ValueError(f"{label} · {exc}") from None
        result[label] = model
    if any(k not in refs or v not in result for k, v in device.fixed.items()):
        raise ValueError("고정한 RefDes와 상태 이름을 확인하세요.")
    return result


def applied(board, assignments):
    """Keep old reports immutable and invalidate the board's cached topology."""
    if assignments.keys() - board.components.keys():
        raise ValueError("도면에 없는 부품의 모델이 있습니다.")
    snapshot = {
        k: replace(v, states=tuple(v.states), fixed=v.fixed.copy()) for k, v in assignments.items()
    }
    updated = replace(board, assignments=snapshot)
    if assignments:
        _ = updated.topology
    return updated


def example(board):
    """Two independent branches of FullPath.spd, including the open/open case."""
    on = State("ON", source="spd")
    off = State("OFF", "Rcoil 1 8 500\nCopen 3 2 1p")
    return applied(
        board,
        {
            "RELAY": Device("Relay", (on, off)),
            "R70": Device("Switch", (on, State("OFF", opened=True))),
        },
    )


def _filename(board):
    identity = json.dumps([os.path.normcase(str(board.path)), *board.stamp])
    return preferences.home() / "models" / (sha256(identity.encode()).hexdigest() + ".json")


def save(board):
    board.verify()
    target = _filename(board)
    data = {key: asdict(device) for key, device in board.assignments.items()}
    encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_BYTES:
        raise ValueError("도면별 모델 저장 한도 64 MiB 초과 · 불필요한 회로 정의를 줄이세요.")
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(dir=target.parent, delete=False)
    spare = Path(temp.name)
    try:
        with temp:
            temp.write(encoded)
        spare.replace(target)
    finally:
        spare.unlink(missing_ok=True)


def restore(board):
    target = _filename(board)
    try:
        with target.open("rb") as stream:
            encoded = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return board
    if len(encoded) > MAX_BYTES:
        raise ValueError("저장한 모델의 크기가 64 MiB를 초과합니다.")
    try:
        data = json.loads(encoded)
        assignments = {
            name: Device(item["role"], tuple(State(**s) for s in item["states"]), item["fixed"])
            for name, item in data.items()
        }
        return applied(board, assignments) if assignments else board
    except (AttributeError, TypeError, KeyError, RecursionError, ValueError) as exc:
        raise ValueError(f"저장한 모델 설정을 읽을 수 없습니다.\n{target}\n{exc}") from None
