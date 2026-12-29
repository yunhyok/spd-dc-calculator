"""Names whose bytes are neither UTF-8 nor CP949 are read, kept apart and carried to the results."""

import itertools
import json
import os
import random
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from openpyxl import load_workbook
from PySide6.QtWidgets import QApplication, QMessageBox
from test_parallel import in_processes

from spd_dc import preferences, runlog, spd
from spd_dc.app import Window, apply_theme
from spd_dc.export import export
from spd_dc.measure import MODES, Port, calculate
from spd_dc.model import Settings
from spd_dc.spd import decode, scan

DEMO = Path(__file__).resolve().parents[1] / "spd_dc" / "Demo.spd"
SRC, DST = Port("DUT"), Port("LGA")
# The byte of µ in Latin-1 before a digit. It starts no character of UTF-8, and no character of
# CP949 has a digit for its second byte. Before a letter the two would be a syllable of CP949.
NET, SHAPE, LAYER = b"V\xb53D", b"Po\xb50r", b"Signal$T\xb50P"
POWER = ((b"VDD", NET), (b"Pour", SHAPE))
HANGUL = "전원".encode("cp949")
# Away from 25 °C a material that is not found by its name measures otherwise than one that is.
WARM = Settings(temperature=60.0)


def lines_of_the_demo():
    """Bytes of the demo as the repository holds them: a checkout on Windows may end lines in CR LF."""
    return DEMO.read_bytes().replace(b"\r\n", b"\n")


def drawing(folder, *changes, name="Names.spd"):
    """The demo with some of its bytes replaced."""
    data = lines_of_the_demo()
    for old, new in changes:
        assert old in data
        data = data.replace(old, new)
    path = folder / name
    path.write_bytes(data)
    return path


def resistance(board, source=SRC, destination=DST, notes=(), **more):
    report = calculate(board, source, destination, MODES[0], sorted(board.nets), WARM, **more)
    assert {row.status for row in report.rows} == {"OK"}, report.stats
    # A name that is not found where it is used leaves a note, as a PadStack without its pads does.
    assert {note for _, note in report.stats.values() if note} == set(notes), report.stats
    return {row.net: row.ohm for row in report.rows}


@pytest.fixture
def demo():
    """Resistance of the three NETs of the demo, which no other name for them changes."""
    measured = resistance(scan(DEMO))
    cold = calculate(scan(DEMO), SRC, DST, MODES[0], ["VDD"], Settings(temperature=25.0))
    assert measured["VDD"] > 1.1 * cold.rows[0].ohm
    return measured


def renamed(demo, **names):
    """What the demo measures, under the names that a drawing gave its NETs."""
    return pytest.approx({names.get(net, net): ohm for net, ohm in demo.items()}, rel=1e-12)


@pytest.mark.parametrize(
    "written,read",
    [(SHAPE, "Po\\xb50r"), ("Poµ0r".encode(), "Poµ0r"), ("전원면".encode("cp949"), "전원면")],
    ids=["neither", "utf-8", "cp949"],
)
def test_shape_name_in_any_bytes_is_read(tmp_path, demo, written, read):
    # The first is the drawing that was reported: scan() ended in a UnicodeDecodeError.
    board = scan(drawing(tmp_path, (b"Pour", written)))
    assert list(board.shapes["VDD"]) == [read] and board.patches[read][0] == "Signal$TOP"
    assert resistance(board) == renamed(demo)


