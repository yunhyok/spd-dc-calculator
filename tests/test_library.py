"""Model library discovery must not evaluate text or silently reuse stale model data."""

import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from spd_dc import library, spice


def test_recursive_model_selection_and_search(tmp_path):
    folder = tmp_path / "Board" / "저항"
    folder.mkdir(parents=True)
    source = folder / "Pair.LIB"
    text = (
        "* 접점 저항\n"
        ".SUBCKT Forward A\n+ B PARAMS: Rval=5m\nX1 A B leg\n"
        ".SUBCKT leg P N\nR1 P N 10m ; precision\n.ENDS\n.ENDS\n"
        ".PartialCkt Reverse ExtNode = IN OUT\nR IN OUT 50m $ normally open\n.EndP\n"
    )
    source.write_bytes(text.replace("\n", "\r\n").encode("cp949"))
    events = []
    entries = library.scan(tmp_path, progress=lambda *event: events.append(event))
    assert [(e.name, e.pins) for e in entries] == [
        ("Forward", ("A", "B")),
        ("Reverse", ("IN", "OUT")),
    ]
    first, second = entries
    assert first.path == source and "접점" in first.info
    assert first.read() == second.read() == text
    assert spice.convert(first.read(), ("1", "2"), first.name).edges[0][2] == 0.01
    assert library.search(entries, "bOard 저항 pair.LIB 접점 PRECISION FORWARD") == [first]
    assert library.search(entries, "reverse normally") == [second]
    assert library.search(entries, "forward reverse") == []
    assert library.search(entries, "", limit=1) == [first]
    assert library.search(entries, "   ", limit=0) == []
    assert [p for p, _ in events] == sorted(p for p, _ in events)
    assert events[0][0] == 0 and events[-1][0] == 100
    assert list(folder.iterdir()) == [source]


def test_bare_contacts_bom_encodings_invalid_and_large_files(tmp_path, monkeypatch):
    monkeypatch.setattr(library, "_MAX_BYTES", 128)
    bodies = [
        "* 10 µΩ\nRcontact 1 2 R = 10u",
        "S1 3 4 C 0 sw ON ; relay\n.model sw SW(Ron=1 Roff=1g)",
        ".param value = 3m\nR1 1 2 value",
    ]
    (tmp_path / "a.mod").write_bytes(bodies[0].encode("utf-16"))
    (tmp_path / "b.cir").write_bytes(bodies[1].encode("utf-8-sig"))
    (tmp_path / "c.txt").write_text(bodies[2])
    (tmp_path / "binary.mod").write_bytes(b"R1 1 2 0.1\n\x00")
    (tmp_path / "large.inc").write_bytes(b"R1 1 2 0.1\n*" + b"_" * 128)
    (tmp_path / "board.spd").write_text(bodies[1])
    (tmp_path / "readme.txt").write_text("Read this model documentation first.\n* R 1 2 0")
    (tmp_path / "broken.ckt").write_text(".SUBCKT Broken A B\nR1 A B 1")
    (tmp_path / "external.spi").write_text(".include other.lib\nR1 A B 1")
    entries = library.scan(tmp_path)
    assert [e.read() for e in entries] == bodies
    assert all(e.name == "" and e.pins == () for e in entries)
    assert library.search(entries, "10 uΩ") == entries[:1]


def test_read_reopens_and_revalidates_model_after_indexing(tmp_path):
    path = tmp_path / "part.sp"
    text = ".subckt Part A B\nR1 A B 0\n.ends"
    path.write_text(text)
    (entry,) = library.scan(tmp_path)
    changed = text.replace("0", "0.25")
    path.write_text(changed)
    assert entry.read() == changed
    path.write_text(text.replace("A B", "B A"))
    with pytest.raises(ValueError, match="변경"):
        entry.read()
    path.write_bytes(b"\x00")
    with pytest.raises(ValueError, match="바이너리"):
        entry.read()


def test_reparse_points_at_root_nested_folder_and_file(tmp_path, monkeypatch):
    folder = tmp_path / "nested"
    folder.mkdir()
    file = folder / "part.spi"
    file.write_text("R1 1 2 1m")
    (entry,) = library.scan(tmp_path)
    original = Path.lstat

    def lstat(path):
        status = original(path)
        if path == _link:
            return SimpleNamespace(
                st_mode=status.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        return status

    monkeypatch.setattr(Path, "lstat", lstat)
    for _link in (file, folder):
        assert library.scan(tmp_path) == []
        with pytest.raises(ValueError):
            entry.read()
    with pytest.raises(ValueError):
        library.scan(folder)


def test_cancellation_during_folder_scan_propagates(tmp_path):
    (tmp_path / "test.ckt").write_text("R1 1 2 0")
    calls = 0

    def check():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise ValueError("cancelled")

    with pytest.raises(ValueError, match="cancelled"):
        library.scan(tmp_path, check=check)


def test_index_bounds_are_reported_instead_of_returning_partial_results(tmp_path, monkeypatch):
    (tmp_path / "parts.lib").write_text(".subckt Leg 1 2\nR1 1 2 1\n.ends\n.subckt Pin 1 2\n.ends")
    monkeypatch.setattr(library, "_MAX_ENTRIES", 1)
    with pytest.raises(ValueError, match="10만"):
        library.scan(tmp_path)
    monkeypatch.setattr(library, "_MAX_ENTRIES", 2)
    monkeypatch.setattr(library, "_MAX_INDEX_CHARS", 8)
    with pytest.raises(ValueError, match="용량 초과"):
        library.scan(tmp_path)
