"""Pair component terminals for copper-only or complete PCB network measurements."""

import multiprocessing
import os
import threading
import time
import traceback
from collections import defaultdict
from dataclasses import dataclass, field, replace
from itertools import islice
from math import isfinite
from mmap import ACCESS_READ, mmap

import numpy as np
import shapely
from scipy.spatial import QhullError

from . import gpu, large, paths
from .model import ANALYSIS_MODES, Settings, build
from .network import MODES, solve, superlu
from .resources import Performance, Team, cores, limits, scarce, serial, workers
from .route import Impedance, Length, mm
from .spd import Board, Pin

POOL_SECONDS = 4.0  # estimated work from which NETs are measured in worker processes
JOB_SECONDS = 1.0  # least estimated work per worker process
READY_SECONDS = 120.0  # time for the first worker process to start
ROW_SECONDS = 1e-6  # time to list one result
PATH_RECORDS = 1_000_000  # copper networks and device elements across a complete PCB batch
MAX_CASES = 100_000  # NET pairs including independent relay states
MEMORY = "메모리 부족 · 메시 간격을 늘리거나 병렬 작업 수를 줄여 주세요."
LOST = "작업 프로세스가 비정상 종료되었습니다. 메모리가 부족할 수 있습니다."
NO_LENGTH = "길이 미산출 · 두 핀이 배선과 비아만으로는 이어지지 않음 (구리면 경유)"
ROUTES = 1_000_000  # rows, plus searches times objects, of a NET with many pins that still has lengths


class _NoCrew(Exception):
    """Worker processes cannot be started here."""


@dataclass(frozen=True)
class Port:
    component: str | tuple[str, ...]
    ref: str = ""
    pins: tuple = ()
    combine: bool = False

    def __post_init__(self):
        if isinstance(self.component, str):
            return
        names = self.component
        if (
            not isinstance(names, tuple)
            or len(names) < 2
            or not all(isinstance(name, str) and name for name in names)
            or len(set(names)) != len(names)
            or self.ref
            or self.pins
            or self.combine
        ):
            raise ValueError("복수 Component는 서로 다른 두 개 이상의 전체 연결 핀을 선택하세요.")

    @property
    def multiple(self):
        return isinstance(self.component, tuple)

    @property
    def names(self):
        return self.component if self.multiple else (self.component,)

    @property
    def label(self):
        return " + ".join(self.names)

    def connections(self, board):
        """Keep the physical pin identity until a NET and an electrical mode are known."""
        selected = set(self.pins)
        for component in self.names:
            if component not in board.components:
                raise ValueError(f"도면에 없는 Component · {component}")
            for ref, nets in board.components[component].items():
                if self.ref and ref != self.ref:
                    continue
                for net, pins in nets.items():
                    use = tuple(p for p in pins if p.name in selected) if selected else pins
                    if use:
                        yield component, ref, net, use

    def groups(self, board, lumped=True):
        by_net = defaultdict(dict)
        active = defaultdict(dict)
        for name, ref, net, pins in self.connections(board):
            if self.multiple:
                if lumped:
                    active[net][name] = None
                # SPD identifiers contain no spaces. Keep equal RefDes in different components distinct.
                ref = f"{name} / {ref}"
            by_net[net][ref] = pins
        for net, names in active.items():
            groups = by_net[net]
            if len(groups) > 1:
                # The original pins remain available for the audit sheet. No need to copy every pad.
                label = " + ".join(names) + (" (전체)" if len(names) == 1 else "")
                by_net[net] = {label: [p for pins in groups.values() for p in pins]}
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
    conflict: str = ""
    path: paths.Path | None = None

    @property
    def nets(self):
        return self.path.nets if self.path else (self.net,)

    def count(self):
        if self.conflict:
            return 0
        a = {ref: (1 if self.mode.startswith("Lumped") else len(p)) for ref, p in self.source.items()}
        b = {
            ref: (1 if self.mode.endswith("Lumped") else len(p)) for ref, p in self.destination.items()
        }
        return sum(a.values()) * sum(b.values()) - sum(a[r] * b[r] for r in a.keys() & b.keys())

    def terminals(self):
        def summary(groups):
            text = ", ".join(islice(groups, 6))
            return text if len(groups) <= 6 else f"{text} 외 {len(groups) - 6:,}개"

        return f"입력   {summary(self.source)}\n출력   {summary(self.destination)}"