def test_net_and_shape_of_other_bytes_reach_the_results_the_log_and_excel(tmp_path, demo, monkeypatch):
    net, shape = "V\\xb53D", "Po\\xb50r"
    board = scan(drawing(tmp_path, *POWER))
    assert board.nets == {"CLK": "Signal", "DATA": "Signal", net: "PWR"}
    assert list(board.shapes) == [net] and list(board.shapes[net]) == [shape]
    assert board.patches[shape][0] == "Signal$TOP" and len(board.objects[net]) == 5
    assert board.terminals[net] == scan(DEMO).terminals["VDD"]
    records = []
    with runlog.RunLog("DCR") as log:

        def both(message):
            records.append(message)
            log(message)

        report = calculate(board, SRC, DST, MODES[0], sorted(board.nets), WARM, log=both)
    assert {row.net: row.ohm for row in report.rows} == renamed(demo, VDD=net)
    assert [row.status for row in report.rows] == ["OK"] * 3
    # The pour is the only copper of this NET, so the result tells that its Shape was found.
    assert report.stats[net][0]["sheets"] == 1 and report.stats[net][0]["traces"] == 0
    assert any(message.startswith(f"[{net}] ") for message in records)
    assert f"[{net}] " in log.path.read_text(encoding="utf-8-sig")
    # Worker processes read the names from the drawing themselves.
    apart = calculate(
        board, SRC, DST, MODES[0], sorted(board.nets), WARM, performance=in_processes(monkeypatch)
    )
    assert apart.workers == 2
    assert {row.net: row.ohm for row in apart.rows} == renamed(demo, VDD=net)
    book = load_workbook(export(report, tmp_path / "names.xlsx", "Ohm"))
    try:
        measured = {row[0]: row[6] for row in book["DCR"].iter_rows(min_row=5, values_only=True)}
        assert measured == renamed(demo, VDD=net)
        assert net in [row[0] for row in book["NET"].iter_rows(min_row=5, values_only=True)]
        pins = list(book["Pins"].iter_rows(min_row=5, values_only=True))
        assert sum(row[0] == net for row in pins) == 5
    finally:
        book.close()


@pytest.mark.parametrize(
    "old,new,read,where",
    [
        (b"Signal$TOP", LAYER, "Signal$T\\xb50P", lambda b: b.layers),
        (b"PAD", b"P\xb54D", "P\\xb54D", lambda b: b.pads),
        (b"Copper", b"C\xb50pper", "c\\xb50pper", lambda b: b.metals),
        (b"DUT", b"D\xb50T", "D\\xb50T", lambda b: b.components),
        (b"U1", b"U\xb51", "U\\xb51", lambda b: b.components["DUT"]),
        (b"A1", b"A\xb51", "A\\xb51", lambda b: [p.name for p in b.components["LGA"]["J1"]["DATA"]]),
        (b"$Demo", b"$Dem\xb5", "$Dem\\xb5", lambda b: [b.package["name"]]),
        (b"Node7!!", b"Node7\xb5!!", "Node7\\xb5!!3", lambda b: b.terminals["VDD"]),
    ],
    ids=["layer", "padstack", "material", "component", "refdes", "pin", "package", "node"],
)
def test_every_kind_of_name_may_hold_other_bytes(tmp_path, demo, old, new, read, where):
    board = scan(drawing(tmp_path, (old, new)))
    assert read in where(board)
    source = Port(read) if old == b"DUT" else SRC
    assert resistance(board, source) == renamed(demo)


def test_other_bytes_on_a_continued_line_and_in_an_object_that_is_not_read(tmp_path, demo):
    layer = b"Signal$TOP Thickness = 35u Material = Copper"
    board = scan(
        drawing(
            tmp_path,
            (layer, b"Signal$TOP Thickness = 35u\n+ Material = Copper"),
            (b"Copper", b"C\xb50pper"),
            (b".PadStackDef PAD", b"ClippedTrace1::VDD X = 0\n.PadStackDef PAD"),
            (b"VDD", NET),
        )
    )
    assert board.layers["Signal$TOP"].attrs["material"] == "C\\xb50pper"
    assert board.skipped == {"V\\xb53D": {"ClippedTrace": 1}}
    found = resistance(board, notes=["해석 제외 객체 · ClippedTrace 1개"])
    assert found == renamed(demo, VDD="V\\xb53D")


def test_names_next_to_a_quote_and_to_an_equals_sign(tmp_path, demo):
    # A value may stand in quotes, and nothing need stand between it and the sign before it.
    board = scan(
        drawing(
            tmp_path,
            (b"Layer = Signal$TOP", b'Layer="Signal$TOP"'),
            (b"Material = Copper", b"Material=Copper"),
            (b"PadStack = PAD", b"PadStack=PAD"),
            (b"Signal$TOP", "Signal$상부".encode("cp949")),
            (b"Copper", b"C\xb50pper"),
            (b"PAD", b"\xc8\xa3"),
            (b"VDD", HANGUL),
        )
    )
    assert "Signal$상부" in board.layers and "ȣ" in board.pads and "c\\xb50pper" in board.metals
    assert resistance(board) == renamed(demo, VDD="전원")


