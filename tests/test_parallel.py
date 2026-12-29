"""Threads and worker processes give the results of a plain run, and survive what can go wrong."""

import multiprocessing
import os
import sys
import threading
import time
from itertools import count, product
from mmap import ACCESS_READ, mmap
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from shapely import box

import spd_dc.gpu as gpu
import spd_dc.measure as measure
import spd_dc.resources as resources
from spd_dc.measure import MODES, Port, calculate, plan
from spd_dc.model import build
from spd_dc.network import solve
from spd_dc.resources import GIB, Limits, Performance, Team, cores, limits, memory, workers
from spd_dc.sheet import sheet
from spd_dc.spd import scan

DEMO = Path(__file__).resolve().parents[1] / "spd_dc" / "Demo.spd"
SRC, DST = Port("DUT"), Port("LGA")


def layout(tmp_path):
    """Two layers of copper for VDD, joined by vias, with two RefDes at each end, and a signal NET."""
    nodes, wires, pins = [], [], {"U1": [], "U2": [], "J1": [], "J2": []}

    def node(net, x, y, layer, ref="", pin="", pad=""):
        name = f"Node{len(nodes) + 1}" + (f"!!{pin}" if pin else "")
        nodes.append(
            f"{name}::{net} X = {x}mm Y = {y}mm Layer = Signal${layer}"
            + (f" PadStack = {pad}" if pad else "")
        )
        if ref:
            pins[ref].append(f"{pin} $Two.{name}::{net}")
        return f"{name}::{net}"

    for ref, x in (("U1", 1.0), ("U2", 3.0)):
        for k in range(2):
            node("VDD", x, 1.0 + k, "TOP", ref, f"{ref}_{k}", "PAD")
    for ref, x in (("J1", 9.0), ("J2", 11.0)):
        for k in range(3):
            node("VDD", x, 3.0 + k, "BOTTOM", ref, f"{ref}_{k}", "PAD")
    for k in range(4):
        up = node("VDD", 5.0 + 0.6 * k, 3.0, "TOP")
        down = node("VDD", 5.0 + 0.6 * k, 3.0, "BOTTOM")
        wires.append(f"Via{k}::VDD UpperNode = {up} LowerNode = {down} PadStack = BARREL")
    # A signal in the shape of a star, with a pin of each RefDes at the end of an arm.
    hub = node("SIG", 6.0, 9.0, "TOP")
    for k, ref in enumerate(pins):
        end = node("SIG", 2.0 + 3 * k, 12.0, "TOP", ref, f"{ref}_S")
        wires.append(
            f"Trace{k}::SIG StartingNode = {hub} EndingNode = {end} Width = {0.1 + 0.05 * k}mm"
        )
    text = [
        ".Package $Two",
        ".Shape Top",
        "Box1::VDD+ 0mm 0mm 12mm 6mm",
        ".EndShape",
        ".Shape Bottom",
        "Box2::VDD+ 0mm 0mm 12mm 6mm",
        "Circle1::VDD- 7mm 2mm 0.8mm",
        ".EndShape",
        "Signal$TOP Thickness = 35u Material = Copper",
        "Patch1 Shape = Top Layer = Signal$TOP",
        "Medium$Core Thickness = 0.40mm",
        "Signal$BOTTOM Thickness = 35u Material = Copper",
        "Patch2 Shape = Bottom Layer = Signal$BOTTOM",
        *nodes,
        *wires,
        ".PadStackDef PAD Material = Copper",
        ".PadDef DefaultLibLayer",
        "Regular Circle 0.2mm",
        ".EndPadDef",
        ".EndPadStackDef",
        ".PadStackDef BARREL 0.10mm 0.08mm Material = Copper",
        ".EndPadStackDef",
        ".EndPackage",
        ".Material",
        ".MetalModel Copper",
        "25 5.8e7",
        ".EndMetalModel",
        ".EndMaterial",
        *(
            line
            for ref, rows in pins.items()
            for line in (f".Connect {ref} {'DUT' if ref[0] == 'U' else 'LGA'}", *rows, ".EndC")
        ),
        ".NetList",
        " SIG",
        " VDD -> PowerNets",
        ".EndNetList",
        ".End",
    ]
    path = tmp_path / "Two.spd"
    path.write_text("\n".join(text) + "\n", encoding="utf8")
    return scan(path)


def table(report):
    return [(r.net, r.src, r.src_pin, r.dst, r.dst_pin, r.ohm, r.status, r.length) for r in report.rows]


