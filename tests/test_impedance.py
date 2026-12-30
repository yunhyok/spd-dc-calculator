"""The impedance beside a length is that of the traces of its way over the planes of other NETs."""

from math import cosh, e, exp, log, pi, sqrt, tanh

import pytest
from openpyxl import load_workbook
from PySide6.QtWidgets import QApplication

from spd_dc import impedance
from spd_dc.app import Window
from spd_dc.export import export
from spd_dc.measure import MODES, Port, calculate
from spd_dc.spd import scan

MM = 1e-3
WIDE = "Box1::GND+ -5mm -5mm 30mm 10mm"


def microstrip(u, er, t):
    """Hammerstad and Jensen (1980), with their correction for a strip of thickness t.

    u is the width and t the thickness, both over the height of the dielectric. As printed in
    the technical papers of Qucs, "Single microstrip line", equations 11.4 to 11.25.
    """

    def air(u):
        f = 6 + (2 * pi - 6) * exp(-((30.666 / u) ** 0.7528))
        return impedance.ETA0 / (2 * pi) * log(f / u + sqrt(1 + (2 / u) ** 2))

    grown = t / pi * log(1 + 4 * e / (t / tanh(sqrt(6.517 * u)) ** 2))
    u += grown / 2 * (1 + 1 / cosh(sqrt(er - 1)))
    a = 1 + log((u**4 + (u / 52) ** 2) / (u**4 + 0.432)) / 49 + log(1 + (u / 18.1) ** 3) / 18.7
    b = 0.564 * ((er - 0.9) / (er + 3)) ** 0.053
    return air(u) / sqrt((er + 1) / 2 + (er - 1) / 2 * (1 + 10 / u) ** (-a * b))


@pytest.mark.parametrize("u,er", [(1, 4.2), (5, 4.2), (0.2, 10.0)])
def test_strip_over_a_plane_is_what_hammerstad_and_jensen_give(u, er):
    found = impedance.line(float(u), 0.02, 1.0, (((1.0, er),), True), ((), False))
    assert found == pytest.approx(microstrip(u, er, 0.02), rel=3e-3)


def stripline(w, t, er):
    """A strip of width w and thickness t midway between two planes that are 1 apart.

    The closed form of the stripline calculator of Qucs-S, getZ0fromWidth in
    qucs-transcalc/stripline.cpp, which names equations 4.80 to 4.84 of its reference.
    """
    m = 2 / (1 + 2 * t / 3 * (1 - t))
    grown = t / (pi * (1 - t)) * (1 - log((t / (2 - t)) ** 2 + (0.0796 * t / (w + 1.1 * t)) ** m) / 2)
    a = 1 / (w / (1 - t) + grown)
    return 30 / sqrt(er) * log(1 + 4 / pi * a * (8 / pi * a + sqrt((8 / pi * a) ** 2 + 6.27)))


@pytest.mark.parametrize("w,t", [(1.0, 0.02), (0.1, 0.02), (0.3, 0.035)])
def test_strip_between_two_planes_is_what_the_closed_form_gives(w, t):
    half = ((((1 - t) / 2, 4.0),), True)
    assert impedance.line(w, t, 4.0, half, half) == pytest.approx(stripline(w, t, 4.0), rel=3e-3)


def drawing(
    tmp_path, layer="TOP", medium="Permittivity = 4.2", copper=(("IN", WIDE),), more=(), wide="0.4mm"
):
    """Two traces in a row, 0.2 mm and 0.4 mm wide, and boxes of another NET on other layers."""
    lines = [".Package $P"]
    for name, box in copper:
        lines += [f".Shape Pour{name}", box, ".EndShape"]
    for name in ("TOP", "IN", "BOTTOM"):
        lines.append(f"Signal${name} Thickness = 35u Conductivity = 5.8e7 Width = 0.2mm")
        lines += [f"Patch{name} Shape = Pour{name} Layer = Signal${name}"] * (name in dict(copper))
        if name != "BOTTOM":
            lines.append(f"Medium${name} Thickness = {'0.2mm' if name == 'TOP' else '0.3mm'} {medium}")
    lines += [
        f"Node1!!1::SIG X = 0mm Y = 1mm Layer = Signal${layer}",
        f"Node2::SIG X = 10mm Y = 1mm Layer = Signal${layer}",
        f"Node3!!2::SIG X = 20mm Y = 1mm Layer = Signal${layer}",
        "Trace1::SIG StartingNode = Node1!!1::SIG EndingNode = Node2::SIG Width = 0.2mm",
        f"Trace2::SIG StartingNode = Node2::SIG EndingNode = Node3!!2::SIG Width = {wide}",
        ".EndPackage",
        *more,
        ".Connect U1 DUT",
        "1 $P.Node1!!1::SIG",
        ".EndC",
        ".Connect J1 LGA",
        "2 $P.Node3!!2::SIG",
        ".EndC",
        ".End",
    ]
    path = tmp_path / "Line.spd"
    path.write_text("\n".join(lines) + "\n", encoding="utf8")
    return scan(path)