def test_stackup_sheet_names_a_layer_of_other_bytes(tmp_path):
    angle = b".TrapezoidalTraceAngle Layer=Signal$TOP Angle=75\n.EndPackage"
    board = scan(drawing(tmp_path, (b".EndPackage", angle), (b"Signal$TOP", LAYER)))
    report = calculate(board, SRC, DST, MODES[0], ["DATA"])
    book = load_workbook(export(report, tmp_path / "stackup.xlsx", "Ohm"))
    try:
        layers = list(book["Stackup"].iter_rows(min_row=5, values_only=True))
        assert layers[0][:4] == ("Signal$T\\xb50P", 35, 75, "SPD")
    finally:
        book.close()


def test_names_that_differ_in_one_byte_are_different_nets(tmp_path, demo):
    # Two NETs whose names differ in a byte that is no character, and a third whose name is, in
    # ASCII, the very characters that the first is shown with.
    board = scan(drawing(tmp_path, (b"VDD", NET), (b"CLK", b"V\xb63D"), (b"DATA", b"V\\xb53D")))
    assert board.nets == {"V\\x5cxb53D": "Signal", "V\\xb63D": "Signal", "V\\xb53D": "PWR"}
    assert board.inactive == {"V\\x5cxb53D"}
    assert {net: len(rows) for net, rows in board.objects.items()} == {
        "V\\x5cxb53D": 3,
        "V\\xb63D": 7,
        "V\\xb53D": 5,
    }
    expected = renamed(demo, VDD="V\\xb53D", CLK="V\\xb63D", DATA="V\\x5cxb53D")
    assert resistance(board) == expected


def test_other_bytes_leave_a_cp949_name_on_their_line_as_it_is(tmp_path, demo):
    # The lines of the Nodes hold the NET in CP949 and a layer that is neither. The row of the
    # .NetList holds it before a group that is neither, and with nothing between the two but ->.
    group = (b" VDD -> PowerNets", b" VDD->Pow\xb50rNets")
    board = scan(drawing(tmp_path, group, (b"VDD", HANGUL), (b"Signal$TOP", LAYER), (b"Pour", SHAPE)))
    assert set(board.nets) == {"CLK", "DATA", "전원"} and "Signal$T\\xb50P" in board.layers
    assert list(board.shapes["전원"]) == ["Po\\xb50r"]
    assert resistance(board) == renamed(demo, VDD="전원")


@pytest.mark.parametrize(
    "changes,read,where",
    [
        # The line of the layer holds its name alone, those of the Nodes hold it beside the NET.
        ([(b"Signal$TOP", b"Signal$\xc8\xa3")], "Signal$ȣ", lambda b: b.layers),
        # The line of the Shape holds its name alone, that of the Patch holds it beside the layer.
        (
            [(b"Pour", b"\xc8\xa3"), (b"Signal$TOP", "Signal$상부".encode("cp949"))],
            "ȣ",
            lambda b: b.shapes["전원"],
        ),
    ],
    ids=["layer", "shape"],
)
def test_name_reads_the_same_whatever_else_its_line_holds(tmp_path, demo, changes, read, where):
    # The bytes of 호 in CP949 are also a character of UTF-8. Read by the line, the name was that
    # character where it stood alone and 호 beside a name that is CP949 only: two names, and the
    # NET ended in an error.
    assert b"\xc8\xa3".decode("cp949") == "호" and b"\xc8\xa3".decode() == "ȣ"
    board = scan(drawing(tmp_path, (b"VDD", HANGUL), *changes))
    assert read in where(board)
    assert resistance(board) == renamed(demo, VDD="전원")


@pytest.mark.parametrize(
    "package,node",
    [
        ("패키지".encode("cp949"), b"Node\xc8\xa37!!"),
        (b"P\xb54D", "Node전7!!".encode("cp949")),
        ("패키지".encode(), "Node전7!!".encode("cp949")),
        ("패키지".encode("cp949"), b"node\xc8\xa37!!"),
    ],
    ids=["cp949-utf8", "neither-cp949", "utf8-cp949", "lower-case"],
)
def test_node_reads_the_same_after_the_name_of_its_package(tmp_path, demo, package, node):
    # A pin names its Node after the package, "$Package.Node7!!3". Read as one name with the
    # package, the Node was not the Node of its own row, and the NET ended in an error.
    board = scan(drawing(tmp_path, (b"$Demo", b"$" + package), (b"Node7!!", node)))
    assert board.package["name"] == "$" + decode(package)
    assert decode(node + b"3") in board.terminals["VDD"]
    assert resistance(board) == renamed(demo)