def in_processes(monkeypatch, count=2):
    """Send even the smallest work to worker processes, also on a computer with a single core."""
    monkeypatch.setattr(measure, "cores", lambda: max(count, cores()))
    monkeypatch.setattr(resources, "cores", lambda: max(count, cores()))
    monkeypatch.setattr(measure, "POOL_SECONDS", 0.0)
    monkeypatch.setattr(measure, "JOB_SECONDS", 1e-9)
    return Performance(workers=count)


def here(monkeypatch):
    monkeypatch.setattr(measure, "POOL_SECONDS", float("inf"))
    return Performance(workers=1)


def test_limits_and_workers_follow_the_computer(monkeypatch):
    assert cores() >= 1 and memory()[0] >= memory()[1] >= 0
    if sys.platform in ("win32", "linux"):
        assert memory()[1] > GIB // 64
    small, large = limits(8 * GIB), limits(512 * GIB)
    assert small == Limits() == limits(0)
    assert large.vertices == 8_000_000 and large.cells == 2 * large.vertices
    assert large.objects > small.objects and large.budget > small.budget
    assert limits(64 * GIB).vertices == 64 * 60_000
    monkeypatch.setattr(resources, "cores", lambda: 64)
    monkeypatch.setattr(resources, "memory", lambda: (512 * GIB, 400 * GIB))
    assert (
        workers(1000) == 64 and workers(3) == 3 and workers(1000, 8) == 8 and workers(1000, 500) == 64
    )
    monkeypatch.setattr(resources, "memory", lambda: (8 * GIB, 4 * GIB))
    assert workers(1000) == 6
    assert not resources.scarce()
    monkeypatch.setattr(resources, "memory", lambda: (8 * GIB, GIB))
    assert resources.scarce()
    with pytest.raises(ValueError):
        Performance(workers=-1)


def test_team_keeps_order_and_stays_within_its_cores():
    team = Team(size=3)
    busy, most = set(), []
    lock = threading.Lock()

    def work(item):
        with lock:
            busy.add(threading.get_ident())
            most.append(len(busy))
        time.sleep(0.01)
        with lock:
            busy.discard(threading.get_ident())
        return item * item

    assert team.map(work, range(40)) == [k * k for k in range(40)]
    assert 1 < max(most) <= 3
    assert team.tokens.acquire(False) and team.tokens.acquire(False) and not team.tokens.acquire(False)
    alone = Team()
    names = set()
    alone.map(lambda item: names.add(threading.current_thread().name), range(5))
    assert names == {threading.current_thread().name}


def test_auto_leaves_threads_for_a_dominant_multilayer_plane(monkeypatch):
    board = scan(DEMO)
    plans = [measure.Plan("VDD", {}, {}, MODES[0])] * 20
    board.shapes = {"VDD": {str(k): range(4096) for k in range(12)}}
    monkeypatch.setattr(measure, "workers", lambda jobs, request: 20)
    dominant = [100] + [1] * 19
    assert measure._processes(board, plans, dominant, 20, 0) == 14
    assert measure._processes(board, plans, dominant, 20, 20) == 20
    assert measure._processes(board, plans, [10] * 20, 20, 0) == 20


def test_team_passes_on_errors_and_stops():
    team = Team(size=4)
    done = []

    def work(item):
        if item == 5:
            raise KeyError("five")
        time.sleep(0.002)
        done.append(item)

    with pytest.raises(KeyError):
        team.map(work, range(200))
    assert len(done) < 199
    done.clear()

    def stop():
        if len(done) > 20:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        team.map(lambda item: time.sleep(0.002) or done.append(item), range(200), stop)
    assert len(done) < 200
    # Every helper has given its core back.
    assert sum(team.tokens.acquire(False) for _ in range(5)) == 3


def test_long_first_sheet_can_borrow_a_core_before_it_finishes():
    tokens = threading.Semaphore(0)
    team = Team(tokens)
    started = []
    second = threading.Event()

    def work(item):
        started.append(item)
        if item == 1:
            tokens.release()
            assert second.wait(5)
        else:
            second.set()
        return item

    assert team.map(work, [0, 1], costs=[1, 2]) == [0, 1]
    assert started == [1, 0] and tokens.acquire(False) and not tokens.acquire(False)


