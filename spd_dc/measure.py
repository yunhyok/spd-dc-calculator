"""Pair component terminals on a common NET and run partial DC measurements."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import product
from math import isfinite
from mmap import ACCESS_READ, mmap

import shapely
from scipy.spatial import QhullError

from .model import Settings, build
from .network import MODES, solve
from .spd import Board, Pin


@dataclass(frozen=True)
class Port:
    component: str
    ref: str = ""
    pins: tuple = ()
    combine: bool = False

    def groups(self, board):
        by_net = defaultdict(dict)
        selected = set(self.pins)
        for ref, nets in board.components[self.component].items():
            if self.ref and ref != self.ref:
                continue
            for net, pins in nets.items():
                use = tuple(p for p in pins if p.name in selected) if selected else pins
                if use:
                    by_net[net][ref] = use
        if self.combine:
            for net, groups in by_net.items():
                by_net[net] = {
                    self.component + " (전체)": [
                        Pin(f"{ref}.{p.name}", p.node) for ref, pins in groups.items() for p in pins
                    ]
                }
        return by_net


@dataclass
class Plan:
    net: str
    source: dict
    destination: dict
    mode: str

    def count(self):
        a = {ref: (1 if self.mode.startswith("Lumped") else len(p)) for ref, p in self.source.items()}
        b = {
            ref: (1 if self.mode.endswith("Lumped") else len(p)) for ref, p in self.destination.items()
        }
        return sum(a.values()) * sum(b.values()) - sum(a[r] * b[r] for r in a.keys() & b.keys())


def plan(board, source, destination, mode):
    if mode not in MODES:
        raise ValueError("측정 모드를 확인해 주세요.")
    a, b = source.groups(board), destination.groups(board)
    if source.component == destination.component and (source.combine or destination.combine):
        # The combined electrode already contains the other terminal's RefDes.
        b = {}
    return [Plan(n, a.get(n, {}), b.get(n, {}), mode) for n in sorted(board.nets)]


@dataclass(slots=True)
class Result:
    net: str
    src: str
    src_pin: str
    dst: str
    dst_pin: str
    ohm: float | None
    status: str


@dataclass
class Report:
    board: Board
    source: Port
    destination: Port
    mode: str
    settings: Settings
    rows: list
    stats: dict


def _groups(refs, lumped):
    for name, pins in refs.items():
        labels = [f"전체 ({len(pins)})"] if lumped and len(pins) > 1 else [p.name for p in pins]
        yield name, labels, pins


def calculate(
    board,
    source,
    destination,
    mode,
    nets,
    settings=None,
    progress=lambda percent, text: None,
    check=lambda: None,
):
    settings = settings or Settings()
    board.verify()
    requested = set(nets)
    plans = [p for p in plan(board, source, destination, mode) if p.net in requested]
    if not plans or len(plans) != len(requested):
        raise ValueError("NET 선택을 확인해 주세요.")
    report = Report(board, source, destination, mode, settings, [], {})
    with board.path.open("rb") as stream, mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
        for index, p in enumerate(plans):
            check()
            progress(int(index * 100 / len(plans)), f"{index + 1:,} / {len(plans):,}   ·   {p.net}")
            start = len(report.rows)
            try:
                if not p.count():
                    raise ValueError("서로 다른 두 RefDes의 공통 핀이 없습니다.")
                if p.count() > 10_000_000:
                    raise ValueError("단일 NET 결과 1천만 건 초과 · 핀을 나눠 주세요.")
                c = build(board, data, p.net, settings, check)
                report.stats[p.net] = (c.counts, " · ".join(sorted(c.notes)))
                for (sr, sl, sp), (dr, dl, dp) in product(
                    _groups(p.source, mode.startswith("Lumped")),
                    _groups(p.destination, mode.endswith("Lumped")),
                ):
                    if sr == dr:
                        continue
                    a = [c.nodes[pin.node] for pin in sp]
                    b = [c.nodes[pin.node] for pin in dp]
                    values = solve(c.size, c.edges, a, b, mode, check, fem=bool(c.counts["sheets"]))
                    for i, s in enumerate(sl):
                        check()
                        for j, d in enumerate(dl):
                            value = float(values[i, j])
                            ok = isfinite(value)
                            report.rows.append(
                                Result(
                                    p.net, sr, s, dr, d, value if ok else None, "OK" if ok else "OPEN"
                                )
                            )
            except (
                KeyError,
                ValueError,
                ArithmeticError,
                shapely.errors.GEOSException,
                QhullError,
            ) as e:
                del report.rows[start:]
                if isinstance(e, QhullError):
                    reason = "평면 요소를 분할할 수 없습니다. 도형과 메시 간격을 확인해 주세요."
                else:
                    reason = f"도면 참조 누락 · {e}" if isinstance(e, KeyError) else str(e)
                report.stats[p.net] = ({}, reason[:500])
                report.rows.append(Result(p.net, "", "", "", "", None, "ERROR"))
    board.verify()
    progress(100, "계산 완료")
    return report