def two_spellings(folder, net, cp949, *changes):
    """The demo with one NET as 전원: in CP949 on the lines that start as given, else in UTF-8."""
    path = drawing(folder, *changes, name="Two.spd")
    lines = [
        line.replace(net, HANGUL if line.startswith(cp949) else "전원".encode())
        for line in path.read_bytes().split(b"\n")
    ]
    path.write_bytes(b"\n".join(lines))
    return path


def test_net_spelled_in_utf8_and_in_cp949_keeps_the_rows_of_both(tmp_path):
    # A second pour over the hole that the circle cuts. In the order of the drawing it fills the
    # hole; ahead of the circle it would be cut with the first.
    hole = b"Circle1::VDD- Sub-element 6mm 3mm 1mm\n"
    filled = (hole, hole + b"Box2::VDD+ 4mm 1mm 4mm 4mm\n")
    plain = resistance(scan(drawing(tmp_path, filled, name="One.spd")))
    assert plain["VDD"] < 0.95 * resistance(scan(DEMO))["VDD"]
    # The circle is spelled in UTF-8 between two pours in CP949, as are three of the five Nodes.
    cp949 = (b"Node7", b"Node8", b"Box1", b"Box2", b"3 ", b"4 ")
    board = scan(two_spellings(tmp_path, b"VDD", cp949, filled))
    assert set(board.nets) == {"CLK", "DATA", "전원"}
    rows = board.objects["전원"]
    assert len(rows) == 5 and list(rows) == sorted(rows)
    assert list(board.shapes) == ["전원"] and list(board.shapes["전원"]) == ["Pour"]
    pour = board.shapes["전원"]["Pour"]
    assert len(pour) == 3 and list(pour) == sorted(pour)
    assert resistance(board) == renamed(plain, VDD="전원")


def test_wire_without_a_net_of_its_own_may_name_it_in_two_spellings(tmp_path, demo):
    # A via that names its NET only at its two Nodes, in CP949 above and in UTF-8 below, is a
    # via of that one NET. Between two NETs it is left out, as before.
    via = b"Via1::CLK UpperNode = Node4::CLK LowerNode = Node5::CLK"
    mixed = b"Via1 UpperNode = Node4::" + HANGUL + b" LowerNode = Node5::" + "전원".encode()
    cp949 = (b"Node3", b"Node4", b"Trace2", b"2 ", b" ")
    path = two_spellings(tmp_path, b"CLK", cp949, (via, b"Via1 @"))
    path.write_bytes(path.read_bytes().replace(b"Via1 @", mixed))
    board = scan(path)
    assert not board.notes and len(board.objects["전원"]) == 7
    assert resistance(board) == renamed(demo, CLK="전원")
    other = scan(drawing(tmp_path, (via, b"Via1 UpperNode = Node4::CLK LowerNode = Node5::DATA")))
    assert other.notes == ["NET을 식별할 수 없는 배선 제외"] and len(other.objects["CLK"]) == 6


@pytest.mark.parametrize(
    "changes,read,where",
    [
        ([(b".Connect J1 LGA", b".Connect \xc1\xa61 \xc2\xa0")], "혻", lambda b: b.components),
        (
            [(b"VDD", HANGUL), (b"Copper", "구리".encode("cp949")), (b"PAD", b"\xc2\xa0")],
            "혻",
            lambda b: b.pads,
        ),
        (
            [(b"VDD", HANGUL), (b"Copper", "구리".encode("cp949")), (b"PAD", b"P\xc2\x85D")],
            "P혚D",
            lambda b: b.pads,
        ),
    ],
    ids=["component", "padstack", "within"],
)
def test_syllable_that_utf8_reads_as_blank_space_stays_in_its_name(
    tmp_path, demo, changes, read, where
):
    # The bytes of 혻 and 혚 in CP949 are U+00A0 and U+0085 in UTF-8, at which text is cut into
    # words. Beside a name that is CP949 only, their line was read as CP949 before, and still is.
    assert "혻".encode("cp949") == "\xa0".encode() and "혚".encode("cp949") == "\x85".encode()
    board = scan(drawing(tmp_path, *changes))
    assert read in where(board)
    found = resistance(board, destination=Port(read) if read in board.components else DST)
    assert found == renamed(demo, **({"VDD": "전원"} if "전원" in board.nets else {}))