def test_no_lost_permit_when_helper_cannot_start(monkeypatch):
    team = Team(size=2)

    def failed(**kwargs):
        raise MemoryError

    monkeypatch.setattr(threading, "Thread", failed)
    assert team.map(int, ["1", "2"]) == [1, 2]
    assert team.tokens.acquire(False) and not team.tokens.acquire(False)


def test_threads_leave_the_numbers_as_they_are(tmp_path):
    board = layout(tmp_path)
    with board.path.open("rb") as stream, mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
        one = build(board, data, "VDD")
        many = build(board, data, "VDD", team=Team(size=4))
    assert one.counts["sheets"] == 2 and one.size == many.size and one.nodes == many.nodes
    assert np.array_equal(one.edges, many.edges)
    pins = sorted(set(one.nodes.values()))[:10]
    alone = solve(one.size, one.edges, pins[:5], pins[5:], MODES[3], fem=True)
    shared = solve(one.size, one.edges, pins[:5], pins[5:], MODES[3], fem=True, team=Team(size=4))
    assert np.array_equal(alone, shared)

    class Blocks:
        """A factorization that takes its right-hand sides in blocks, in the calling thread."""

        threads = False
        closed = 0

        def __init__(self, matrix):
            from spd_dc.network import superlu

            self.factor, self.thread = superlu(matrix), threading.get_ident()

        def solve(self, rhs):
            assert threading.get_ident() == self.thread
            return self.factor.solve(rhs)

        def close(self):
            Blocks.closed += 1

    blocks = solve(
        one.size, one.edges, pins[:5], pins[5:], MODES[3], fem=True, team=Team(size=4), factorize=Blocks
    )
    assert blocks == pytest.approx(alone, rel=1e-12) and Blocks.closed == 1


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("ends", [("DUT", "LGA"), ("DUT", "DUT")])
def test_shared_solves_match_one_solve_for_each_pair(tmp_path, mode, ends):
    board = layout(tmp_path)
    source, destination = Port(ends[0]), Port(ends[1])
    report = calculate(board, source, destination, mode, ["SIG", "VDD"])
    assert {row.status for row in report.rows} == {"OK"}
    lumped = mode.startswith("Lumped"), mode.endswith("Lumped")
    expected = []
    with board.path.open("rb") as stream, mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
        for p in plan(board, source, destination, mode):
            c = build(board, data, p.net)
            for (sr, sl, sp), (dr, dl, dp) in product(
                measure._groups(p.source, lumped[0]), measure._groups(p.destination, lumped[1])
            ):
                if sr == dr:
                    continue
                a, b = ([c.nodes[pin.node] for pin in pins] for pins in (sp, dp))
                values = solve(c.size, c.edges, a, b, mode, fem=bool(c.counts["sheets"]))
                expected += [
                    (p.net, sr, s, dr, d, values[i, j])
                    for i, s in enumerate(sl)
                    for j, d in enumerate(dl)
                ]
    assert (
        len(expected)
        == len(report.rows)
        == sum(p.count() for p in plan(board, source, destination, mode))
    )
    for row, (net, sr, s, dr, d, ohm) in zip(report.rows, expected, strict=True):
        assert (row.net, row.src, row.src_pin, row.dst, row.dst_pin) == (net, sr, s, dr, d)
        assert row.ohm == pytest.approx(ohm, rel=1e-9)


def test_worker_processes_give_the_same_report(tmp_path, monkeypatch):
    board = layout(tmp_path)
    plain = calculate(board, SRC, DST, MODES[3], board.nets, performance=here(monkeypatch))
    assert plain.workers == 1
    seen = []
    log = []
    pooled = calculate(
        board,
        SRC,
        DST,
        MODES[3],
        board.nets,
        performance=in_processes(monkeypatch),
        progress=lambda percent, text: seen.append((percent, text)),
        log=log.append,
    )
    assert pooled.workers == 2
    assert table(pooled) == table(plain) and pooled.stats == plain.stats
    assert not multiprocessing.active_children()
    percents = [percent for percent, _ in seen]
    assert percents == sorted(percents) and percents[0] == 0 and percents[-1] == 100
    assert seen[-1][1] == "계산 완료" and any("실행 1 NET" in text for _, text in seen)
    assert any("행렬 분해" in text for _, text in seen)
    assert any(text.startswith("NET 2 / 2") for _, text in seen)
    for net in ("SIG", "VDD"):
        lines = [line for line in log if line.startswith(f"[{net}]")]
        assert "NET 시작 · PID" in lines[0] and "계산 완료" in lines[-1]
        assert any("행렬 풀이 시작" in line for line in lines)
    assert any("[VDD] 메시 시작" in line for line in log)
    assert any("[VDD] 메시 완료" in line for line in log)


