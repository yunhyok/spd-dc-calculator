"""Electrical and reporting checks for independent RefDes on a populated drawing."""

from dataclasses import replace
from itertools import pairwise

import pytest
from openpyxl import load_workbook
from test_full_path import EXPECTED, PAIR, VIA, drawing, measure
from test_parallel import in_processes

from spd_dc import profiles
from spd_dc.app import FULL_DEMO
from spd_dc.export import export
from spd_dc.measure import MODES, Port, calculate, plan
from spd_dc.profiles import Device, State, applied
from spd_dc.spd import scan

ON, OPEN = State("ON", source="spd"), State("OFF", opened=True)
BOTH = Device("Switch", (ON, OPEN))


def conditions(report):
    return [report.paths[r.net].condition for r in report.rows]


@pytest.mark.parametrize("mode", MODES)
def test_switches_in_parallel_retain_shared_copper_and_open_rows(mode):
    report = measure(profiles.example(scan(FULL_DEMO)), mode)
    assert report.switching
    assert conditions(report) == [
        "K1=ON · R1=ON",
        "K1=ON · R1=OFF",
        "K1=OFF · R1=ON",
        "K1=OFF · R1=OFF",
    ]
    assert [r.status for r in report.rows] == ["OK", "OK", "OK", "OPEN"]
    assert [r.ohm for r in report.rows] == pytest.approx([EXPECTED, 0.11 + VIA, 0.11 + VIA, None])
    assert set(report.stats) == set(report.paths) == {r.net for r in report.rows}
    assert [[p.ref for p in path.parts] for path in report.paths.values()][-2:] == [["R1"], []]


def test_export_retains_every_combination_even_when_no_current_flows(tmp_path, monkeypatch):
    perf = replace(in_processes(monkeypatch, 2), gpu=False)
    report = measure(profiles.example(scan(FULL_DEMO)), performance=perf)
    assert report.workers == 2
    book = load_workbook(export(report, tmp_path / "switches.xlsx", "mOhm"))
    cases = conditions(report)
    for sheet, col in (("DCR", "L"), ("NET", "N")):
        assert [book[sheet][f"{col}{n}"].value for n in range(5, 9)] == cases
    assert book["DCR"]["G5"].value == pytest.approx(EXPECTED * 1000)
    assert book["DCR"]["I8"].value == PAIR[1]
    assert book["DCR"]["G8"].value is None and book["DCR"]["H8"].value == "OPEN"
    assert {c.value for c in book["SPICE"]["J"][4:]} == set(cases[:3])
    table = list(book["Switches"].values)[4:]
    assert len(table) == 8
    assert table[-2][1:] == (cases[-1], "K1", "RELAY", "Relay", "OFF", "직접 입력", "조합")
    assert table[-1][1:] == (cases[-1], "R1", "R70", "Switch", "OFF", "전체 개방", "조합")
    book.close()


def test_three_state_model_leakage_and_deliberate_open_are_distinct(tmp_path):
    board = drawing(tmp_path, ("R1 1 2 70m", "C1 1 2 10p"))
    lib = ".subckt NC p q a b\nRleak p q 100k\nRcoil a b 200\n.ends"
    swap = State("누설", lib, "NC", ("2", "3", "1", "8"))
    board = applied(board, {"RELAY": Device("Relay", (ON, swap, OPEN))})
    report = measure(board)
    assert conditions(report) == ["K1=ON", "K1=누설", "K1=OFF"]
    assert report.rows[0].ohm == pytest.approx(0.11 + VIA)
    assert report.rows[1].ohm == pytest.approx(100000.07 + VIA, rel=1e-7)
    assert report.rows[2].status == "OPEN"
    assert all("COIL_N" not in p.nets for p in report.paths.values())


def test_same_component_different_refs_are_independent_and_fixed_state_is_a_snapshot(tmp_path):
    board = drawing(tmp_path, (".Connect R2 R20", ".Connect R2 R70"))
    both = measure(applied(board, {"R70": BOTH}))
    assert conditions(both) == ["R1=ON · R2=ON", "R1=ON · R2=OFF", "R1=OFF · R2=ON", "R1=OFF · R2=OFF"]
    assert both.rows[2].ohm == pytest.approx(0.16 + VIA)
    assert both.rows[3].status == "OPEN"
    fixed = {"R2": "OFF"}
    updated = applied(board, {"R70": replace(BOTH, fixed=fixed)})
    fixed["R2"] = "ON"
    report = measure(updated)
    assert conditions(report) == ["R1=ON · R2=OFF", "R1=OFF · R2=OFF"]
    assert report.rows[0].ohm == pytest.approx(0.11 + VIA) and report.rows[1].status == "OPEN"
    assert report.board.assignments["R70"].fixed["R2"] == "OFF"
    assert not board.assignments


def branches(tmp_path, links):
    nets = list(dict.fromkeys(n for link in links for n in link))
    nodes = {net: f"Node{i}::{net}" for i, net in enumerate(nets, 1)}
    lines = [".Package $PCB", "Signal$TOP Thickness=20u Width=100u Conductivity=5e7"]
    for i, name in enumerate(nodes.values()):
        lines.append(f"{name} X={i}mm Y=0mm Layer=Signal$TOP")
    lines.append(".EndPackage")
    for i, (a, b) in enumerate(links):
        lines += [f".Connect K{i} SW", f"1 $PCB.{nodes[a]}", f"2 $PCB.{nodes[b]}", ".EndC"]
    lines.extend([".Connect P1 SRC", f"1 $PCB.{nodes['A']}", ".EndC", ".Connect P2 DST"])
    for net in ("B", "C"):
        if net in nodes:
            lines.append(f"{net} $PCB.{nodes[net]}")
    lines.extend([".EndC", ".End"])
    target = tmp_path / "switch.spd"
    target.write_text("\n".join(lines), encoding="utf8")
    return scan(target)