def plan(board, source, destination, mode, *, full=False, all_pairs=False, pairs=None):
    if mode not in MODES:
        raise ValueError("측정 모드를 확인해 주세요.")
    a = source.groups(board, mode.startswith("Lumped"))
    b = destination.groups(board, mode.endswith("Lumped"))
    conflicts = {}
    if source.multiple or destination.multiple:
        common = set(source.names).intersection(destination.names)
        if common:
            # A multi-component port includes every pin. Check only the other side's selected pins.
            other = destination if source.multiple else source
            for name, ref, net, _ in other.connections(board):
                if name in common:
                    conflicts[net] = f"입출력에 같은 핀 포함 · {name} / {ref}"
    elif source.component == destination.component and (source.combine or destination.combine):
        # The combined electrode already contains the other terminal's RefDes.
        b = {}
    if not full:
        return [
            Plan(n, a.get(n, {}), b.get(n, {}), mode, conflicts.get(n, "")) for n in sorted(board.nets)
        ]

    if pairs is None:
        connected = board.topology.connected
        targets = defaultdict(list)
        for net in sorted(b):
            targets[connected[net]].append(net)
        every = all_pairs or len(a) == len(b) == 1
        pairs = ((s, d) for s in sorted(a) for d in (b if every else targets[connected[s]]))
    result = []
    for s, d in pairs:
        if s not in a or d not in b:
            raise ValueError("입력 및 출력 NET 선택을 확인해 주세요.")
        if len(result) >= MAX_CASES:
            raise ValueError("NET 조합 10만 건 초과 · RefDes 또는 핀을 선택해 범위를 줄여 주세요.")
        pair = paths.Path(s, d)
        conflict = conflicts.get(s, "") if s == d else ""
        result.append(Plan(pair.label, a[s], b[d], mode, conflict, pair))
    return result


@dataclass(slots=True)
class Result:
    net: str
    src: str
    src_pin: str
    dst: str
    dst_pin: str
    ohm: float | None
    status: str
    length: Length | None = None  # of the shortest drawn way between the two terminals, in metres
    impedance: Impedance | None = None  # of the traces of that way, in ohms


@dataclass
class Report:
    board: Board
    source: Port
    destination: Port
    mode: str
    settings: Settings
    rows: list
    stats: dict
    seconds: float = 0.0  # time the calculation took
    workers: int = 1  # worker processes that shared it
    gpu: int = 0  # NETs with a verified GPU solve
    paths: dict = field(default_factory=dict)  # NET pair -> included copper and device blocks

    @property
    def switching(self):
        return any(path.states for path in self.paths.values())


def _groups(refs, lumped):
    for name, pins in refs.items():
        labels = [f"전체 ({len(pins)})"] if lumped and len(pins) > 1 else [p.name for p in pins]
        yield name, labels, pins


def _solves(p):
    """Factorizations and upper bound on current injections before merging coincident pins."""
    if p.mode == MODES[0]:
        return p.count(), p.count()
    if p.mode == MODES[3]:
        return 1, sum(map(len, p.source.values())) + sum(map(len, p.destination.values())) - 1
    groups, pins = (p.source, p.destination) if p.mode == MODES[1] else (p.destination, p.source)
    return sum(len(pins) > int(ref in pins) for ref in groups), p.count()


def _workload(p):
    factors, drives = _solves(p)
    return 1 + 0.3 * max(0, factors - 1) + 0.005 * max(0, drives - factors)


def _weight(board, p, settings):
    """Rough seconds of work for one NET, for the order of the work and the progress display."""
    if p.path and p.path.error:
        return 0.001
    records = sum(len(board.objects.get(n, ())) for n in p.nets)
    outlines = sum(len(q) for n in p.nets for q in board.shapes.get(n, {}).values())
    if not p.count() or p.count() > 10_000_000:
        return 0.001
    seconds = 0.002 + 8e-6 * records + 2e-7 * p.count()
    if outlines:
        # A finer background costs less on graded meshes. Exact areas arrive with the outlines.
        density = min(50, 0.175 / settings.pitch_mm) ** (0.65 if settings.adaptive else 1.35)
        seconds += 0.05 + (4e-4 * records + 1e-3 * outlines) * (0.5 + 0.5 * density)
    return seconds * _workload(p)