def test_weights_account_for_mesh_pitch_and_lumped_groups(tmp_path):
    board = layout(tmp_path)
    jobs = [next(p for p in plan(board, SRC, DST, mode) if p.net == "VDD") for mode in MODES]
    assert [measure._solves(job) for job in jobs] == [(4, 4), (2, 12), (2, 8), (1, 9)]
    single = next(p for p in plan(board, SRC, SRC, MODES[0]) if p.net == "VDD")
    assert measure._solves(single) == (2, 2)
    coarse = measure.Settings()
    fine = measure.Settings(analysis="precision")
    assert measure._weight(board, jobs[0], fine) > measure._weight(board, jobs[0], coarse)
    assert measure._weight(board, jobs[0], fine) > measure._weight(board, jobs[3], fine)


def test_workers_use_both_finish_widths_and_angles(monkeypatch):
    board = scan(DEMO)
    opts = measure.Settings(
        analysis="precision", finish_um=((200, 160),), angles_deg=(("Signal$TOP", 45),)
    )
    report = calculate(
        board, SRC, DST, MODES[0], ["DATA", "CLK"], opts, performance=in_processes(monkeypatch)
    )
    assert report.workers == 2
    assert report.rows[1].ohm == pytest.approx(0.01 / (5.8e7 * 35e-6 * 125e-6))


def test_errors_of_one_net_come_back_from_a_worker(tmp_path, monkeypatch):
    path = tmp_path / "Broken.spd"
    path.write_text(
        DEMO.read_text(encoding="utf8").replace("EndingNode = Node2!!A1", "EndingNode = Node99!!A1")
    )
    board = scan(path)
    log = []
    report = calculate(
        board, SRC, DST, MODES[0], board.nets, performance=in_processes(monkeypatch), log=log.append
    )
    assert [row.status for row in report.rows] == ["OK", "ERROR", "OK"]
    assert "Node99" in report.stats["DATA"][1]
    assert any("[DATA] ERROR" in line and "Node99" in line for line in log)


def test_stopping_ends_the_worker_processes(tmp_path, monkeypatch):
    board = layout(tmp_path)
    started = []

    def check():
        if started:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        calculate(
            board,
            SRC,
            DST,
            MODES[3],
            board.nets,
            performance=in_processes(monkeypatch),
            progress=lambda percent, text: started.append(text) if text.startswith("NET") else None,
            check=check,
        )
    assert not multiprocessing.active_children()


class Tap:
    """The pipe of a worker that fails once, in the way the environment names, on the NET it names."""

    def __init__(self, link):
        self.link, self.net = link, None
        self.fault, self.target = os.environ["SPD_DC_TEST_FAULT"], os.environ["SPD_DC_TEST_NET"]
        self.flag = Path(os.environ["SPD_DC_TEST_FLAG"])

    def due(self):
        if self.net != self.target or (self.fault != "always" and self.flag.exists()):
            return False
        self.flag.touch()
        return True

    def recv(self):
        task = self.link.recv()
        self.net = task and task[1].net
        if self.fault in ("exit", "always") and self.due():
            os._exit(7)
        return task

    def send(self, message):
        if message[0] == "done" and self.fault == "memory" and self.due():
            message = ("done", message[1], ("error", measure.MEMORY, True))
        self.link.send(message)


def fragile(board, settings, limit, tokens, device, link):
    measure._worker(board, settings, limit, tokens, device, Tap(link))


@pytest.mark.parametrize("fault", ["exit", "memory", "always"])
def test_net_is_measured_again_alone_after_a_failure(tmp_path, monkeypatch, fault):
    board = layout(tmp_path)
    plain = calculate(board, SRC, DST, MODES[0], board.nets, performance=here(monkeypatch))
    monkeypatch.setenv("SPD_DC_TEST_FAULT", fault)
    monkeypatch.setenv("SPD_DC_TEST_NET", "VDD")
    monkeypatch.setenv("SPD_DC_TEST_FLAG", str(tmp_path / "failed"))
    monkeypatch.setattr(measure, "_worker", fragile)
    log = []
    report = calculate(
        board, SRC, DST, MODES[0], board.nets, performance=in_processes(monkeypatch), log=log.append
    )
    assert any("[VDD] 개별 재시도" in line for line in log)
    assert (tmp_path / "failed").exists() and not multiprocessing.active_children()
    if fault == "always":
        assert [row.status for row in report.rows if row.net == "VDD"] == ["ERROR"]
        assert report.stats["VDD"] == ({}, measure.LOST)
        # The last worker was lost with the last NET. Nothing is left that a process is missed for.
        assert report.workers == 2 and not any("프로세스 시작 실패" in line for line in log)
        assert [r for r in table(report) if r[0] == "SIG"] == [r for r in table(plain) if r[0] == "SIG"]
    else:
        assert table(report) == table(plain)