def test_blank_space_outside_ascii_parts_words_on_a_line_of_utf8_as_before(tmp_path, demo):
    # On a line that is UTF-8 the same bytes are the blank space that they were.
    for blank in ("\xa0", "\x85", "\u3000"):
        between = (b"X = 1mm Y = 1mm Layer", b"X = 1mm" + blank.encode() + b"Y = 1mm Layer")
        board = scan(
            drawing(tmp_path, between, (b".Connect U1 DUT", b".Connect U1" + blank.encode() + b"DUT"))
        )
        assert resistance(board) == renamed(demo)


def test_name_that_had_to_be_spelled_stays_one_word(tmp_path, demo):
    # Bytes that are blank space in UTF-8, beside a byte that neither reads. Text is cut into words
    # at blank space, and what was cut off a name would be read as the next field of its row.
    net, shape, pin = b"V\xb5\xc2\xa03", b"Po\xb5\xe3\x80\x80r", b"\xc2\x85\xb5"
    read = [decode(raw) for raw in (net, shape, pin)]
    assert read == ["V\\xb5\\xc2\\xa03", "Po\\xb5\\xe3\\x80\\x80r", "\\xc2\\x85\\xb5"]
    board = scan(drawing(tmp_path, (b"VDD", net), (b"Pour", shape), (b"B2", pin)))
    assert list(board.shapes[read[0]]) == [read[1]] and len(board.objects[read[0]]) == 5
    assert read[2] in [found.name for found in board.components["LGA"]["J1"][read[0]]]
    assert resistance(board) == renamed(demo, VDD=read[0])
    blanks = [chr(code) for code in range(128, sys.maxunicode + 1) if chr(code).isspace()]
    assert {"\x85", "\xa0", "\u2028", "\u3000"} <= set(blanks)
    for blank in map(str.encode, blanks):
        for raw in (blank + b"\xff", b"\xff" + blank, b"A\xff" + blank + b"9"):
            assert decode(raw).isascii() and decode(b"N::" + raw + b" X").split() == [
                f"N::{decode(raw)}",
                "X",
            ]


def test_bytes_replaced_at_random_end_in_no_decoding_error(tmp_path):
    # Whatever takes the place of a byte of the drawing, reading and calculating end with a
    # result or with the program's own error for a drawing it cannot read, a ValueError, and not
    # with the one that decoding raises, which is a ValueError too.
    demo, rng, read = lines_of_the_demo(), random.Random(11), 0
    path = tmp_path / "Random.spd"
    for _ in range(250):
        data = bytearray(demo)
        for _ in range(rng.randrange(1, 6)):
            at = rng.randrange(len(data))
            if data[at] != ord("\n"):
                data[at] = rng.choice((0xB5, 0xC8, 0xA3, ord("\\"), rng.randrange(0x80, 0x100)))
        path.write_bytes(data)
        try:
            board = scan(path)
            report = calculate(board, SRC, DST, MODES[0], sorted(board.nets))
            read += 1
        except ValueError as error:
            assert not isinstance(error, UnicodeError), bytes(data)
            continue
        # The error of one NET does not end the calculation: it is the note of that NET.
        assert not [note for _, note in report.stats.values() if "codec" in str(note)], bytes(data)
    assert read > 100