def _processes(board, plans, weights, size, requested):
    """Leave shared threads for a dominant multilayer NET from the first outline onwards."""
    work = sum(weights)
    count = min(workers(len(plans), requested), max(1, int(work / JOB_SECONDS)))
    biggest = max(range(len(plans)), key=weights.__getitem__)
    if not requested and weights[biggest] > work / 2:
        layers = board.shapes.get(plans[biggest].net, {})
        if len(layers) > 1 and sum(map(len, layers.values())) >= 4096:
            count = min(count, size - min(size // 3, len(layers) - 1))
    return count


def _ends(refs, lumped):
    """Nodes of the pins of each terminal of one side, in the order of the rows of _groups."""
    return [
        nodes
        for pins in refs.values()
        for nodes in (
            [tuple(pin.node for pin in pins)]
            if lumped and len(pins) > 1
            else [(pin.node,) for pin in pins]
        )
    ]


def _route(board, p):
    """The terminals of a NET on either side, for the lengths of the ways between them, or None.

    The group of the NET in the net list of the drawing does not count: a signal that was moved
    to the power NETs for a resistance measurement in PowerDC is still drawn as a route. A NET
    with one pin on either side always has a length. One with more pins has them while its rows
    and the searches of its objects fit ROUTES, which leaves out a plane with hundreds of pins.
    """
    sides = (
        _ends(p.source, p.mode.startswith("Lumped")),
        _ends(p.destination, p.mode.endswith("Lumped")),
    )
    work = p.count() + min(map(len, sides)) * len(board.objects.get(p.net, ()))
    return sides if _single(sides) or work <= ROUTES else None


def _single(sides):
    return all(len(side) == 1 == len(side[0]) for side in sides)


def _spans(groups):
    """Where the rows of each group are in the table of lengths."""
    spans, at = {}, 0
    for name, labels, _ in groups:
        spans[name] = slice(at, at + len(labels))
        at += len(labels)
    return spans


def _measure(board, data, p, settings, check, team, limit, device, progress, log):
    """What was measured of one NET.

    Its statistics and remarks, the resistances between each pair of its terminal groups, and
    beside each of those the lengths of the ways between its terminals, where they were asked for.
    """
    share = (0.7 if any(board.shapes.get(n) for n in p.nets) else 0.8) / _workload(p)
    common = dict(
        check=check,
        team=team,
        limit=limit,
        progress=lambda part: progress(share * part),
        log=log,
        lumped=p.mode == MODES[0],
    )
    if p.path:
        route = None
        c = paths.assemble(board, data, p.path, settings, **common)
    else:
        route = _route(board, p)
        c = build(board, data, p.net, settings, route=route, **common)
    single = bool(route) and _single(route)
    if log:
        ways = [way for row in c.length or () for way in row if way]
        rated = [ohm for _, ohm in ways if ohm]
        log(
            f"행렬 풀이 시작 · 정점 {c.size:,} · 삼각형 {c.counts['triangles']:,}"
            f" · 적응형 {c.counts['adaptive_sheets']:,}면 · 4단자 {c.counts['local_cells']:,}개"
            f" · 경사층 Trace {c.counts['angled_traces']:,}개"
            + (f" · 길이 {mm(ways[0][0].total):.10g} mm" if single and ways else "")
            + (f" · 길이 {len(ways):,}건" if ways and not single else "")
            + (f" · 특성 임피던스 {rated[0].ohm:.4g} Ω" if single and rated else "")
            + (f" · 특성 임피던스 {len(rated):,}건" if rated and not single else "")
        )
    lumped = p.mode.startswith("Lumped"), p.mode.endswith("Lumped")

    def measured(blocks):
        # Copper of the NET joins the two pins where the traces and vias alone do not.
        joined = blocks and all(np.isfinite(block[4]).all() for block in blocks)
        if single and not (c.length and c.length[0][0]) and joined:
            c.notes.add(NO_LENGTH)
        lengths = None
        if c.length:
            rows, columns = _spans(source), _spans(destination)
            lengths = [[row[columns[dr]] for row in c.length[rows[sr]]] for sr, _, dr, _, _ in blocks]
        return c.counts, " · ".join(sorted(c.notes)), blocks, lengths

    source = [
        (name, labels, [c.nodes[(p.path.start, pin.node) if p.path else pin.node] for pin in pins])
        for name, labels, pins in _groups(p.source, lumped[0])
    ]
    destination = [
        (name, labels, [c.nodes[(p.path.end, pin.node) if p.path else pin.node] for pin in pins])
        for name, labels, pins in _groups(p.destination, lumped[1])
    ]
    if c.graph is not None:
        groups = [(a, b) for a in source for b in destination if a[0] != b[0]]
        resistances = large.measure(
            c.graph,
            [(a[2], b[2]) for a, b in groups],
            team,
            device,
            c.notes,
            check,
            lambda part: progress(share + (1 - share) * part),
            log,
            coarse_mesh=settings.analysis == "standard",
            weak=c.weak,
        )
        blocks = [
            (a[0], a[1], b[0], b[1], np.array([[r]]))
            for (a, b), r in zip(groups, resistances, strict=True)
        ]
        return measured(blocks)
    # A lumped side changes the network, so it is solved once for each of its groups. Individual
    # pins leave the network as it is, and one factorization answers all of their groups.
    rows = [[group] for group in source] if lumped[0] else [source]
    columns = [[group] for group in destination] if lumped[1] else [destination]
    calls = [(a, b) for a in rows for b in columns]
    values = {}
    for k, (a, b) in enumerate(calls):
        if lumped[0]:
            b = [group for group in b if group[0] != a[0][0]]
        if lumped[1]:
            a = [group for group in a if group[0] != b[0][0]] if b else []
        if not a or not b:
            continue
        src = [v for group in a for v in group[2]]
        dst = [v for group in b for v in group[2]]
        drives = (1 if lumped[0] else len(src)) + (1 if lumped[1] else len(dst)) - 1
        factory = superlu
        if device and c.counts["sheets"]:
            factory = device.factorizer(c.notes, columns=drives)

        def factorize(matrix, factory=factory, k=k, drives=drives):
            if log and c.counts["sheets"]:
                log(f"행렬 분해 {k + 1}/{len(calls)} · 미지수 {matrix.shape[0]:,}개")
            factor = factory(matrix)
            if log and c.counts["sheets"]:
                engine = "GPU" if getattr(factor, "gpu", None) is not None else "CPU"
                log(f"{engine} 대입 {k + 1}/{len(calls)} · 우변 최대 {drives:,}열")
            return factor

        result = solve(
            c.size,
            c.edges,
            src,
            dst,
            p.mode,
            check,
            fem=bool(c.counts["sheets"]),
            mixed=bool(p.path and p.path.parts),
            team=team,
            factorize=factorize,
            progress=lambda part, k=k: progress(share + (1 - share) * (k + part) / len(calls)),
        )
        i = 0
        for sr, sl, _ in a:
            j = 0
            for dr, dl, _ in b:
                if sr != dr:
                    values[sr, dr] = result[i : i + len(sl), j : j + len(dl)]
                j += len(dl)
            i += len(sl)
    blocks = [
        (sr, sl, dr, dl, values[sr, dr])
        for sr, sl, _ in source
        for dr, dl, _ in destination
        if sr != dr
    ]
    return measured(blocks)


def _attempt(board, data, p, settings, check, team, limit, device, progress, log):
    """Outcome of one NET.

    ("ok", statistics, remarks, resistances, lengths) or ("error", reason, out of memory).
    """
    stopped = []

    def guard(call, *args):
        # Whatever check, progress or log raise ends the whole measurement, not just this NET.
        # A line of the log also shows the progress, where a request to stop is noticed.
        try:
            call(*args)
        except BaseException:
            stopped.append(True)
            raise

    try:
        if p.path and p.path.error:
            raise ValueError(p.path.error)
        if not p.count():
            raise ValueError(p.conflict or "서로 다른 두 RefDes의 공통 핀이 없습니다.")
        if p.count() > 10_000_000:
            raise ValueError("단일 NET 결과 1천만 건 초과 · 핀을 나눠 주세요.")
        measured = _measure(
            board,
            data,
            p,
            settings,
            lambda: guard(check),
            team,
            limit,
            device,
            lambda part: guard(progress, part),
            log and (lambda text: guard(log, text)),
        )
        return ("ok", *measured)
    except Exception as e:
        if stopped:
            raise
        if isinstance(e, MemoryError):
            reason = MEMORY
        elif isinstance(e, QhullError):
            reason = "평면 요소를 분할할 수 없습니다. 도형과 메시 간격을 확인해 주세요."
        elif isinstance(e, KeyError):
            reason = f"도면 참조 누락 · {e}"
        elif isinstance(e, (ValueError, ArithmeticError, shapely.errors.GEOSException)):
            reason = str(e)
        else:
            reason = f"내부 오류 · {type(e).__name__}: {e}"
            if log:
                log(traceback.format_exc())
        return "error", reason[:500], isinstance(e, MemoryError)


TABLES = ("objects", "shapes", "terminals", "skipped", "islands", "conflicts")


def _light(board):
    """The board without its indexes by NET and component, which travel with each NET instead."""
    return replace(
        board,
        components={},
        contacts=None,
        spice_lines=[],
        assignments={},
        connect_options={},
        placements={},
        **{name: {} for name in TABLES},
    )


def _payload(board, index, p, logging):
    tables = {}
    for name in TABLES:
        table = getattr(board, name)
        tables[name] = {n: table[n] for n in p.nets if n in table}
    return index, p, logging, tables


def _worker(board, settings, limit, tokens, device, link):
    """Measure the NETs that arrive through link, until None arrives or the other end is gone."""
    team = Team(tokens)
    lock = threading.Lock()

    def tell(*message):
        with lock:
            link.send(message)

    # The process that started this one hears when the GPU is entered and left.
    device = device and gpu.Device(*device, tell=lambda on: tell("gpu", bool(on)))
    try:
        with board.path.open("rb") as stream, mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
            tell("ready")
            while (task := link.recv()) is not None:
                index, p, logging, tables = task
                view = replace(board, **tables)
                sent = [0.0]

                def part(value, index=index, sent=sent):
                    now = time.monotonic()
                    if now - sent[0] > 0.2:
                        sent[0] = now
                        tell("part", index, float(value))

                # Only the parent writes to the log. A worker sends stages on its existing pipe.
                def stage(text, index=index):
                    tell("stage", index, text)

                outcome = _attempt(
                    view,
                    data,
                    p,
                    settings,
                    lambda: None,
                    team,
                    limit,
                    device,
                    part,
                    stage if logging else None,
                )
                try:
                    tell("done", index, outcome)
                except MemoryError:
                    tell("done", index, ("error", MEMORY, True))
    except (EOFError, ConnectionError):
        pass  # the process that asked is gone
    except BaseException as error:
        try:
            tell("crash", f"{type(error).__name__}: {error}"[:300])
        except Exception:
            pass
        raise
    finally:
        if device:
            device.retire()


class _Crew:
    """Worker processes that each measure one NET at a time.

    Each has a pipe of its own, so one that dies takes nothing with it but the NET it held.
    With device, the workers factorize large sheets on the GPU. Once one of them is lost while
    it is there, the others leave the GPU alone and its NET is measured again on the CPU.
    """

    def __init__(self, count, size, board, settings, limit, device):
        self.count = count
        self.context = multiprocessing.get_context("spawn")
        self.spare = max(0, size - count)  # cores beyond one for each worker
        self.tokens = self.context.Semaphore(self.spare)
        self.banned = self.context.Event() if device else None
        if device:
            device = (
                self.context.Lock(),
                self.context.Semaphore(gpu.PROCESSES),
                self.banned,
                max(1, min(gpu.THREADS, size)),
            )
        self.shared = (_light(board), settings, limit, self.tokens, device)
        self.link, self.process, self.task, self.said = {}, {}, {}, {}
        self.retired = []
        self.onto = set()  # workers that are on the GPU
        self.crashed = set()  # NETs whose worker was lost there
        self.dead = []  # workers that were found dead, to be buried once all they said is read
        self.lent = set()  # idle workers whose core the others may use
        self.hired = 0
        self.leak = False
        self.asked = 0.0
        self.tight = False
        try:
            for _ in range(count):
                self.hire()
        except BaseException:
            self.close(kill=True)
            raise

    def hire(self):
        number = self.hired
        self.hired += 1
        here, there = self.context.Pipe()
        process = self.context.Process(target=_worker, args=(*self.shared, there), daemon=True)
        try:
            # The linear algebra libraries of a worker start no thread pools of their own.
            with serial():
                process.start()
        except (OSError, AssertionError) as error:
            # No resources for another process, or this is itself a process that may start none.
            here.close()
            raise _NoCrew(str(error)) from error
        finally:
            there.close()
        self.link[number], self.process[number] = here, process

    def _replace(self, room):
        """Start a process in the place of one that is gone, while fewer than room were started.

        Where none can be started, the processes that are left go on without it.
        """
        if self.hired < room:
            try:
                self.hire()
            except _NoCrew:
                if not self.process:
                    raise

    def _lend(self, number, lend):
        """Count the core of an idle worker among the free ones, or take it back."""
        if lend and number not in self.lent:
            self.lent.add(number)
            self.tokens.release()
        elif not lend and number in self.lent:
            self.lent.discard(number)
            self.tokens.acquire(False)

    def _settle(self):
        """With no NET under way, return the cores that dead workers took with them."""
        if self.leak:
            self.leak = False
            try:
                missing = self.spare + len(self.lent) - self.tokens.get_value()
            except NotImplementedError:
                return
            for _ in range(max(0, missing)):
                self.tokens.release()

    def _scarce(self, now):
        if now - self.asked > 0.5:
            self.asked, self.tight = now, scarce()
        return self.tight

    def _arrived(self):
        """Messages that have come in, as (worker, kind, rest), and the workers that are gone."""
        messages, gone = [], []
        for number, link in self.link.items():
            try:
                for _ in range(16):
                    if not link.poll(0):
                        break
                    kind, *rest = link.recv()
                    messages.append((number, kind, rest))
            except Exception:
                gone.append(number)
        return messages, gone

    def _unread(self, number):
        """Whether something that a worker said is still to be read."""
        try:
            return number in self.link and self.link[number].poll(0)
        except Exception:
            return False

    def run(self, tasks, check, stage, prepare=lambda index, payload: payload):
        """Yield starts with process IDs, progress and outcomes as NETs advance.

        tasks holds (index, payload) rows, the heaviest first. A NET that ran out of memory
        beside others, or whose worker died, is measured once more on its own.
        """
        self.onto.clear()
        self.dead = []
        queue = list(reversed(tasks))
        again, tried = [], set()
        idle, left = [], len(queue)
        started = beat = time.monotonic()
        ready = False
        room = self.count + len(tasks) + 4

        def lost(index, payload, outcome):
            nonlocal left
            alone = len(tasks) == 1 and index not in self.crashed
            if outcome[0] == "error" and outcome[2] and index not in tried and not alone:
                stage(index, f"개별 재시도 예정 · {outcome[1]}")
                tried.add(index)
                again.append((index, payload))
                return "retry", index, 0.0
            if outcome[0] == "ok" and index in self.crashed:
                outcome = (
                    *outcome[:2],
                    " · ".join(filter(None, (outcome[2], gpu.CRASHED))),
                    *outcome[3:],
                )
            left -= 1
            return "done", index, outcome

        def bury(number):
            process = self.process.pop(number)
            if process.is_alive():
                process.terminate()
            self.link.pop(number).close()
            if number in idle:
                idle.remove(number)
            self._lend(number, False)
            self.leak = True
            reason = self.said.pop(number, "")
            outcome = ("error", f"작업 프로세스 오류 · {reason}" if reason else LOST, True)
            if number in self.onto:
                # It was lost on the GPU, which is left alone from here on.
                self.onto.discard(number)
                self.banned.set()
                if number in self.task:
                    index = self.task[number][0]
                    if index not in self.crashed:
                        # Whatever its NET was measured again for before, it is once more, on the CPU.
                        tried.discard(index)
                    self.crashed.add(index)
            return lost(*self.task.pop(number), outcome) if number in self.task else None

        while left:
            check()
            now = time.monotonic()
            while idle:
                if queue:
                    # While memory is short, a NET waits for the ones under way.
                    if self.task and self._scarce(now):
                        break
                    waiting = queue
                elif again and not self.task:
                    self._settle()
                    waiting = again
                else:
                    break
                number = idle.pop()
                self._lend(number, False)
                job = waiting[-1]
                try:
                    self.link[number].send(prepare(*job))
                    sent = True
                except OSError:
                    # It was gone before it took the NET, which stays the next one for another
                    # process: it was not under way, so it is neither lost nor measured again.
                    bury(number)
                    self._replace(room)
                    continue
                except Exception:
                    sent = False
                self.task[number] = waiting.pop()
                yield "start", job[0], self.process[number].pid
                if not sent:
                    event = bury(number)
                    if event:
                        yield event
            if not queue and self.task:
                # Idle processes can hold several GB and a GPU context during the last large NET.
                while idle:
                    number = idle.pop()
                    self._lend(number, True)
                    self.retired.append(self.process.pop(number))
                    self.link.pop(number).close()
            messages, gone = self._arrived()
            for number, kind, rest in messages:
                if kind == "ready":
                    ready = True
                    idle.append(number)
                elif kind == "part":
                    yield "part", *rest
                elif kind == "stage":
                    stage(*rest)
                elif kind == "crash":
                    self.said[number] = rest[0]
                elif kind == "gpu":
                    (self.onto.add if rest[0] else self.onto.discard)(number)
                    if number in self.task:
                        stage(self.task[number][0], "GPU 할당 확인" if rest[0] else "GPU 반환")
                elif kind == "done" and number in self.task:
                    idle.append(number)
                    yield lost(*self.task.pop(number), rest[1])
            if not messages:
                time.sleep(0.02)
            # A worker that was found dead is buried once all it said is read. One round reads
            # only a part of much, and what is left may tell that it was on the GPU, whose lock
            # it then took with it.
            late = [number for number in self.dead if self._unread(number)]
            gone += [number for number in self.dead if number not in late]
            self.dead = late
            if now - beat > 1.0:
                beat = now
                self.dead += [
                    number
                    for number, process in self.process.items()
                    if number not in late and not process.is_alive()
                ]
            for number in dict.fromkeys(gone):
                if number in self.process:
                    event = bury(number)
                    if event:
                        yield event
                    if left:
                        self._replace(room)
            # With nothing left to measure, no process is missed: the last one may just have been lost.
            if left and (not self.process or (not ready and now - started > READY_SECONDS)):
                raise _NoCrew("작업 프로세스를 시작할 수 없습니다.")

    def close(self, kill=False):
        processes = [*self.process.values(), *self.retired]
        if not kill:
            for link in self.link.values():
                try:
                    link.send(None)
                except Exception:
                    pass
            deadline = time.monotonic() + 5.0
            for process in processes:
                process.join(max(0.0, deadline - time.monotonic()))
        for process in processes:
            if process.is_alive():
                process.terminate()
        for process in processes:
            process.join(5.0)
        self.retired.clear()
        for link in self.link.values():
            link.close()
        self.link, self.process = {}, {}


def calculate(
    board,
    source,
    destination,
    mode,
    nets,
    settings=None,
    progress=lambda percent, text: None,
    check=lambda: None,
    performance=None,
    log=None,
    *,
    full=False,
):
    """Measure the NETs, in worker processes where the work is worth their start.

    progress receives the percentage of the estimated work that is done and a line of text.
    The optional log callback receives unthrottled NET and solver events, including retries.
    Without settings, the temperature is the one the drawing states.
    In full mode nets contains (source NET, destination NET) pairs, including distinct NETs.
    """
    began = time.monotonic()
    if settings is None:
        settings = Settings() if board.temperature is None else Settings(temperature=board.temperature)
    performance = performance or Performance()
    if log:
        log(
            f"{board.path.name} · {source.label} → {destination.label} · {mode}"
            f" · {ANALYSIS_MODES[settings.analysis]} · {settings.temperature:g} °C"
            f" · 도면 선폭 (Trace → 층 → 100 µm) · 메시 {settings.pitch_mm:g} mm"
            f" · 적응형 {'켬' if settings.adaptive else '끔'} · GPU {'요청' if performance.gpu else '끔'}"
        )
    board.verify()
    layers = settings.trace_layers(board)
    if log and settings.finish:
        for drawn, actual in settings.finish_um:
            log(f"Finish 선폭 · {drawn:.12g} → {actual:.12g} µm")
    if board.contacts:
        from .ownership import with_finish

        board = with_finish(board, settings.finish, check, progress)
    if log:
        log(f"도면 적층 · {board.angle_summary} · 미지정 90° · Trace 폭은 넓은 면 기준")
        for layer, angle in settings.angles.items():
            drawn = board.layers[layer].trace_angle or 90
            log(f"단면 각도 보정 · {layer} · {drawn:g}° → {angle:g}°")
        for layer, spec in layers.items():
            if spec.trace_angle not in (None, 90):
                log(
                    f"배선 단면 · {layer} · {spec.trace_angle:g}° · 적층 두께 {spec.thickness * 1e6:g} µm"
                )
    requested = set(nets)
    if full:
        if not all(isinstance(pair, tuple) and len(pair) == 2 for pair in requested):
            raise ValueError("전체 경로에는 입력 및 출력 NET 쌍이 필요합니다.")
        pairs = plan(board, source, destination, mode, full=True, pairs=sorted(requested))
        terminals = set()
        for side, port in enumerate((source, destination)):
            selected = {pair[side] for pair in requested}
            terminals.update(
                (name, ref) for name, ref, net, _ in port.connections(board) if net in selected
            )
        graph = board.topology.adjacency(terminals)
        plans = []
        work = rows_needed = 0
        for i, p in enumerate(pairs):
            check()
            if i % 128 == 0:
                progress(0, f"부품 연결 확인 · {i + 1:,} / {len(pairs):,} NET 쌍")
            count = max(1, p.count())
            room = min(MAX_CASES - len(plans), (10_000_000 - rows_needed) // count)
            for index, path in enumerate(board.topology.cases(graph, p.path, room, check), 1):
                work += len(path.nets) + path.device_rows + len(path.states)
                if work > PATH_RECORDS:
                    raise ValueError(
                        f"전체 경로의 누적 NET·소자 수 {PATH_RECORDS:,}건 초과 · 상태 또는 NET 쌍을 나눠 주세요."
                    )
                if len(plans) >= MAX_CASES:
                    raise ValueError("NET 쌍과 상태 조합 합계 10만 건 초과 · 측정 범위를 나눠 주세요.")
                rows_needed += count
                key = f"{p.net}  [{index}] {path.condition}" if path.states else p.net
                plans.append(replace(p, net=key, path=path))
                if log:
                    log(f"[{key}] PCB 전체 경로 · {len(path.nets):,} NET · SPICE {len(path.parts):,}개")
    else:
        plans = [p for p in plan(board, source, destination, mode) if p.net in requested]
    if not plans or (not full and len(plans) != len(requested)):
        raise ValueError("NET 선택을 확인해 주세요.")
    size = min(performance.workers or cores(), cores())
    weights = [_weight(board, p, settings) for p in plans]
    results = sum(p.count() for p in plans)
    if full and results > 10_000_000:
        raise ValueError("전체 경로 결과 1천만 건 초과 · NET 쌍 또는 핀을 나눠 주세요.")
    total = sum(weights) + ROW_SECONDS * results
    count = _processes(board, plans, weights, size, performance.workers)
    # A process that was started by another one measures by itself. This also keeps a script
    # that calls this function outside "if __name__ == '__main__':" from starting itself over.
    pooled = sum(weights) >= POOL_SECONDS and multiprocessing.parent_process() is None
    limit = limits()
    parts = [0.0] * len(plans)
    active = {}
    stages = {}
    retrying = set()
    largest = max(range(len(plans)), key=weights.__getitem__)
    outcomes = {}
    lock = threading.Lock()
    state = {"work": 0.0, "done": 0, "shown": 0.0, "count": count if pooled else 1}
    if log:
        log(f"계산 준비 · NET {len(plans):,}개 · 결과 {results:,}건 · 작업 프로세스 {state['count']}개")
        if pooled and size > count:
            log(f"병렬 작업 상한 {size}개 · 시작 시 공유 스레드 최대 {size - count}개")

    def stage(index, text):
        if log:
            log(f"[{plans[index].net}] {text}")
        if index in active:
            stages[index] = text
            if len(active) == 1 or index == largest:
                show()

    def start(index, pid):
        retrying.discard(index)
        active[index] = time.monotonic()
        stages[index] = "도체 구성"
        if log:
            log(
                f"[{plans[index].net}] NET 시작 · PID {pid} · 도체 구성 · 결과 {plans[index].count():,}건"
            )
            if source.multiple or destination.multiple:
                log(f"[{plans[index].net}] " + plans[index].terminals().replace("\n", " · "))
        show()

    def show(text=None):
        if text is None:
            text = f"NET {state['done']:,} / {len(plans):,}"
            running = list(active)
            if running:
                current = max(running, key=weights.__getitem__)
                text += f"   ·   {plans[current].net}   ·   실행 {len(running):,} NET"
                waiting = len(plans) - len(running) - state["done"] - len(retrying)
                if waiting:
                    text += f" · 대기 {waiting:,}"
                if retrying:
                    text += f" · 재시도 대기 {len(retrying):,}"
                text += f"   ·   {stages[current]}"
        # A NET that is measured again does not take the display back.
        part = state["work"] / total
        # Thousands of short NETs cannot make a single dominant, unfinished NET run faster.
        if weights[largest] * state["count"] > total:
            part = min(part, parts[largest] + (1 - parts[largest]) / state["count"])
        state["shown"] = max(state["shown"], min(100.0 * part, 99.9))
        progress(state["shown"], text)

    def advance(index, value):
        value = max(0.0, min(float(value), 0.999))
        with lock:
            state["work"] += weights[index] * (value - parts[index])
            parts[index] = value
        show()

    def finish(index, outcome):
        with lock:
            state["work"] += weights[index] * (1.0 - parts[index])
            parts[index] = 1.0
            state["done"] += 1
        outcomes[index] = outcome
        since = active.pop(index)
        if log:
            status = f"ERROR · {outcome[1]}" if outcome[0] == "error" else "계산 완료"
            if outcome[0] == "ok" and outcome[2]:
                status += " · " + outcome[2]
            stage(index, f"{status} · {time.monotonic() - since:.3f}초 · {state['done']}/{len(plans)}")
        show()

    if pooled:
        crew = None
        # The GPU is only used in worker processes, and only once a process of its own has
        # solved a small system on it in this session.
        device = False
        if performance.gpu:
            if log:
                log("GPU 사용 가능 여부 확인")
            if gpu.verdict() is None:
                show("GPU 확인 중")
            device = gpu.check(wait=check).ok
        if log:
            log(f"작업 프로세스 {count}개 시작 중 · GPU {'사용 가능' if device else '사용 안 함'}")
        show(f"작업 프로세스 {count:,}개 시작 중")
        try:
            crew = _Crew(count, size, board, settings, limit, device)
            order = sorted(range(len(plans)), key=lambda k: -weights[k])
            for kind, index, *rest in crew.run(
                [(k, plans[k]) for k in order],
                check,
                stage,
                lambda k, p: _payload(board, k, p, log is not None),
            ):
                if kind == "start":
                    start(index, rest[0])
                elif kind == "retry":
                    active.pop(index)
                    retrying.add(index)
                    advance(index, 0.0)
                elif kind == "part":
                    advance(index, rest[0])
                else:
                    finish(index, rest[0])
            crew.close()
        except _NoCrew as exc:
            if log:
                log(f"프로세스 시작 실패 · 남은 NET을 직접 계산 · {exc}")
            # Without worker processes the rest is measured here.
            if crew:
                crew.close(kill=True)
            state["count"] = 1
            active.clear()
        except BaseException:
            if crew:
                crew.close(kill=True)
            raise
        finally:
            if crew and crew.crashed:
                # A worker was lost on the GPU, which is left alone until it is checked again.
                gpu.withdraw()
    remaining = [k for k in range(len(plans)) if k not in outcomes]
    if remaining:
        team = Team(size=size)
        with board.path.open("rb") as stream, mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
            for index in remaining:
                check()
                start(index, os.getpid())
                finish(
                    index,
                    _attempt(
                        board,
                        data,
                        plans[index],
                        settings,
                        check,
                        team,
                        limit,
                        None,
                        lambda value, index=index: advance(index, value),
                        (lambda text, index=index: stage(index, text)) if log else None,
                    ),
                )
    if log:
        log(f"결과 정리 시작 · {results:,}건")
    report = Report(board, source, destination, mode, settings, [], {}, workers=state["count"])
    if full:
        report.paths = {p.net: p.path for p in plans}
    rows = report.rows
    failures = disconnected = 0
    for index, p in enumerate(plans):
        outcome = outcomes[index]
        if outcome[0] == "error":
            failures += 1
            report.stats[p.net] = ({}, outcome[1])
            rows.append(Result(p.net, "", "", "", "", None, "ERROR"))
            continue
        _, counts, notes, blocks, lengths = outcome
        report.stats[p.net] = (counts, notes)
        opened = 0
        for k, (sr, sl, dr, dl, values) in enumerate(blocks):
            ways = lengths[k] if lengths else [(None,) * len(dl)] * len(sl)
            for s, line, found in zip(sl, values.tolist(), ways, strict=True):
                check()
                for d, value, way in zip(dl, line, found, strict=True):
                    ok = isfinite(value)
                    if not ok:
                        opened += 1
                    rows.append(
                        Result(p.net, sr, s, dr, d, value, "OK", *(way or ()))
                        if ok
                        else Result(p.net, sr, s, dr, d, None, "OPEN")
                    )
                state["work"] += ROW_SECONDS * len(line)
                if len(rows) & 0xFFFF < len(line):
                    show(f"결과 정리 중   ·   {len(rows):,} / {results:,}건")
        if opened:
            disconnected += opened
            stage(index, f"OPEN · 연결되지 않은 경로 {opened:,}건")
    board.verify()
    report.gpu = sum(
        gpu.USED in remarks or gpu.ITERATED in remarks for _, remarks in report.stats.values()
    )
    report.seconds = time.monotonic() - began
    if log:
        log(
            f"DCR 계산 완료 · OK {len(rows) - failures - disconnected:,}"
            f" · OPEN {disconnected:,} · ERROR {failures:,}"
            f" · GPU {report.gpu:,} NET · {report.seconds:.3f}초"
        )
    progress(100.0, "계산 완료")
    return report