class Ended:
    """A worker process that has ended, and its pipe, in which only what it said is to be seen."""

    pid = 0

    def __init__(self, said):
        self.said = list(said)

    def is_alive(self):
        return False

    def poll(self, timeout=0):
        return bool(self.said)

    def recv(self):
        return self.said.pop(0)

    def send(self, job):
        pass

    def terminate(self):
        pass

    def join(self, timeout=None):
        pass

    def close(self):
        pass


class Prompt(Ended):
    """A worker process that measures a NET as soon as it has it."""

    def is_alive(self):
        return True

    def send(self, job):
        if job:
            self.said.append(("done", job[0], ("ok", {}, "", [1.0])))


def test_worker_lost_on_the_device_is_buried_when_all_it_said_is_read(tmp_path, monkeypatch):
    made = []

    def hire(crew):
        said = [("ready",)]
        if not made:
            # Much of this is unread when it is found dead, and the last of it tells where it was.
            said += [("stage", 7, f"line {k}") for k in range(200)] + [("gpu", True)]
        made.append((Prompt if made else Ended)(said))
        crew.link[crew.hired] = crew.process[crew.hired] = made[-1]
        crew.hired += 1

    ticks = count()
    clock = SimpleNamespace(monotonic=lambda: 0.3 * next(ticks), sleep=lambda seconds: None)
    monkeypatch.setattr(measure._Crew, "hire", hire)
    monkeypatch.setattr(measure, "time", clock)
    crew = measure._Crew(1, 1, layout(tmp_path), None, None, True)
    lines = []
    try:
        events = list(crew.run([(7, (7, "NET"))], lambda: None, lambda index, text: lines.append(text)))
    finally:
        crew.close()
    # The others must hear that the GPU is left alone: the lock on it went with the worker.
    assert crew.banned.is_set() and crew.crashed == {7}
    assert lines[:200] == [f"line {k}" for k in range(200)] and "GPU 할당 확인" in lines
    assert [event[0] for event in events] == ["start", "retry", "start", "done"]
    assert events[-1][2] == ("ok", {}, gpu.CRASHED, [1.0])


class Fragile(Prompt):
    """A worker process that is lost, without a word, each time it is given the NET 7."""

    alive = True

    def is_alive(self):
        return self.alive

    def send(self, job):
        if job and job[0] == 7:
            self.alive = False
        else:
            super().send(job)


def test_last_worker_lost_with_the_last_net_is_no_failure_to_start_one(tmp_path, monkeypatch):
    def hire(crew):
        crew.link[crew.hired] = crew.process[crew.hired] = Fragile([("ready",)])
        crew.hired += 1

    ticks = count()
    clock = SimpleNamespace(monotonic=lambda: 0.3 * next(ticks), sleep=lambda seconds: None)
    monkeypatch.setattr(measure._Crew, "hire", hire)
    monkeypatch.setattr(measure, "time", clock)
    crew = measure._Crew(1, 1, layout(tmp_path), None, None, None)
    try:
        # Each NET ends here, the lost one as an error of its own after a second attempt alone.
        # Before, the missing worker was then taken for one that could not be started.
        events = list(crew.run([(7, (7, "NET")), (8, (8, "NET"))], lambda: None, lambda *said: None))
    finally:
        crew.close()
    assert [event[:2] for event in events] == [
        ("start", 7),
        ("retry", 7),
        ("start", 8),
        ("done", 8),
        ("start", 7),
        ("done", 7),
    ]
    assert events[3][2][0] == "ok" and events[5][2] == ("error", measure.LOST, True)