def test_decode_refuses_no_bytes_and_spells_them_as_text():
    assert decode(SHAPE) == "Po\\xb50r"
    assert decode(HANGUL) == decode("전원".encode()) == "전원"
    # What is UTF-8 in a name stays, and a name that is cut short keeps its bytes.
    assert decode("전원".encode() + b"\xea\xb3") == "전원\\xea\\xb3"
    assert decode(HANGUL + b"\xb0") == "\\xc0\\xfc\\xbf\\xf8\\xb0"
    # Blank space in such a name is spelled with it, and the name stays one word.
    assert decode(b"V\xb5\xc2\xa03 X") == "V\\xb5\\xc2\\xa03 X"
    # A backslash of the drawing is spelled only where it would read as a byte, in either case
    # of the letters: the names of materials are compared without regard to it.
    assert decode(b"Po\\xb50r") == "Po\\x5cxb50r" and decode(b"Po\\x5cxb50r") == "Po\\x5cx5cxb50r"
    assert decode(b"\\XB5 \\xB5") == "\\x5cXB5 \\x5cxB5"
    assert decode(b"C:\\x64\\bin \\x7f \\xg5 \\n") == "C:\\x64\\bin \\x7f \\xg5 \\n"
    for raw in itertools.chain(
        (bytes([a]) for a in range(256)), (bytes([a, b]) for a in range(256) for b in range(256))
    ):
        # Text that Qt, JSON, the log and Excel take: no surrogate stands for a byte.
        decode(raw).encode("utf-8")
    rng = random.Random(1)
    for _ in range(20_000):
        decode(bytes(rng.randrange(256) for _ in range(rng.randrange(40)))).encode("utf-8")


def test_line_that_is_cp949_has_its_blank_space_where_it_had_it_before():
    assert decode("전 ".encode("cp949") + b"\xc2\xa0") == "전 혻" and decode(b"A \xc2\xa0") == "A \xa0"
    # Of all pairs of bytes that both read, these two alone are blank space in a reading, and
    # CP949 reads blank space outside ASCII in one pair of its own.
    both, blank = [], []
    for raw in (bytes([a, b]) for a in range(0x80, 0x100) for b in range(0x40, 0x100)):
        try:
            texts = [raw.decode("cp949")]
        except UnicodeDecodeError:
            continue
        blank += [raw] * texts[0].isspace()
        try:
            texts.append(raw.decode("utf-8"))
        except UnicodeDecodeError:
            continue
        both += [raw] * any(map(str.isspace, texts))
    assert both == [b"\xc2\x85", b"\xc2\xa0"] and blank == [b"\xa1\xa1"]

    def before(line):
        at = 0
        for letter in line.decode("cp949"):
            if letter.isspace():
                yield at
            at += len(letter.encode("cp949"))

    def now(line):
        last, texts = 0, []
        for name in [*spd._FOREIGN.finditer(line), None]:
            end = name.start() if name else len(line)
            yield from (at for at in range(last, end) if chr(line[at]).isspace())
            texts.append(line[last:end].decode("ascii"))
            if name:
                text = spd._utf8(name[0]).decode("utf-8")
                encoding = "utf-8" if text.encode("utf-8") == name[0] else "cp949"
                at = name.start()
                for letter in text:
                    if letter.isspace():
                        yield at
                    at += len(letter.encode(encoding))
                texts.append(text)
                last = name.end()
        assert "".join(texts) == decode(line)

    # Syllables that are CP949 only, ones that UTF-8 reads too, pairs that make up characters
    # of three and four bytes of UTF-8 with their neighbours, and what stands between names.
    high = "c0fc bff8 c8a3 c4a8 c2a0 c285 a1a1 f0a1 eab0 81c2 a041 b0e2 819f eba1 eca1 d9a1 8541"
    atoms = [
        *map(bytes.fromhex, high.split()),
        *b"A z 1 \t = , :: !! -> || .Node . $ + \x1f".split(b" "),
    ]
    atoms += [b" ", b" ", b'"']
    rng, lines, apart, other = random.Random(3), 0, 0, 0
    while lines < 20_000:
        line = b"".join(rng.choice(atoms) for _ in range(rng.randrange(1, 12)))
        try:
            line.decode("utf-8")
            continue
        except UnicodeDecodeError:
            pass
        try:
            whole = line.decode("cp949")
        except UnicodeDecodeError:
            continue
        assert list(now(line)) == list(before(line)), line
        assert len(decode(line).split()) == len(whole.split())
        lines += 1
        apart += any(letter.isspace() and not letter.isascii() for letter in whole)
        other += decode(line) != whole
    # The check is not idle: many of the lines hold such blank space, or read with other letters.
    assert apart > 2000 and other > 2000