def test_only_switches_on_each_net_pair_are_combined(tmp_path):
    board = branches(tmp_path, [("A", "B"), ("A", "C"), ("C", "D")])
    contact = Device("Relay", (State("NC", "R1 1 2 40m"), State("NO", "R1 1 2 120m"), OPEN))
    board = applied(board, {"SW": contact})
    args = (board, Port("SRC"), Port("DST"), MODES[0])
    assert [p.net for p in plan(*args, full=True)] == ["A → B", "A → C"]
    report = calculate(*args, [("A", "B"), ("A", "C")], full=True)
    assert conditions(report) == ["K0=NC", "K0=NO", "K0=OFF", "K1=NC", "K1=NO", "K1=OFF"]
    assert [r.ohm for r in report.rows] == pytest.approx([0.04, 0.12, None] * 2)


def test_two_poles_of_one_relay_change_together_without_shorting_the_poles(tmp_path):
    board = branches(tmp_path, [("A", "C"), ("C", "B")])
    text = board.path.read_text(encoding="utf8")
    text = text.replace(
        ".EndC\n.Connect K1 SW\n1 $PCB.Node2::C\n2 $PCB.Node3::B", "3 $PCB.Node2::C\n4 $PCB.Node3::B"
    )
    board.path.write_text(text, encoding="utf8")
    board = scan(board.path)
    left = State("Left", "R1 1 2 40m\nC1 3 4 1p")
    right = State("Right", "C1 1 2 1p\nR1 3 4 80m")
    both = State("Both", "R1 1 2 40m\nR2 3 4 80m")
    configured = applied(board, {"SW": Device("Relay", (left, right, both))})
    report = calculate(configured, Port("SRC"), Port("DST"), MODES[0], [("A", "B")], full=True)
    assert conditions(report) == ["K0=Left", "K0=Right", "K0=Both"]
    assert [r.ohm for r in report.rows] == pytest.approx([None, None, 0.12])


def test_many_switches_require_fixing_only_the_gate_that_isolates_them(tmp_path):
    chain = ["A", *(f"N{i}" for i in range(18)), "B"]
    board = branches(tmp_path, list(pairwise(chain)))
    switch = Device("Switch", (State("ON", "R 1 2 1m"), OPEN))

    def run(fixed):
        configured = applied(board, {"SW": replace(switch, fixed=fixed)})
        return calculate(configured, Port("SRC"), Port("DST"), MODES[0], [("A", "B")], full=True)

    with pytest.raises(ValueError, match="상태 조합 한도"):
        run({})
    stopped = run({"K0": "OFF"})
    assert conditions(stopped) == ["K0=OFF"] and stopped.rows[0].status == "OPEN"
    through = run({f"K{i}": "ON" for i in range(18)})
    assert len(through.rows) == 2
    assert through.rows[0].ohm == pytest.approx(0.019)
    assert through.rows[1].status == "OPEN"


@pytest.mark.parametrize(
    "device,message",
    [
        (Device("Relay", (ON,)), "2개 이상"),
        (Device("Switch", (ON, replace(OPEN, label="on"))), "중복"),
        (Device("Switch", (ON, State("OFF"))), "내용 없음"),
        (Device("Switch", (ON, State("OFF", "D1 1 2 diode"))), "지원하지 않는"),
        (replace(BOTH, fixed={"K1": "ON"}), "RefDes"),
        (replace(BOTH, fixed={"R1": "nope"}), "RefDes"),
        (Device("일반", (ON, OPEN)), "하나만"),
        (Device("일반", (State("일반", "R 1 2 3", order=("1", "1")),)), "핀"),
    ],
)
def test_invalid_device_never_yields_partial_results(device, message):
    with pytest.raises(ValueError, match=message):
        applied(scan(FULL_DEMO), {"R70": device})


def test_stored_model_is_local_to_exact_drawing_and_resettable(tmp_path):
    board = drawing(tmp_path)
    original = board.path.read_bytes()
    source = Device("일반", (State("기본", "R1 1 2 0"),))
    updated = applied(board, {"R70": source, "RELAY": replace(BOTH, fixed={"K1": "OFF"})})
    profiles.save(updated)
    restored = profiles.restore(scan(board.path))
    assert restored.assignments == updated.assignments
    assert measure(restored).rows[0].ohm == pytest.approx(0.04 + VIA)
    assert not profiles.restore(scan(FULL_DEMO)).assignments
    assert board.path.read_bytes() == original
    profiles.save(applied(restored, {}))
    assert not profiles.restore(scan(board.path)).assignments
    assert measure(board).rows[0].ohm == pytest.approx(EXPECTED)
    profiles.save(updated)
    board.path.write_bytes(original + b"\n* revised\n")
    assert not profiles.restore(scan(board.path)).assignments
    with pytest.raises(ValueError):
        profiles.save(updated)