class Brief(Prompt):
    """A worker process that is gone, without a word, once it has measured the NETs it was made for."""

    def __init__(self, said, nets):
        super().__init__(said)
        self.nets = nets

    def send(self, job):
        if job and not self.nets:
            raise BrokenPipeError("The pipe is being closed")
        self.nets -= bool(job)
        super().send(job)


@pytest.mark.parametrize("waiting", ["first", "again"])
def test_net_handed_to_a_worker_that_is_gone_goes_to_another(tmp_path, monkeypatch, waiting):
    made = []

    def hire(crew):
        if waiting == "again":
            # The first is lost with the NET 7. The next measures the other one and is gone
            # before it takes the NET 7, which waited to be measured again alone.
            kinds = [lambda said: Fragile(said), lambda said: Brief(said, 1)]
        else:
            kinds = [lambda said: Brief(said, 1)]
        made.append((kinds[len(made)] if len(made) < len(kinds) else Prompt)([("ready",)]))
        crew.link[crew.hired] = crew.process[crew.hired] = made[-1]
        crew.hired += 1

    ticks = count()
    clock = SimpleNamespace(monotonic=lambda: 0.3 * next(ticks), sleep=lambda seconds: None)
    monkeypatch.setattr(measure._Crew, "hire", hire)
    monkeypatch.setattr(measure, "time", clock)
    crew = measure._Crew(1, 1, layout(tmp_path), None, None, None)
    lines = []
    try:
        # Before, the NET was taken for lost with a worker that never had it, and no process took
        # the place of that worker: the last one was then missed as one that could not be started.
        events = list(
            crew.run(
                [(7, (7, "NET")), (8, (8, "NET"))], lambda: None, lambda index, text: lines.append(text)
            )
        )
    finally:
        crew.close()
    if waiting == "again":
        order = [("start", 7), ("retry", 7), ("start", 8), ("done", 8), ("start", 7), ("done", 7)]
        assert len(lines) == 1 and lines[0].startswith("개별 재시도 예정") and len(made) == 3
    else:
        order = [("start", 7), ("done", 7), ("start", 8), ("done", 8)]
        assert not lines and len(made) == 2
    assert [event[:2] for event in events] == order
    assert all(event[2][0] == "ok" for event in events if event[0] == "done")


class Slow(Prompt):
    """A worker process that answers only after it was asked forty times."""

    def __init__(self, said):
        super().__init__(said)
        self.asked, self.held = 0, []

    def send(self, job):
        if job:
            self.held.append(("done", job[0], ("ok", {}, "", [1.0])))

    def poll(self, timeout=0):
        self.asked += 1
        if self.held and self.asked > 40:
            self.said.append(self.held.pop(0))
            self.asked = 0
        return bool(self.said)


@pytest.mark.parametrize("gone", ["before", "with"])
def test_others_go_on_where_no_process_can_take_the_place_of_one_that_is_gone(
    tmp_path, monkeypatch, gone
):
    made = []

    def hire(crew):
        crew.hired += 1
        if len(made) == 2:
            raise measure._NoCrew("[Errno 12] Cannot allocate memory")
        # The second is handed the first NET. It is gone before it takes its next one, or with the NET 7.
        kind = Slow if not made else (lambda said: Brief(said, 1)) if gone == "before" else Fragile
        made.append(kind([("ready",)]))
        crew.link[crew.hired - 1] = crew.process[crew.hired - 1] = made[-1]

    ticks = count()
    clock = SimpleNamespace(monotonic=lambda: 0.3 * next(ticks), sleep=lambda seconds: None)
    monkeypatch.setattr(measure._Crew, "hire", hire)
    monkeypatch.setattr(measure, "time", clock)
    monkeypatch.setattr(measure, "scarce", lambda: False)
    crew = measure._Crew(2, 2, layout(tmp_path), None, None, None)
    tasks = [(k, (k, "NET")) for k in ((5, 6, 7, 8) if gone == "before" else (7, 8))]
    try:
        # Before, the process that could not be started ended the work of the one that was well:
        # its NET was stopped, and all that was left was measured in the calling process.
        events = list(crew.run(tasks, lambda: None, lambda *said: None))
    finally:
        crew.close(kill=True)
    done = {event[1]: event[2][0] for event in events if event[0] == "done"}
    assert done == dict.fromkeys((task[0] for task in tasks), "ok") and len(made) == 2
    assert [event[0] for event in events if event[1] == 7] == (
        ["start", "done"] if gone == "before" else ["start", "retry", "start", "done"]
    )