def test_decode_gives_different_names_different_texts():
    # Every string of up to five of: the backslash and what follows it in a spelled byte, a
    # letter that may end a character of CP949, bytes that begin or continue one, and what is
    # written between names.
    symbols = [b"\\", b"x", b"5", b"c", b"b", b"8", b"A", b"\xb5", b"\xc2", b"\xa1", b":", b" "]
    texts = {}
    for length in range(6):
        for chosen in itertools.product(symbols, repeat=length):
            raw = b"".join(chosen)
            assert texts.setdefault(decode(raw), raw) == raw
    assert len(texts) == sum(12**length for length in range(6))
    # Nor do they become one where case is not regarded, unless their letters differ in it alone.
    symbols = [b"\\", b"x", b"X", b"5", b"c", b"C", b"b", b"B", b"\xb5", b"\xc2"]
    folded = {}
    for length in range(6):
        for chosen in itertools.product(symbols, repeat=length):
            raw = b"".join(chosen)
            assert folded.setdefault(decode(raw).casefold(), raw.lower()) == raw.lower()
    # Nor where the bytes of blank space (c2 a0) stand beside a byte that nothing reads, written
    # as bytes or as the text that spells them.
    symbols = [b"\\", b"x", b"c", b"2", b"a", b"0", b"\xc2", b"\xa0", b"\xb5"]
    texts = {}
    for length in range(6):
        for chosen in itertools.product(symbols, repeat=length):
            raw = b"".join(chosen)
            assert texts.setdefault(decode(raw), raw) == raw
    assert texts["\\xb5\\xc2\\xa0"] == b"\xb5\xc2\xa0" and texts["\xa0"] == b"\xc2\xa0"


def test_decode_reads_a_name_alike_wherever_it_stands():
    names = [
        *(b"VDD", HANGUL, "전원".encode(), "칩".encode("cp949"), SHAPE, b"V\xb5D", b"\xff\xfe"),
        *(b"Gr\xf6\xdfe", b"a\\xb5", "µ".encode(), b"\xb5", b"Signal$\xc8\xa3", b"\xa1\xa1"),
        *(b"V\xb5\xc2\xa03", b"\xe3\x80\x80\xff"),
    ]
    between = [b" ", b"::", b"!!", b" = ", b"=", b'"', b"\t", b"\n+ ", b",", b"{", b"}", b"->", b"||"]
    rng = random.Random(2)
    for _ in range(20_000):
        chosen = [rng.choice(names if k % 2 == 0 else between) for k in range(rng.randrange(1, 12))]
        assert decode(b"".join(chosen)) == "".join(map(decode, chosen))
    # A NET is the same whether it is taken from a line with its sign and its group or alone.
    for name in names:
        assert decode(b"Box1::" + name + b"+ 0mm 0mm") == f"Box1::{decode(name)}+ 0mm 0mm"
        assert decode(b" " + name + b"->PowerNets") == f" {decode(name)}->PowerNets"
        assert decode(b" " + name + b"||Pow\xb50r") == f" {decode(name)}||Pow\\xb50r"
        assert decode(b"1 $Demo.Node1!!1::" + name) == f"1 $Demo.Node1!!1::{decode(name)}"
    # Nor does the name of a package change the Node that a pin names after it.
    for package, node in itertools.product(names, repeat=2):
        for word in (b".Node", b".node", b".NODE"):
            pin = b"3 $" + package + word + node + b"!!3::VDD"
            assert decode(pin) == f"3 ${decode(package)}{word.decode()}{decode(node)}!!3::VDD"
    # More names than are kept at hand read as they did the first time. A second byte from
    # 0xC0 on continues no character of UTF-8, so these syllables are CP949 alone.
    many = [bytes([0xB0 + k % 25, 0xC0 + k % 63]) + b"%d" % k for k in range(3 * 4096)]
    assert [decode(b"N::" + raw) for raw in many] == ["N::" + raw.decode("cp949") for raw in many]
    assert [decode(raw) for raw in many[:100]] == [raw.decode("cp949") for raw in many[:100]]
    assert spd._known.cache_info().currsize == 4096
    # What is longer than a name may be is read in the same way and is not kept.
    spd._known.cache_clear()
    long = b"\xc0\xfc" * 600
    assert decode(b"N::" + long) == "N::" + "전" * 600
    assert decode(long + b"\xb5 1") == "\\xc0\\xfc" * 600 + "\\xb5 1"
    assert spd._known.cache_info().currsize == 0
    assert decode(b"N::" + long[:1000]) == "N::" + "전" * 500 and spd._known.cache_info().currsize == 1