def measured(board):
    report = calculate(board, Port("DUT"), Port("LGA"), MODES[0], ["SIG"])
    assert report.rows[0].status == "OK" and report.rows[0].length.total == pytest.approx(20 * MM)
    return report.rows[0].impedance, report.stats["SIG"][1]


def test_way_has_the_impedance_of_its_traces_over_the_plane_of_another_net(tmp_path, monkeypatch):
    under = (((0.2 * MM, 4.2),), True)
    narrow, wide = (impedance.line(w * MM, 35e-6, 1.0, under, ((), False)) for w in (0.2, 0.4))
    assert 40 < wide < narrow < 80
    found, notes = measured(drawing(tmp_path))
    assert found == pytest.approx(((narrow + wide) / 2, wide, narrow, 20 * MM), rel=1e-12)
    assert notes == ""
    # The plane ends under the middle of the wide trace, which then has none.
    part = "Box1::GND+ -5mm -5mm 20mm 10mm"
    assert measured(drawing(tmp_path, copper=(("IN", part),)))[0] == pytest.approx(
        (narrow, narrow, narrow, 10 * MM), rel=1e-12
    )
    # Copper of the NET itself is no plane, and neither is a pad too small to lie under the trace.
    for box in ("Box1::SIG+ -5mm -5mm 30mm 10mm", "Box1::GND+ 4.8mm 0.8mm 0.4mm 0.4mm"):
        assert measured(drawing(tmp_path, copper=(("IN", box),))) == (None, "")
    # A taper has the impedance of its mean width, to two figures.
    taper = measured(drawing(tmp_path, wide="0.213mm EndingWidth = 0.4mm"))[0]
    assert taper.low == pytest.approx(
        impedance.line(0.31 * MM, 35e-6, 1.0, under, ((), False)), rel=1e-12
    )
    # The permittivity of a model of the drawing is that of its row nearest 1 GHz.
    model = [".Material", ".DielectricModel FR4", "*Frequency(MHz) Permittivity LossTangent"]
    model += ["100 4.5 0.02", "1.0e3 4.2 0.02", "1e4 3.9 0.02", ".EndDielectricModel", ".EndMaterial"]
    assert measured(drawing(tmp_path, medium="Material = FR4", more=model))[0] == found
    # Without a permittivity the remark says why there is no impedance.
    assert measured(drawing(tmp_path, medium="")) == (None, impedance.UNKNOWN)
    # More copper than a process keeps costs the impedance, and not the resistance.
    monkeypatch.setattr(impedance, "LIMIT", 0)
    impedance._planes.clear()
    assert measured(drawing(tmp_path)) == (None, f"특성 임피던스 미산출 · {impedance.CROWDED}")


def test_trace_between_two_planes_takes_the_layers_on_either_side(tmp_path):
    over, under = (((0.2 * MM, 4.2),), True), (((0.3 * MM, 4.2),), True)
    both = [impedance.line(w * MM, 35e-6, 4.2, under, over) for w in (0.2, 0.4)]
    board = drawing(tmp_path, layer="IN", copper=(("TOP", WIDE), ("BOTTOM", WIDE)))
    assert measured(board)[0] == pytest.approx((sum(both) / 2, both[1], both[0], 20 * MM), rel=1e-12)
    # With the plane over it alone, the dielectric under the trace and the air beyond count too.
    air = (((0.3 * MM, 4.2), (35e-6, 1.0)), False)
    alone = [impedance.line(w * MM, 35e-6, 4.2, air, over) for w in (0.2, 0.4)]
    assert alone[0] > both[0]
    board = drawing(tmp_path, layer="IN", copper=(("TOP", WIDE),))
    assert measured(board)[0] == pytest.approx((sum(alone) / 2, alone[1], alone[0], 20 * MM), rel=1e-12)


def test_window_and_workbook_show_the_impedance(tmp_path):
    app = QApplication.instance() or QApplication([])
    board = drawing(tmp_path)
    report = calculate(board, Port("DUT"), Port("LGA"), MODES[0], ["SIG"])
    ohm = report.rows[0].impedance
    window = Window()
    window.loaded(board)
    window.finished(report)
    assert window.values.headers[2:5] == ["길이 (mm)", "Z0 (Ω)", "상태"]
    assert window.values.rows[0][2:5] == (20.0, round(ohm.ohm, 2), "OK")
    window.result_table.setCurrentIndex(window.values.index(0, 0))
    assert (
        f"특성 임피던스 {ohm.ohm:.4g} Ω   ·   최소 {ohm.low:.4g} Ω   ·   최대 {ohm.high:.4g} Ω"
        "   ·   산출 구간 20 mm" in window.note.text()
    )
    book = load_workbook(export(report, tmp_path / "Line.xlsx", "mOhm"), read_only=True)
    head, row = list(book["DCR"].iter_rows(min_row=4, max_row=5, values_only=True))
    assert head[8:15] == (
        "길이 (mm)",
        "배선 (mm)",
        "비아 (mm)",
        "Z0 (Ω)",
        "Z0 최소 (Ω)",
        "Z0 최대 (Ω)",
        "Z0 구간 (mm)",
    )
    assert row[11:15] == pytest.approx((ohm.ohm, ohm.low, ohm.high, 20.0))
    window.close()
    app.processEvents()