def test_without_worker_processes_the_work_is_done_here(tmp_path, monkeypatch):
    board = layout(tmp_path)
    plain = calculate(board, SRC, DST, MODES[1], board.nets, performance=here(monkeypatch))

    def refuse(self):
        raise measure._NoCrew("no processes here")

    monkeypatch.setattr(measure._Crew, "hire", refuse)
    report = calculate(board, SRC, DST, MODES[1], board.nets, performance=in_processes(monkeypatch))
    assert report.workers == 1 and table(report) == table(plain)


def test_process_that_was_started_by_another_starts_none(tmp_path, monkeypatch):
    board = layout(tmp_path)
    plain = calculate(board, SRC, DST, MODES[2], board.nets, performance=here(monkeypatch))
    performance = in_processes(monkeypatch)
    monkeypatch.setattr(multiprocessing, "parent_process", lambda: multiprocessing.current_process())
    hired = []
    monkeypatch.setattr(measure._Crew, "hire", lambda self: hired.append(self))
    report = calculate(board, SRC, DST, MODES[2], board.nets, performance=performance)
    assert not hired and report.workers == 1 and table(report) == table(plain)


def test_memory_failure_is_an_error_of_its_net(tmp_path, monkeypatch):
    board = layout(tmp_path)

    def exhausted(*args, **kwargs):
        raise MemoryError

    monkeypatch.setattr(measure, "solve", exhausted)
    report = calculate(board, SRC, DST, MODES[0], ["SIG"], performance=here(monkeypatch))
    assert report.rows[0].status == "ERROR" and report.stats["SIG"] == ({}, measure.MEMORY)

    def broken(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(measure, "solve", broken)
    report = calculate(board, SRC, DST, MODES[0], ["SIG"], performance=here(monkeypatch))
    assert report.stats["SIG"][1] == "내부 오류 · RuntimeError: unexpected"


def test_stop_request_is_not_taken_for_an_error(tmp_path, monkeypatch):
    board = layout(tmp_path)
    calls = []

    def progress(percent, text):
        calls.append(percent)
        if len(calls) > 3:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        calculate(
            board, SRC, DST, MODES[3], board.nets, performance=here(monkeypatch), progress=progress
        )


def test_stop_request_noticed_in_a_line_of_the_log_is_no_internal_error(tmp_path, monkeypatch):
    board = layout(tmp_path)
    lines, stop = [], []

    def log(text):
        lines.append(text)
        # A line of a NET also shows the progress, which is where the request is noticed.
        if stop or "메시 시작" in text:
            stop.append(text)
            raise InterruptedError

    with pytest.raises(InterruptedError):
        calculate(board, SRC, DST, MODES[3], board.nets, performance=here(monkeypatch), log=log)
    assert len(stop) == 1 and not any("Traceback" in line or "내부 오류" in line for line in lines)


def test_sheet_sizes_follow_the_limits():
    contacts = [(1e-3, 1e-3, 0, 2e-4), (9e-3, 9e-3, 1, 2e-4)]
    with pytest.raises(ValueError, match="너무 큽니다"):
        sheet(box(0, 0, 0.01, 0.01), contacts, 1.0, 1e-4, 2, lambda: None, None, 150_000, 5_000)
    size, _, _ = sheet(
        box(0, 0, 0.01, 0.01), contacts, 1.0, 1e-4, 2, lambda: None, None, 150_000, 20_000
    )
    assert size > 5_000


def test_vertex_limit_stops_before_building_all_remaining_sheets(tmp_path):
    board = layout(tmp_path)
    log = []
    with board.path.open("rb") as stream, mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
        with pytest.raises(ValueError, match="정점.*한도"):
            build(board, data, "VDD", limit=Limits(vertices=20), log=log.append)
    assert sum("메시 시작" in line for line in log) == 1


def test_failed_sheet_records_its_number_and_layer(tmp_path, monkeypatch):
    board = layout(tmp_path)
    log = []

    def fail(*args, **kwargs):
        raise ValueError("bad boundary")

    monkeypatch.setattr("spd_dc.model.sheet", fail)
    with board.path.open("rb") as stream, mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
        with pytest.raises(ValueError, match="bad boundary"):
            build(board, data, "VDD", log=log.append)
    started = next(line for line in log if "메시 시작" in line)
    header = started.partition(" · 접점")[0].replace("메시 시작", "메시 중단")
    assert f"{header} · ValueError · bad boundary" in log