@pytest.fixture
def desk(monkeypatch):
    """Windows that are closed after the test, a wait for the task of one, and the warnings shown."""
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    errors, windows = [], []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))

    def opened():
        windows.append(Window())
        windows[-1].resize(1000, 600)
        windows[-1].show()
        return windows[-1]

    def wait(window, done=None, seconds=60):
        start = time.monotonic()
        while not (done() if done else window.worker is None):
            app.processEvents()
            time.sleep(0.002)
            assert time.monotonic() - start < seconds
        app.processEvents()

    yield opened, wait, errors
    for window in windows:
        if window.worker:
            window.stop()
        wait(window)
        window.close()
        wait(window, lambda w=window: not (w.examiner and w.examiner[0].is_alive()))


def test_names_of_other_bytes_pass_through_the_window_the_log_excel_and_the_settings(tmp_path, desk):
    opened, wait, errors = desk
    path = drawing(
        tmp_path,
        (b"VDD", NET),
        (b"CLK", b"V\xb63D"),
        (b"DATA", b"V\\xb53D"),
        (b"Pour", SHAPE),
        (b"Signal$TOP", LAYER),
        (b"DUT", b"D\xb50T"),
        (b"U1", b"U\xb51"),
        (b"A1", b"A\xb51"),
    )
    nets = ["V\\x5cxb53D", "V\\xb53D", "V\\xb63D"]
    window = opened()
    window.load(str(path))
    wait(window)
    assert not errors
    # What Qt hands back for each cell is the name: nothing of it is dropped on the way.
    table = window.net_table.model()
    assert [table.index(row, 0).data() for row in range(table.rowCount())] == nets
    assert [table.index(row, 5).data() for row in range(table.rowCount())] == ["–", "●", "–"]
    ports = {window.src.value(), window.dst.value()}
    assert ports == {Port("D\\xb50T", "U\\xb51"), Port("LGA", "J1")}
    for side in (window.src, window.dst):
        assert [side.component.itemText(k) for k in range(2)] == ["D\\xb50T", "LGA"]
    window.search.setText("\\XB6")
    assert [row[0] for row in window.nets.rows] == ["V\\xb63D"]
    window.search.clear()
    window.select_visible()
    assert window.nets.checked == set(nets)
    window.calc.click()
    wait(window)
    assert not errors
    results = window.result_table.model()
    cells = [[results.index(row, k).data() for k in range(8)] for row in range(results.rowCount())]
    assert [row[0] for row in cells] == nets and {row[3] for row in cells} == {"OK"}
    assert {row[0]: row[1] for row in cells} == {
        "V\\x5cxb53D": "24.63054187",
        "V\\xb53D": "0.9599218716",
        "V\\xb63D": "33.50386809",
    }
    assert {"A\\xb51", "U\\xb51"} <= {cell for row in cells for cell in row}
    window.save_to(str(tmp_path / "names.xlsx"))
    wait(window)
    assert not errors and "저장 완료" in window.status.text()
    book = load_workbook(tmp_path / "names.xlsx")
    try:
        assert [row[0] for row in book["DCR"].iter_rows(min_row=5, values_only=True)] == nets
        assert [row[0] for row in book["NET"].iter_rows(min_row=5, values_only=True)] == nets
        pins = list(book["Pins"].iter_rows(min_row=5, values_only=True))
        assert {row[0] for row in pins} == set(nets)
        assert {"D\\xb50T", "U\\xb51", "A\\xb51", "Node2!!A\\xb51"} <= {c for row in pins for c in row}
    finally:
        book.close()
    measured = sorted(runlog.folder().glob("*-DCR-*.log"))[-1].read_text(encoding="utf-8-sig")
    assert all(f"[{net}] NET 시작" in measured for net in nets) and "DCR 계산 완료 · OK 3" in measured
    # The settings keep the names, and the next window finds the ports and the NETs by them.
    window.remember()
    kept = json.loads((preferences.home() / "settings.json").read_text(encoding="utf8"))["drawing"]
    assert kept["nets"] == nets
    window.close()
    second = opened()
    second.load(str(path))
    wait(second)
    assert not errors and "이전 포트와 NET 선택 복원" in second.status.text()
    assert second.nets.checked == set(nets)
    assert {second.src.value(), second.dst.value()} == ports
