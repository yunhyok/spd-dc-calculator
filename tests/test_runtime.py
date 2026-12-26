"""Fetching and loading the libraries of NVIDIA, against small wheels and a file host on this computer.

Nothing is fetched from PyPI here and no library is loaded: the wheels hold a few bytes under the
names of the real members, and a loader that only records stands in for the one of Windows.
"""

import codecs
import errno
import hashlib
import importlib.util
import json
import os
import random
import shutil
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

import spd_dc.gpu as gpu
import spd_dc.runtime as runtime
from spd_dc import preferences

LIBRARIES = (
    ("cublas", ("cublasLt64_12.dll", "cublas64_12.dll")),
    ("cuda_nvrtc", ("nvrtc64_120_0.dll", "nvrtc-builtins64_129.dll")),
    ("cudss", ("cudss64_1.dll", "cudss_mtlayer_vcomp14064_1.dll")),
)


def content(name, size):
    """Bytes that do not compress, the same on every run and different for each name."""
    return random.Random(name).randbytes(size)


def pack(folder, project, names, size=70_000, spoil=None):
    """A wheel with libraries under the names of the real ones, and the entry of the table for it."""
    name = f"nvidia_{project}_cu12-1.0-py3-none-win_amd64.whl"
    licence = f"nvidia_{project}_cu12-1.0.dist-info/licenses/License.txt"
    members = [
        (f"nvidia/{project}/bin/{library}", content(library, size + k))
        for k, library in enumerate(names)
    ]
    folder.mkdir(parents=True, exist_ok=True)
    with ZipFile(folder / name, "w", ZIP_DEFLATED) as archive:
        for member, data in members:
            if member != spoil:
                archive.writestr(member, data)
        archive.writestr(licence, f"Terms of {project}")
        archive.writestr(f"nvidia/{project}/include/{project}.h", "/* not unpacked */")
    data = (folder / name).read_bytes()
    return runtime.Wheel(
        f"{project} 1.0",
        "Terms",
        name,
        f"aa/bb/{project}",
        hashlib.sha256(data).hexdigest(),
        len(data),
        tuple((member, len(data)) for member, data in members),
        licence,
    )


REFUSING = "spd_dc_test_refusing"  # a code page of the tests that cannot be converted to
PAGE = b"<html><body>Sign in to continue</body></html>" * 40
# The answers that are a page and not the file: their Content-Type, and whether they tell a length.
PAGES = {"page": ("text/html", True), "binary page": ("application/octet-stream", True)}
PAGES["chunked page"] = ("text/html; charset=utf-8", False)


class Host:
    """A file host that counts what it is asked, and fails in the ways it is told to."""

    def __init__(self, files):
        self.files = files
        self.asked = []  # (file name, Range header) of each request
        self.faults = []  # one for each request to come: None or a way to fail
        self.silent = threading.Event()  # set to let go of the requests that are kept waiting
        host = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                name = self.path.rsplit("/", 1)[-1]
                span = self.headers.get("Range")
                host.asked.append((name, span))
                fault = host.faults.pop(0) if host.faults else None
                cut = None
                if isinstance(fault, tuple):
                    # A way to fail, and the bytes after which the connection breaks off as well.
                    fault, cut = fault
                elif isinstance(fault, int):
                    fault, cut = None, fault
                data = host.files.get(name)
                if fault == "unavailable" or fault == "missing" or data is None:
                    self.send_error(503 if fault == "unavailable" else 404)
                    return
                if fault == "other":
                    data = bytes(len(data))
                if fault in PAGES:
                    # What a proxy or a sign-in page sends in the place of the file.
                    kind, told = PAGES[fault]
                    self.send_response(200)
                    self.send_header("Content-Type", kind)
                    if told:
                        self.send_header("Content-Length", str(len(PAGE)))
                    self.end_headers()
                    self.wfile.write(PAGE)
                    return
                begin = 0
                if span and fault not in ("whole", "elsewhere"):
                    begin = int(span.removeprefix("bytes=").rstrip("-"))
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {begin}-{len(data) - 1}/{len(data)}")
                elif span and fault == "elsewhere":
                    # The rest of another file, or of this one from another byte.
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes 0-{len(data) - 1}/{len(data)}")
                else:
                    self.send_response(200)
                body = data[begin:]
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if fault == "silent":
                    # Half of it arrives, and then nothing, for as long as the test lasts.
                    self.wfile.write(body[: len(body) // 2])
                    self.wfile.flush()
                    host.silent.wait(60)
                    return
                if cut is not None:
                    # The connection breaks off after this many bytes.
                    self.wfile.write(body[:cut])
                    self.wfile.flush()
                    self.connection.close()
                    return
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.silent.set()
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


@pytest.fixture
def shop(tmp_path, monkeypatch):
    """Small wheels in place of the real ones, a host that serves them, and a loader that records."""
    made = tmp_path / "made"
    table = tuple(pack(made, project, names) for project, names in LIBRARIES)
    host = Host({wheel.name: (made / wheel.name).read_bytes() for wheel in table})
    monkeypatch.setattr(runtime, "SYSTEM", "win32")
    monkeypatch.setitem(runtime.WHEELS, "win32", table)
    monkeypatch.setattr(runtime, "NEEDS", {})
    monkeypatch.setattr(runtime, "HOST", host.url)
    monkeypatch.setattr(runtime, "BLOCK", 16_384)
    monkeypatch.setattr(runtime, "SPARE", 0)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    loaded = []
    monkeypatch.setattr(runtime, "_open", lambda path: loaded.append(path) or len(loaded))
    # Neither Qt nor the C++ runtime of the computer that runs the tests is looked at.
    monkeypatch.setattr(runtime, "find_spec", lambda package: None)
    monkeypatch.setattr(runtime, "_system", lambda: str(tmp_path / "no system"))
    monkeypatch.setattr(runtime, "_loaded", lambda name: False)
    monkeypatch.setattr(runtime, "_held", [])
    monkeypatch.setattr(os, "add_dll_directory", lambda path: f"directory {path}", raising=False)
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    yield table, host, made, loaded
    host.close()


def expected(table):
    return {PurePosixPath(member).name: size for wheel in table for member, size in wheel.files}


def test_table_of_the_real_wheels():
    table = runtime.WHEELS["win32"]
    assert [wheel.title for wheel in table] == [
        "cuBLAS 12.9.2.10",
        "CUDA NVRTC 12.9.86",
        "cuDSS 1.0.0.35",
    ]
    names = []
    for wheel in table:
        project, version = wheel.name.split("-")[:2]
        # Each is a wheel of NVIDIA for CUDA 12 on Windows x64, at its place on the file host of PyPI.
        assert project.startswith("nvidia_") and project.endswith("_cu12")
        assert wheel.name.endswith("-py3-none-win_amd64.whl") and version in wheel.title
        assert wheel.url == f"https://files.pythonhosted.org/packages/{wheel.place}/{wheel.name}"
        first, second, rest = wheel.place.split("/")
        assert (len(first), len(second), len(rest)) == (2, 2, 60)
        assert int(wheel.place.replace("/", ""), 16) >= 0 and len(wheel.sha256) == 64
        assert int(wheel.sha256, 16) >= 0 and wheel.licence.startswith(
            f"{project}-{version}.dist-info/"
        )
        assert all(member.startswith("nvidia/") and "/bin/" in member for member, _ in wheel.files)
        names += [PurePosixPath(member).name for member, _ in wheel.files]
    assert len(names) == len(set(names)) == 6 and set(runtime.ORDER["win32"]) < set(names)
    # cuBLAS is loaded after cuBLASLt, and cuDSS after both and NVRTC, as their imports ask.
    order = runtime.ORDER["win32"]
    assert (
        order.index("cublasLt64_12.dll") < order.index("cublas64_12.dll") < order.index("cudss64_1.dll")
    )
    assert order.index("nvrtc64_120_0.dll") < order.index("cudss64_1.dll")
    total = sum(wheel.size for wheel in table), sum(size for wheel in table for _, size in wheel.files)
    assert total == (848_060_539, 1_169_759_456)
    # The C++ runtime that cuDSS imports is that of the system, or else the copy beside Qt.
    assert runtime.NEEDS == {"win32": ("msvcp140.dll",)} and runtime.BESIDE == ("PySide6", "shiboken6")


def test_what_is_offered_depends_on_the_system(monkeypatch):
    monkeypatch.setattr(runtime, "SYSTEM", "win32")
    assert runtime.offered() and runtime.sizes() == (848_060_539, 1_169_759_456)
    monkeypatch.setattr(runtime, "SYSTEM", "linux")
    assert not runtime.offered() and runtime.wheels() == () and runtime.sizes() == (0, 0)
    assert not runtime.installed() and not runtime.activate()
    with pytest.raises(RuntimeError, match="pip"):
        runtime.install()


def test_folder_of_the_user(monkeypatch, tmp_path):
    assert runtime.folder() == tmp_path / "user" / "gpu" / runtime.SET
    # A folder that is named from the current one is taken in full.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SPD_DC_HOME", os.path.join("some", "folder"))
    assert preferences.home() == tmp_path / "some" / "folder" and preferences.home().is_absolute()
    monkeypatch.delenv("SPD_DC_HOME")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert preferences.home() == tmp_path / "Local" / "SPD DC Calculator"
    monkeypatch.delenv("LOCALAPPDATA")
    assert preferences.home() == Path.home() / "AppData" / "Local" / "SPD DC Calculator"
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    assert preferences.home() == tmp_path / "share" / "spd-dc-calculator"
    monkeypatch.delenv("XDG_DATA_HOME")
    assert preferences.home() == Path.home() / ".local" / "share" / "spd-dc-calculator"


def test_libraries_are_fetched_checked_and_unpacked(shop):
    table, host, made, loaded = shop
    assert runtime.offered() and not runtime.installed() and not runtime.present()
    seen = []
    target = runtime.install(lambda part, text: seen.append((part, text)))
    assert target == runtime.folder() and runtime.installed() and runtime.present()
    assert [name for name, span in host.asked] == [wheel.name for wheel in table]
    assert all(span is None for name, span in host.asked)
    # The libraries lie side by side, where cuDSS and nvmath-python look for their neighbours.
    found = {path.name: path.stat().st_size for path in target.iterdir() if path.is_file()}
    manifest = json.loads((target / runtime.MANIFEST).read_text(encoding="utf8"))
    assert found == {**expected(table), runtime.MANIFEST: found[runtime.MANIFEST]}
    assert manifest == {"set": runtime.SET, "wheels": [w.name for w in table], "files": expected(table)}
    for project, names in LIBRARIES:
        for k, name in enumerate(names):
            assert (target / name).read_bytes() == content(name, 70_000 + k)
        assert (target / "licenses" / f"nvidia_{project}_cu12.txt").read_text() == f"Terms of {project}"
    assert sorted(path.name for path in target.parent.iterdir()) == [runtime.SET]
    # The progress runs from nothing to all of it without a step back, and says what is going on.
    parts = [part for part, text in seen]
    assert parts == sorted(parts) and parts[0] == 0.0 and parts[-1] == 1.0
    assert seen[-1][1] == "GPU 구성 요소 설치 완료"
    assert seen[0][1] == "GPU 구성 요소 1 / 3   ·   cublas 1.0"
    assert any("내려받는 중" in text for part, text in seen)
    assert any(text == "GPU 구성 요소 설치 중   ·   cudss 1.0" for part, text in seen)
    assert not loaded


def test_download_goes_on_where_the_connection_broke(shop):
    table, host, made, loaded = shop
    host.faults += [30_000, "unavailable", 5_000]
    runtime.install()
    first = table[0].name
    asked = [span for name, span in host.asked if name == first]
    assert asked == [None, "bytes=30000-", "bytes=30000-", "bytes=35000-"]
    assert runtime.installed() and len(host.asked) == 6


def test_stopped_download_is_kept_for_the_next_time(shop):
    table, host, made, loaded = shop

    class Stop(Exception):
        pass

    state = {"part": 0.0}

    def report(part, text):
        state["part"] = part

    def check():
        if state["part"] > 0.2:
            raise Stop

    with pytest.raises(Stop):
        runtime.install(report, check)
    store = runtime.folder().parent / "downloads"
    kept = sorted(path.name for path in store.iterdir())
    partial = [name for name in kept if name.endswith(".part")]
    assert len(partial) == 1 and not runtime.installed() and runtime.present()
    assert (
        not runtime.folder().exists() and not runtime.folder().with_name(runtime.SET + ".new").exists()
    )
    have = (store / partial[0]).stat().st_size
    assert 0 < have < next(w.size for w in table if w.name + ".part" == partial[0])
    del host.asked[:]
    seen = []
    runtime.install(lambda part, text: seen.append(part))
    # What was received is neither asked for again nor counted twice.
    assert (partial[0].removesuffix(".part"), f"bytes={have}-") in host.asked
    assert all(name not in kept or span for name, span in host.asked)
    assert seen == sorted(seen) and seen[-1] == 1.0 and runtime.installed()
    assert not store.exists()


def test_host_that_sends_the_whole_file_again(shop):
    table, host, made, loaded = shop
    host.faults += [20_000, "whole"]
    runtime.install()
    assert [span for name, span in host.asked[:2]] == [None, "bytes=20000-"]
    assert runtime.installed() and len(host.asked) == 4


def test_host_that_starts_over_whenever_the_connection_breaks(shop):
    """Such a host loses what was received each time, so it is not asked without end."""
    table, host, made, loaded = shop
    # Each connection brings something, now more and now less than the one before it.
    cuts = (20_000, 60_000, 30_000, 70_000, 40_000, 80_000, 50_000, 90_000)
    host.faults += [50_000, *(("whole", cut) for cut in cuts)]
    with pytest.raises(RuntimeError, match="처음부터 다시 보냈습니다") as raised:
        runtime.install()
    assert table[0].name in str(raised.value) and "받아 둔" not in str(raised.value)
    assert len(host.asked) == 1 + runtime.ATTEMPTS and not runtime.installed()
    # A connection that lasts brings the file from such a host as well.
    del host.faults[:], host.asked[:]
    host.faults += ["whole"]
    runtime.install()
    assert host.asked[0][1] is not None and runtime.installed()


def test_disk_that_takes_no_more(shop, monkeypatch):
    """What cannot be written is not asked of the host again, nor told as a failed connection."""
    table, host, made, loaded = shop
    opened = Path.open

    class Full:
        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

        def close(self):
            pass

    def open_part(self, mode="r", *args, **more):
        if self.name.endswith(".part") and mode in ("ab", "wb"):
            return Full()
        return opened(self, mode, *args, **more)

    monkeypatch.setattr(Path, "open", open_part)
    with pytest.raises(RuntimeError, match="내려받은 파일을 저장할 수 없습니다") as raised:
        runtime.install()
    assert "No space left" in str(raised.value) and "인터넷" not in str(raised.value)
    assert str(runtime.folder().parent / "downloads") in str(raised.value)
    assert len(host.asked) == 1 and not runtime.installed()


def test_folder_that_cannot_be_looked_at(shop, monkeypatch):
    def refuse(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "exists", refuse)
    assert not runtime.present() and not runtime.installed()


@pytest.mark.parametrize(
    "faults, requests, message",
    [
        (["missing"], 1, "HTTP 404"),
        (["unavailable"] * 4, 4, "받은 곳부터 이어집니다"),
        ([0, 0, 0, 0], 4, "내려받기 실패"),
        (["other"], 1, "게시된 해시와 다릅니다"),
    ],
)
def test_download_that_fails(shop, faults, requests, message):
    table, host, made, loaded = shop
    host.faults += faults
    with pytest.raises(RuntimeError, match=message) as raised:
        runtime.install()
    assert table[0].name in str(raised.value) and len(host.asked) == requests
    assert not runtime.installed() and not runtime.folder().exists()
    store = runtime.folder().parent / "downloads"
    if faults == ["other"]:
        # A file that is not the published one is not kept.
        assert list(store.iterdir()) == []
    # The next attempt succeeds.
    runtime.install()
    assert runtime.installed()


@pytest.mark.parametrize("fault", ["page", "binary page", "chunked page"])
def test_answer_that_is_not_the_file_is_not_kept(shop, fault):
    table, host, made, loaded = shop
    host.faults += [fault]
    with pytest.raises(RuntimeError, match="파일 호스트가 다른 내용을 보냈습니다") as raised:
        runtime.install()
    # Asking again would bring the same page, so it is asked once, and nothing of it is kept.
    assert table[0].name in str(raised.value) and len(host.asked) == 1
    store = runtime.folder().parent / "downloads"
    assert [path for path in store.iterdir() if path.stat().st_size] == []
    runtime.install()
    assert runtime.installed() and host.asked[1] == (table[0].name, None)


@pytest.mark.parametrize("fault", ["page", "elsewhere"])
def test_answer_that_is_not_the_rest_of_the_file_leaves_what_was_received(shop, fault):
    table, host, made, loaded = shop
    host.faults += [20_000, fault]
    with pytest.raises(RuntimeError, match="파일 호스트가 다른 내용을 보냈습니다"):
        runtime.install()
    part = runtime.folder().parent / "downloads" / (table[0].name + ".part")
    assert part.read_bytes() == (made / table[0].name).read_bytes()[:20_000]
    runtime.install()
    assert runtime.installed() and host.asked[2] == (table[0].name, "bytes=20000-")


def test_silent_host_does_not_hold_a_stop(shop, monkeypatch):
    table, host, made, loaded = shop
    monkeypatch.setattr(runtime, "SECONDS", 60.0)
    host.faults += ["silent"]

    class Stop(Exception):
        pass

    state = {"have": 0, "since": None}

    def report(part, text):
        state["have"] = part

    def check():
        # The stop is asked for a moment after the host went silent.
        if state["have"] and state["since"] is None:
            state["since"] = time.monotonic()
        if state["since"] is not None and time.monotonic() - state["since"] > 0.5:
            raise Stop

    began = time.monotonic()
    with pytest.raises(Stop):
        runtime.install(report, check)
    assert time.monotonic() - began < 10.0
    # What arrived before is kept, and the next run asks for the rest.
    part = runtime.folder().parent / "downloads" / (table[0].name + ".part")
    have = part.stat().st_size
    assert 0 < have < table[0].size
    host.silent.set()
    runtime.install()
    assert runtime.installed() and host.asked[1] == (table[0].name, f"bytes={have}-")


def test_silent_host_is_given_up_and_asked_again(shop, monkeypatch):
    table, host, made, loaded = shop
    monkeypatch.setattr(runtime, "SECONDS", 0.5)
    host.faults += ["silent"]
    runtime.install()
    first = [span for name, span in host.asked if name == table[0].name]
    assert len(first) == 2 and first[0] is None and first[1].startswith("bytes=")
    assert runtime.installed()


def test_host_that_cannot_be_reached(shop):
    table, host, made, loaded = shop
    host.close()
    with pytest.raises(RuntimeError, match="내려받기 실패 · nvidia_cublas_cu12"):
        runtime.install()
    assert not runtime.installed()


def test_files_that_were_fetched_elsewhere(shop, tmp_path):
    table, host, made, loaded = shop
    seen = []
    runtime.install(lambda part, text: seen.append((part, text)), source=made)
    assert runtime.installed() and not host.asked
    assert [part for part, text in seen] == sorted(part for part, text in seen)
    assert any(text.endswith("파일 확인 중") for part, text in seen)
    # The files of the user stay where they are.
    assert sorted(path.name for path in made.iterdir()) == sorted(wheel.name for wheel in table)
    # A folder without them, or with another file under the name, is refused and nothing is fetched.
    other = tmp_path / "other"
    other.mkdir()
    shutil.copy(made / table[0].name, other)
    (other / table[1].name).write_bytes(bytes(table[1].size))
    runtime.remove()
    with pytest.raises(RuntimeError, match="선택한 폴더에 이 파일이 없거나") as raised:
        runtime.install(source=other)
    assert table[1].name in str(raised.value) and not host.asked and not runtime.installed()
    with pytest.raises(RuntimeError, match=table[0].name):
        runtime.install(source=tmp_path / "nowhere")


def test_wheel_with_other_content_leaves_the_installed_libraries(shop, tmp_path, monkeypatch):
    table, host, made, loaded = shop
    runtime.install(source=made)
    before = {path.name: path.read_bytes() for path in runtime.folder().iterdir() if path.is_file()}
    # A wheel that lacks a library, and one whose library has another size.
    lacking = pack(tmp_path / "lacking", *LIBRARIES[2], spoil="nvidia/cudss/bin/cudss64_1.dll")
    longer = pack(tmp_path / "longer", *LIBRARIES[2], size=80_000)
    for folder, wheel, files in (
        ("lacking", lacking, lacking.files),
        ("longer", longer, table[2].files),
    ):
        changed = runtime.Wheel(
            wheel.title,
            wheel.terms,
            wheel.name,
            wheel.place,
            wheel.sha256,
            wheel.size,
            files,
            wheel.licence,
        )
        monkeypatch.setitem(runtime.WHEELS, "win32", (*table[:2], changed))
        source = tmp_path / folder
        for kept in table[:2]:
            shutil.copy(made / kept.name, source)
        with pytest.raises(RuntimeError, match="구성 요소 파일의 내용이 예상과 다릅니다"):
            runtime.install(source=source)
        assert not runtime.folder().with_name(runtime.SET + ".new").exists()
        after = {path.name: path.read_bytes() for path in runtime.folder().iterdir() if path.is_file()}
        assert after == before
    monkeypatch.setitem(runtime.WHEELS, "win32", table)
    assert runtime.installed()


def test_installing_again_replaces_what_was_there(shop):
    table, host, made, loaded = shop
    runtime.install(source=made)
    (runtime.folder() / "cudss64_1.dll").write_bytes(b"damaged")
    (runtime.folder() / "stray.txt").write_text("left behind")
    assert not runtime.installed()
    runtime.install(source=made)
    assert runtime.installed() and not (runtime.folder() / "stray.txt").exists()


def test_disk_without_room(shop, monkeypatch):
    table, host, made, loaded = shop
    need = sum(runtime.sizes())
    usage = type(shutil.disk_usage(made))
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(0, 0, need - 1))
    with pytest.raises(RuntimeError, match="디스크 공간이 부족합니다"):
        runtime.install()
    assert not host.asked
    # From files that are already here, only the room for the libraries is needed.
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(0, 0, runtime.sizes()[1]))
    runtime.install(source=made)
    assert runtime.installed()

    def unknown(path):
        raise OSError

    monkeypatch.setattr(shutil, "disk_usage", unknown)
    runtime.install()
    assert runtime.installed()


def test_room_for_what_is_not_on_the_disk_yet(shop, monkeypatch):
    table, host, made, loaded = shop
    host.faults += [30_000, 0, 0, 0, 0]
    with pytest.raises(RuntimeError, match="내려받기 실패"):
        runtime.install()
    download, unpacked = runtime.sizes()
    usage = type(shutil.disk_usage(made))
    free = {"bytes": download - 30_000 + unpacked - 1}
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(0, 0, free["bytes"]))
    with pytest.raises(RuntimeError, match="디스크 공간이 부족합니다"):
        runtime.install()
    # The part that was received is on the disk already, and needs no room again.
    free["bytes"] += 1
    runtime.install()
    assert runtime.installed()


def test_file_that_is_not_the_wheel_is_not_counted_as_received(shop, monkeypatch):
    table, host, made, loaded = shop
    store = runtime.folder().parent / "downloads"
    store.mkdir(parents=True)
    # A file with the name and the size of the first wheel, and other content.
    (store / table[0].name).write_bytes(bytes(table[0].size))
    download, unpacked = runtime.sizes()
    usage = type(shutil.disk_usage(made))
    free = {"bytes": download + unpacked - 1}
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(0, 0, free["bytes"]))
    with pytest.raises(RuntimeError, match="디스크 공간이 부족합니다"):
        runtime.install()
    assert not (store / table[0].name).exists() and host.asked == []
    free["bytes"] += 1
    runtime.install()
    assert runtime.installed()


def test_folder_that_cannot_be_written(shop, monkeypatch, tmp_path):
    table, host, made, loaded = shop
    (tmp_path / "user").mkdir()
    (tmp_path / "user" / "gpu").write_text("a file in the way")
    with pytest.raises(RuntimeError, match="GPU 구성 요소 폴더를 준비할 수 없습니다"):
        runtime.install(source=made)
    (tmp_path / "user" / "gpu").unlink()
    real = shutil.rmtree

    def held(path, *args, **given):
        # The libraries are loaded somewhere, so neither they nor a folder above them can go.
        if Path(path) in (runtime.folder(), runtime.folder().parent):
            raise PermissionError("in use")
        return real(path, *args, **given)

    runtime.install(source=made)
    monkeypatch.setattr(shutil, "rmtree", held)
    # A set that another process still has loaded stays, and the message says what to do.
    with pytest.raises(RuntimeError) as raised:
        runtime.install(source=made)
    assert str(raised.value) == runtime.BUSY and runtime.installed()
    with pytest.raises(RuntimeError) as raised:
        runtime.remove()
    assert str(raised.value) == runtime.BUSY


@pytest.mark.parametrize("damage", ["shorter", "gone", "manifest", "other set", "not a table", "extra"])
def test_damaged_folder_is_not_taken_for_installed(shop, damage):
    table, host, made, loaded = shop
    runtime.install(source=made)
    target = runtime.folder()
    manifest = json.loads((target / runtime.MANIFEST).read_text(encoding="utf8"))
    if damage == "shorter":
        (target / "cublas64_12.dll").write_bytes(b"short")
    elif damage == "gone":
        (target / "cudss_mtlayer_vcomp14064_1.dll").unlink()
    elif damage == "manifest":
        (target / runtime.MANIFEST).write_text("{")
    elif damage == "other set":
        (target / runtime.MANIFEST).write_text(json.dumps({**manifest, "set": "cu11-1"}))
    elif damage == "not a table":
        (target / runtime.MANIFEST).write_text(json.dumps({**manifest, "files": ["cudss64_1.dll"]}))
    else:
        files = {**manifest["files"], "other.dll": 1}
        (target / runtime.MANIFEST).write_text(json.dumps({**manifest, "files": files}))
    assert not runtime.installed() and runtime.present()
    assert not runtime.activate() and not loaded


def test_libraries_are_loaded_once_in_the_order_of_their_imports(shop):
    table, host, made, loaded = shop
    assert not runtime.activate() and not loaded and str(runtime.folder()) not in os.environ["PATH"]
    runtime.install(source=made)
    assert runtime.activate()
    where = runtime.folder()
    assert loaded == [os.path.join(str(where), name) for name in runtime.ORDER["win32"]]
    # NVRTC and the threading layer of cuDSS are looked up by name, in this folder first.
    assert os.environ["PATH"].split(os.pathsep)[0] == str(where)
    assert runtime._held == [f"directory {where}", 1, 2, 3, 4]
    assert runtime.activate() and len(loaded) == 4 and os.environ["PATH"].count(str(where)) == 1


def test_runtime_of_microsoft_that_cudss_is_linked_to(shop, tmp_path, monkeypatch):
    table, host, made, loaded = shop
    monkeypatch.setattr(runtime, "NEEDS", {"win32": ("msvcp140.dll",)})
    # nvmath-python needs it as well, so it is loaded where the libraries of NVIDIA are not installed.
    assert not runtime.activate() and loaded == ["msvcp140.dll"]
    runtime.install(source=made)
    where = runtime.folder()
    # Where no copy of it is found as a file, Windows looks for it by its name. It is loaded once,
    # before the libraries that need it.
    assert runtime.activate() and runtime.activate() and len(loaded) == 5
    assert loaded[1:] == [os.path.join(str(where), name) for name in runtime.ORDER["win32"]]
    # Where it has none, the copy beside Qt is loaded, from the first package that has one.
    qt = tmp_path / "qt"
    places = {"PySide6": qt / "PySide6", "shiboken6": qt / "shiboken6"}
    (places["shiboken6"]).mkdir(parents=True)
    (places["shiboken6"] / "msvcp140.dll").write_bytes(b"MZ")

    class Spec:
        def __init__(self, place):
            self.submodule_search_locations = [str(place)]

    def find(package):
        if package == "PySide6":
            raise ValueError("no such package here")
        return Spec(places[package])

    def system_has_none(path):
        if os.path.dirname(path) == "" or not os.path.isfile(path):
            raise OSError(126, "The specified module could not be found", path)
        loaded.append(path)
        return path

    monkeypatch.setattr(runtime, "find_spec", find)
    monkeypatch.setattr(runtime, "_open", system_has_none)
    del loaded[:]
    assert runtime._spare("msvcp140.dll") == str(places["shiboken6"] / "msvcp140.dll")
    assert loaded == [str(places["shiboken6"] / "msvcp140.dll")]
    # With no copy anywhere, loading goes on, and cuDSS tells what it lacks.
    (places["shiboken6"] / "msvcp140.dll").unlink()
    assert runtime._spare("msvcp140.dll") is None


def library(path, *version):
    """A file that states a version as a library of Windows does, or none."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stated = b""
    if version:
        upper, lower = version[0] << 16 | version[1], version[2] << 16 | version[3]
        # Length, length of the fixed part and kind, the name, two bytes that align, the fixed part.
        stated = struct.pack("<HHH", 92, 52, 0) + "VS_VERSION_INFO\0".encode("utf-16-le") + bytes(2)
        stated += struct.pack("<IIII", 0xFEEF04BD, 0x10000, upper, lower) + bytes(36)
    # The number that marks the fixed part means nothing where the name does not come before it.
    path.write_bytes(
        b"MZ" + bytes(700) + struct.pack("<IIII", 0xFEEF04BD, 0x10000, 99 << 16, 0) + stated
    )
    return str(path)


def test_newer_c_runtime_of_the_application_and_of_the_system_is_loaded(shop, tmp_path, monkeypatch):
    table, host, made, loaded = shop
    qt, windows = tmp_path / "app" / "PySide6", tmp_path / "Windows" / "System32"

    class Spec:
        submodule_search_locations = [str(qt)]

    monkeypatch.setattr(runtime, "find_spec", lambda package: Spec() if package == "PySide6" else None)
    monkeypatch.setattr(runtime, "_system", lambda: str(windows))
    own = library(qt / "msvcp140.dll", 14, 44, 35211, 0)
    assert runtime._version(own) == (14, 44, 35211, 0) and runtime._version(made / table[0].name) == ()

    def picked():
        del loaded[:]
        runtime._spare("msvcp140.dll")
        return loaded

    # A computer without the Visual C++ Redistributable: the copy of the application.
    assert picked() == [own]
    # One whose runtime is years old, as on a computer that does not reach the internet: cuDSS
    # and nvmath-python are newer than it, and are not given it.
    system = library(windows / "msvcp140.dll", 14, 29, 30133, 0)
    assert picked() == [own]
    # The same version on both sides: the copy of the application, on every computer the same.
    library(windows / "msvcp140.dll", 14, 44, 35211, 0)
    assert picked() == [own]
    # A newer one on the system serves all that the application brought, and whatever a driver loads.
    library(windows / "msvcp140.dll", 14, 50, 35717, 0)
    assert picked() == [system]
    library(windows / "msvcp140.dll", 15, 0, 0, 0)
    assert picked() == [system]
    # A file that states no version is not preferred to one that does, and is still better than none.
    library(windows / "msvcp140.dll")
    assert picked() == [own]
    library(qt / "msvcp140.dll")
    assert picked() == [own]
    os.remove(own)
    assert picked() == [system]

    # One that cannot be loaded leaves the other, and then whatever Windows finds by the name.
    library(qt / "msvcp140.dll", 14, 44, 35211, 0)
    library(windows / "msvcp140.dll", 14, 29, 30133, 0)
    tried = []

    def refuses(path, bad):
        tried.append(path)
        if path in bad:
            raise OSError(193, "not a valid Win32 application", path)
        return path

    monkeypatch.setattr(runtime, "_open", lambda path: refuses(path, {own}))
    assert runtime._spare("msvcp140.dll") == system and tried == [own, system]
    del tried[:]
    monkeypatch.setattr(runtime, "_open", lambda path: refuses(path, {own, system}))
    assert runtime._spare("msvcp140.dll") == "msvcp140.dll" and tried == [own, system, "msvcp140.dll"]
    monkeypatch.setattr(runtime, "_open", lambda path: refuses(path, {own, system, "msvcp140.dll"}))
    assert runtime._spare("msvcp140.dll") is None

    # A process that holds the runtime already, as one with a window holds the copy beside Qt,
    # is given that one by its name: a file loaded by its path would be a second copy in it.
    monkeypatch.setattr(runtime, "_loaded", lambda name: name == "msvcp140.dll")
    del tried[:]
    monkeypatch.setattr(runtime, "_open", lambda path: refuses(path, set()))
    assert runtime._spare("msvcp140.dll") == "msvcp140.dll" and tried == ["msvcp140.dll"]
    # Should Windows not give it by the name after all, the files are tried as in any process.
    del tried[:]
    monkeypatch.setattr(runtime, "_open", lambda path: refuses(path, {"msvcp140.dll"}))
    assert runtime._spare("msvcp140.dll") == own and tried == ["msvcp140.dll", own]


def test_version_that_a_library_file_states(tmp_path):
    assert runtime._version(library(tmp_path / "a.dll", 14, 44, 35211, 0)) == (14, 44, 35211, 0)
    assert runtime._version(library(tmp_path / "b.dll", 6, 14, 11, 100)) == (6, 14, 11, 100)
    # Without the name of the version resource before it, the mark of its fixed part is not one.
    assert runtime._version(library(tmp_path / "c.dll")) == ()
    # A file that ends within what it states, one that is not there, and a folder state none.
    whole = (tmp_path / "a.dll").read_bytes()
    cut = whole.index("VS_VERSION_INFO".encode("utf-16-le")) + 34 + 10
    (tmp_path / "d.dll").write_bytes(whole[:cut])
    assert runtime._version(tmp_path / "d.dll") == ()
    assert runtime._version(tmp_path / "none.dll") == () and runtime._version(tmp_path) == ()
    # The process of these tests is asked by a name that no library has.
    assert runtime._loaded("no-library-of-this-name.dll") is False


def test_path_that_windows_reads_as_other_letters(shop, monkeypatch, tmp_path, ascii_path):
    table, host, made, loaded = shop
    monkeypatch.setattr(runtime, "ANSI", "cp949")
    monkeypatch.setenv("SPD_DC_HOME", str(tmp_path / "사용자"))
    runtime.install(source=made)
    # Libraries that are not loaded from the folder are found by a path that is not looked at here.
    assert runtime.spelled()
    assert runtime.activate() and not runtime.spelled()
    # Windows reads the same letters where its code page is UTF-8, and none at all in a code page
    # that has no Hangul.
    for name, same in (("utf-8", True), ("cp1252", False), ("no such code page", True)):
        monkeypatch.setattr(runtime, "ANSI", name)
        assert runtime.spelled() is same

    # A code page that Windows refuses to convert to: nothing is known, so nothing is assumed.
    def refuse(text, errors="strict"):
        raise OSError(22, "Invalid flags")

    def find(name):
        return codecs.CodecInfo(refuse, codecs.utf_8_decode, name=name) if name == REFUSING else None

    codecs.register(find)
    try:
        monkeypatch.setattr(runtime, "ANSI", REFUSING)
        with pytest.raises(OSError, match="Invalid flags"):
            "가".encode(REFUSING)
        assert runtime.spelled() is False
        # A path of ASCII letters reads the same in every code page, and none is asked.
        monkeypatch.setenv("SPD_DC_HOME", str(ascii_path / "user"))
        assert str(runtime.folder()).isascii() and runtime.spelled() is True
    finally:
        codecs.unregister(find)
    monkeypatch.setattr(runtime, "ANSI", "cp949")
    assert runtime.spelled()
    # A folder that is named from the current one is judged by its full path.
    monkeypatch.chdir(tmp_path / "사용자")
    monkeypatch.setenv("SPD_DC_HOME", "here")
    assert runtime.folder() == tmp_path / "사용자" / "here" / "gpu" / runtime.SET
    assert not runtime.spelled()
    monkeypatch.setenv("SPD_DC_HOME", str(tmp_path / "사용자"))
    monkeypatch.setattr(runtime, "SYSTEM", "linux")
    assert runtime.spelled()


def test_library_that_cannot_be_loaded(shop, monkeypatch):
    table, host, made, loaded = shop
    runtime.install(source=made)

    def refuse(path):
        raise OSError(126, "The specified module could not be found", path)

    monkeypatch.setattr(runtime, "_open", refuse)
    with pytest.raises(OSError, match="could not be found"):
        runtime.activate()
    assert runtime._held == []
    # The check tells that the libraries are what is missing.
    monkeypatch.setattr(gpu, "installed", lambda: True)
    monkeypatch.setattr(gpu, "_device", lambda: "NVIDIA RTX A6000")
    found = gpu.probe()
    assert found.kind == gpu.LIBRARY and found.device == "NVIDIA RTX A6000"
    assert "could not be found" in found.text and not found.ok


def test_folder_that_is_held_for_a_moment_is_removed(shop, monkeypatch):
    table, host, made, loaded = shop
    runtime.install(source=made)
    real, tried = shutil.rmtree, []

    def held(path, *args, **given):
        # What scans new files may still have one of them open.
        if Path(path) == preferences.home() / "gpu":
            tried.append(path)
            if len(tried) < 3:
                raise PermissionError("in use")
        return real(path, *args, **given)

    monkeypatch.setattr(shutil, "rmtree", held)
    runtime.remove()
    assert len(tried) == 3 and not runtime.present()


def test_libraries_and_downloads_are_removed(shop):
    table, host, made, loaded = shop
    runtime.remove()  # nothing there
    host.faults += [10_000, 0, 0, 0, 0]
    with pytest.raises(RuntimeError):
        runtime.install()
    assert runtime.present() and not runtime.installed()
    runtime.remove()
    assert not runtime.present()
    runtime.install(source=made)
    runtime.remove()
    assert not runtime.present() and not runtime.installed() and not (runtime.folder().parent).exists()
    # The settings of the user stay.
    preferences.write(offered=True)
    runtime.install(source=made)
    runtime.remove()
    assert preferences.read() == {"offered": True}


@pytest.fixture
def program(tmp_path, monkeypatch):
    """The folder of a packaged application, which holds what came with it."""
    base = tmp_path / "Program Files" / "SPD DC Calculator" / "_internal"
    base.mkdir(parents=True)
    monkeypatch.setattr(runtime, "_program", lambda: str(base))
    return base


def test_application_from_its_source_came_with_nothing(shop, tmp_path, monkeypatch):
    table, host, made, loaded = shop
    assert runtime._program() is None and runtime.shipped() is None and not runtime.bundled()
    # A packaged application tells where it keeps what it brought along.
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "app"), raising=False)
    assert runtime._program() == str(tmp_path / "app")
    assert runtime.shipped() == tmp_path / "app" / "gpu" / runtime.SET
    # Without the libraries there it fetches them for its user, as before.
    assert not runtime.bundled() and runtime.offered()
    assert runtime.folder() == runtime.fetched() == tmp_path / "user" / "gpu" / runtime.SET


def test_libraries_that_came_with_the_application(shop, program):
    table, host, made, loaded = shop
    where = program / "gpu" / runtime.SET
    assert runtime.shipped() == where and not runtime.bundled() and runtime.offered()
    # The build of the installer unpacks them into the program, and leaves nothing else there.
    assert runtime.install(source=made, target=where) == where
    assert [path.name for path in where.parent.iterdir()] == [runtime.SET]
    found = {path.name: path.stat().st_size for path in where.iterdir() if path.is_file()}
    assert found == {**expected(table), runtime.MANIFEST: found[runtime.MANIFEST]}
    assert sorted(path.name for path in (where / "licenses").iterdir()) == [
        "nvidia_cublas_cu12.txt",
        "nvidia_cuda_nvrtc_cu12.txt",
        "nvidia_cudss_cu12.txt",
    ]
    # The application uses these, and has nothing to fetch and nothing of its user to remove.
    assert runtime.bundled() and runtime.installed() and runtime.folder() == where
    assert not runtime.offered() and not runtime.present() and not host.asked
    assert not runtime.fetched().parent.exists()
    assert runtime.activate()
    assert loaded == [os.path.join(str(where), name) for name in runtime.ORDER["win32"]]
    assert os.environ["PATH"].split(os.pathsep)[0] == str(where)


def test_libraries_are_fetched_into_the_program_by_its_build(shop, program):
    table, host, made, loaded = shop
    where = program / "gpu" / runtime.SET
    # Without a folder of wheels the build fetches them, and what it downloaded does not stay.
    assert runtime.install(target=where) == where
    assert [name for name, span in host.asked] == [wheel.name for wheel in table]
    assert [path.name for path in where.parent.iterdir()] == [runtime.SET]
    assert runtime.bundled() and not runtime.present()


def test_what_a_version_before_fetched_is_left_alone_until_it_is_removed(shop, program):
    table, host, made, loaded = shop
    kept = runtime.install(source=made)
    assert kept == runtime.fetched() and runtime.folder() == kept and runtime.offered()
    where = runtime.install(source=made, target=program / "gpu" / runtime.SET)
    # The libraries of the program are the ones that are loaded.
    assert runtime.bundled() and runtime.folder() == where != kept and not runtime.offered()
    assert runtime.activate() and loaded[0] == os.path.join(str(where), runtime.ORDER["win32"][0])
    # What was fetched is still on the disk, and only that is removed.
    assert runtime.present() and kept.exists()
    runtime.remove()
    assert not runtime.present() and not kept.parent.exists()
    assert runtime.bundled() and runtime.installed() and runtime.folder() == where


@pytest.mark.parametrize("damage", ["shorter", "gone", "manifest", "other set", "empty folder"])
def test_program_with_damaged_libraries_fetches_them_as_before(shop, program, damage):
    table, host, made, loaded = shop
    where = runtime.install(source=made, target=program / "gpu" / runtime.SET)
    manifest = json.loads((where / runtime.MANIFEST).read_text(encoding="utf8"))
    if damage == "shorter":
        (where / "cublasLt64_12.dll").write_bytes(b"short")
    elif damage == "gone":
        (where / "nvrtc-builtins64_129.dll").unlink()
    elif damage == "manifest":
        (where / runtime.MANIFEST).unlink()
    elif damage == "other set":
        (where / runtime.MANIFEST).write_text(json.dumps({**manifest, "set": "cu13-1"}))
    else:
        shutil.rmtree(where)
        where.mkdir()
    assert not runtime.bundled() and runtime.folder() == runtime.fetched()
    assert not runtime.installed() and runtime.offered() and not runtime.activate() and not loaded
    # What it then fetches goes to the folder of the user, and is used.
    assert runtime.install(source=made) == runtime.fetched()
    assert runtime.installed() and runtime.activate() and not runtime.bundled()
    assert loaded[0] == os.path.join(str(runtime.fetched()), runtime.ORDER["win32"][0])


def test_path_of_the_program_decides_for_the_libraries_that_came_with_it(
    shop, tmp_path, ascii_path, monkeypatch
):
    table, host, made, loaded = shop
    monkeypatch.setattr(runtime, "ANSI", "cp949")
    # The folder of the user has Hangul in its name, and the program is installed where it has none.
    monkeypatch.setenv("SPD_DC_HOME", str(tmp_path / "사용자"))
    base = ascii_path / "Program Files" / "_internal"
    monkeypatch.setattr(runtime, "_program", lambda: str(base))
    runtime.install(source=made)
    runtime.install(source=made, target=runtime.shipped())
    assert runtime.activate() and runtime.bundled()
    assert str(runtime.folder()).isascii() and not str(runtime.fetched()).isascii()
    assert runtime.spelled()
    # A program that was installed into a folder with Hangul in its name is told apart.
    other = tmp_path / "프로그램" / "_internal"
    monkeypatch.setattr(runtime, "_program", lambda: str(other))
    runtime.install(source=made, target=runtime.shipped())
    assert runtime.bundled() and runtime.folder() == other / "gpu" / runtime.SET
    assert not runtime.spelled()


def packaging(name):
    """A script of the build, loaded from its file: the folder of these scripts is no package."""
    path = Path(__file__).resolve().parent.parent / "packaging" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"packaging_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_build_puts_the_libraries_into_the_packaged_application(shop, tmp_path, monkeypatch):
    table, host, made, loaded = shop
    stage = packaging("stage")
    app = tmp_path / "dist" / "SPD DC Calculator"
    with pytest.raises(RuntimeError, match="not a packaged application"):
        stage.stage(app, source=made)
    (app / "_internal").mkdir(parents=True)
    told = []
    where = stage.stage(app, source=made, notices=tmp_path / "notices", tell=told.append)
    assert where == app / "_internal" / "gpu" / runtime.SET and not host.asked
    assert told[0] == "NVIDIA libraries:   0 %" and "NVIDIA libraries: 100 %" in told
    assert [line.split()[-1] for line in told if not line.startswith("NVIDIA")] == sorted(
        stage.expected()
    )
    # The application that PyInstaller packed looks for them there, and uses them.
    monkeypatch.setattr(runtime, "_program", lambda: str(app / "_internal"))
    assert runtime.bundled() and runtime.folder() == where and not runtime.offered()
    assert not runtime.present()
    # The texts of the licences are beside the libraries and with the other notices.
    for project, _ in LIBRARIES:
        for folder in (where / "licenses", tmp_path / "notices" / "NVIDIA"):
            assert (folder / f"nvidia_{project}_cu12.txt").read_text() == f"Terms of {project}"
    assert len(list((tmp_path / "notices" / "NVIDIA").iterdir())) == 3
    # Without a folder of wheels they are fetched, and a second run replaces what the first left.
    assert stage.stage(app, tell=told.append) == where
    assert [name for name, span in host.asked] == [wheel.name for wheel in table]
    assert runtime.bundled()


def test_build_fails_where_the_application_would_carry_something_else(shop, tmp_path, capsys):
    table, host, made, loaded = shop
    stage = packaging("stage")
    app = tmp_path / "dist" / "SPD DC Calculator"
    stray = app / "_internal" / "gpu" / "other"
    stray.mkdir(parents=True)
    (stray / "cudart64_12.dll").write_bytes(b"MZ")
    # What is beside the set would be packed with it: a download that could not be deleted, for one.
    with pytest.raises(RuntimeError, match="not as expected") as raised:
        stage.stage(app, source=made)
    assert "'other'" in str(raised.value)
    shutil.rmtree(stray)
    # A wheel that is not the published one stops the build, with what the application would tell.
    other = tmp_path / "other"
    shutil.copytree(made, other)
    (other / table[2].name).write_bytes(b"not the wheel")
    with pytest.raises(SystemExit) as ended:
        stage.main([str(app), "", str(other)])
    assert str(ended.value).startswith("NVIDIA libraries: ") and table[2].name in str(ended.value)
    with pytest.raises(SystemExit, match="usage"):
        stage.main([])
    # As the build calls it: the application, the folder of notices, and no folder of wheels.
    capsys.readouterr()
    stage.main([str(app), str(tmp_path / "notices")])
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "NVIDIA libraries:   0 %" and lines[-1].startswith("NVIDIA libraries: ")
    assert lines[-1].endswith(str(Path("_internal") / "gpu" / runtime.SET))
    assert (tmp_path / "notices" / "NVIDIA" / "nvidia_cudss_cu12.txt").is_file()


def test_notices_tell_what_the_installer_carries():
    prepare = packaging("prepare")
    text = prepare.libraries()
    # The libraries by name, where they are, where they came from and whose terms they are under.
    assert f"_internal\\gpu\\{runtime.SET}" in text and text.isascii()
    flat = " ".join(text.split())
    for wheel in runtime.WHEELS["win32"]:
        assert wheel.title in text and wheel.url in text and wheel.terms in flat
        assert all(PurePosixPath(member).name in text for member, _ in wheel.files)
    assert "unmodified" in flat and "not sponsored or endorsed by NVIDIA" in flat
    assert "NOT part of this installer" in prepare.FETCHED and "NOT part" not in text
    if prepare.bundled():
        # An environment that the installer is built in has the Python packages of the GPU.
        assert prepare.components(True).endswith(prepare.APACHE + text)
        assert prepare.components(False).endswith(prepare.APACHE + prepare.FETCHED)
    assert "vcomp140.dll" in prepare.components(True)


def test_check_of_an_application_that_came_with_the_libraries(shop, program, tmp_path, monkeypatch):
    table, host, made, loaded = shop
    launcher = packaging("launcher")
    windows = tmp_path / "Windows" / "System32"
    brought = library(program / "PySide6" / "msvcp140.dll", 14, 44, 35211, 0)
    old = library(windows / "msvcp140.dll", 14, 29, 30133, 0)
    new = library(windows / "new" / "msvcp140.dll", 14, 52, 37029, 0)
    openmp = program / "vcomp140.dll"
    openmp.write_bytes(b"MZ")
    (windows / "vcomp140.dll").write_bytes(b"MZ")
    lines = []

    def code(found=None, base=program, **changed):
        answer = dict(loaded=True, layer=True, text="as it is", openmp=str(openmp), cpp=brought)
        answer.update(copies=[changed.get("cpp", brought)])
        answer.update(changed)
        monkeypatch.setattr(launcher, "_as_worker", lambda note: tuple(answer.values()))
        found = found or gpu.Verdict(False, "no driver here", gpu.DRIVER, library="1.0.0")
        del lines[:]
        return launcher._carried(lines.append, base, found, [brought])

    # Without the libraries in its folder the application would fetch them, which this check refuses.
    assert code() == 18 and lines == [f"libraries that came with the application: {runtime.fetched()}"]
    where = program / "gpu" / runtime.SET
    runtime.install(source=made, target=where)
    assert code() == 0
    assert lines == [
        f"libraries that came with the application: {where}",
        f"C++ runtime of the worker process: {brought} · version 14.44.35211.0"
        " · the application brings 14.44.35211.0",
        f"copies of the C++ runtime in the worker process: {brought}",
    ]
    # With a GPU the check ends the same, and it fails where the libraries told no version of cuDSS.
    assert code(gpu.Verdict(True, "GPU 분해 확인", gpu.READY, "GPU", "1.0.0")) == 0
    assert code(gpu.Verdict(False, "no driver here", gpu.DRIVER)) == 13
    assert code(gpu.Verdict(False, "no library", gpu.LIBRARY, library="1.0.0")) == 13
    # They are to be in the folder of the program that is checked.
    assert code(base=tmp_path / "elsewhere") == 18
    # A worker process that did not load the packages, or found no threading layer beside cuDSS.
    assert code(loaded=False) == 16 and code(layer=False) == 17
    # The OpenMP runtime is the copy of the application, not one of the system and not none.
    assert code(openmp=str(windows / "vcomp140.dll")) == 20 and code(openmp=None) == 20
    # The C++ runtime of the worker process is no older than the copy the application brings.
    assert code(cpp=old) == 21
    assert lines[-2].endswith("version 14.29.30133.0 · the application brings 14.44.35211.0")
    assert code(cpp=None, copies=[]) == 21
    assert lines[-2].startswith("C++ runtime of the worker process: None · version unknown")
    assert lines[-1] == "copies of the C++ runtime in the worker process: none"
    assert code(cpp=str(tmp_path / "gone.dll")) == 21 and "version unknown" in lines[-2]
    assert code(cpp=new) == 0 and "version 14.52.37029.0" in lines[-2]
    # It is the only one in that process: nvmath-python and cuDSS are given the same copy.
    assert code(copies=[brought, old]) == 21
    assert lines[-1] == f"copies of the C++ runtime in the worker process: {brought}, {old}"
    assert code(copies=["OSError: the libraries of the process could not be listed"]) == 21
    # Nothing was fetched into the folder of the user along the way.
    runtime.fetched().mkdir(parents=True)
    assert code() == 19
    shutil.rmtree(runtime.fetched().parent)
    assert code() == 0

    # An application without a copy of its own has nothing to compare with, and any version will do.
    assert launcher._new_enough(lines.append, [], old, [old])
    assert lines[-2].endswith("the application brings none")
    assert not launcher._new_enough(lines.append, [], None, [])
    # A runtime that states no version is not taken for one that is new enough.
    bare = library(windows / "bare" / "msvcp140.dll")
    assert not launcher._new_enough(lines.append, [], bare, [bare])
    assert lines[-2].endswith("version unknown · the application brings none")


def test_what_a_worker_process_of_the_self_test_answers(shop, monkeypatch):
    launcher = packaging("launcher")
    sent, lines, seen = [], [], []
    nothing = (False, False, "ImportError: no nvmath here", None, None, [])

    class Link:
        def send(self, message):
            sent.append(message)

    def fails(threads):
        raise ImportError("no nvmath here")

    # Without the packages it answers as many things as with them, and the check reads all of them.
    monkeypatch.setattr(gpu, "_load", fails)
    launcher._worker(Link())
    assert sent == [("answer", nothing)]
    monkeypatch.setattr(gpu, "_apart", lambda work, seconds, stop: seen.append(work) or sent[0][1])
    assert launcher._as_worker(lines.append) == nothing and seen == [launcher._worker]
    assert lines == [
        "as a worker process: ImportError: no nvmath here",
        "OpenMP runtime of the worker process: None",
    ]

    # A worker process that is lost, or does not answer in time, is one that loaded nothing.
    def lost(work, seconds, stop):
        raise RuntimeError("the process ended without an answer")

    monkeypatch.setattr(gpu, "_apart", lost)
    assert launcher._as_worker(lines.append) == (
        False,
        False,
        "RuntimeError: the process ended without an answer",
        None,
        None,
        [],
    )

    # Where the libraries of a process cannot be listed, the answer tells why, and is no copy.
    def unlisted(name):
        raise OSError("the libraries of the process could not be listed")

    assert launcher._copies("msvcp140.dll") == launcher._modules("msvcp140.dll")
    monkeypatch.setattr(launcher, "_modules", unlisted)
    assert launcher._copies("msvcp140.dll") == [
        "OSError: the libraries of the process could not be listed"
    ]


def test_self_test_notes_the_proxy_that_the_build_names(shop, program, monkeypatch):
    launcher = packaging("launcher")
    scripts = Path(__file__).resolve().parent.parent / "packaging"
    dead = "http://127.0.0.1:9"
    lines = []
    monkeypatch.setenv("HTTPS_PROXY", dead)
    launcher._proxy(lines.append)
    assert lines == [f"proxy of this process: {dead}"]
    # Both scripts of the build name that proxy, and stop where this line was not noted.
    for name in ("build.ps1", "verify-install.ps1"):
        text = (scripts / name).read_text(encoding="utf8")
        assert f'"{dead}"' in text and f'$dead = "{lines[0]}"' in text
    monkeypatch.delenv("HTTPS_PROXY")
    launcher._proxy(lines.append)
    assert lines[-1] == "proxy of this process: none"
    # The check of the GPU path notes it first, before it looks at anything.
    monkeypatch.setenv("HTTPS_PROXY", dead)
    monkeypatch.setattr(sys, "_MEIPASS", str(program), raising=False)
    monkeypatch.setattr(gpu, "examine", lambda: gpu.Verdict(False, "no packages", gpu.ABSENT))
    del lines[:]
    assert launcher.gpu_test(lines.append) == 11
    assert lines[0] == f"proxy of this process: {dead}"
    assert lines[1:3] == [
        "msvcp140.dll in the application: no",
        "msvcp140.dll of this system: none or unknown",
    ]
    assert lines[-1].startswith("without the libraries: Verdict(ok=False, text='no packages'")


WITHOUT_QT = """
import importlib.util, json, sys
from spd_dc import gpu, runtime

spec = importlib.util.spec_from_file_location("launcher", sys.argv[1])
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)
if sys.argv[2] == "alone":
    # A computer without the Visual C++ Redistributable, or with one that is of no use.
    runtime._system = lambda: "no folder of the system"
before = launcher._modules("msvcp140.dll")
error = ""
try:
    gpu._load(2)
except Exception as failure:
    error = f"{type(failure).__name__}: {failure}"
qt = sorted(name for name in sys.modules if name.split(".")[0] in ("PySide6", "shiboken6"))
held = launcher._modules("msvcp140.dll")
named = launcher._module("msvcp140.dll")
print(json.dumps({"error": error, "qt": qt, "before": before, "held": held, "named": named}))
"""


@pytest.mark.skipif(sys.platform != "win32", reason="the loader of Windows is what is asked")
@pytest.mark.parametrize("system", ["as it is", "alone"])
def test_process_without_qt_is_given_one_c_runtime_on_windows(system, tmp_path):
    if not gpu.installed():
        pytest.skip("nvmath-python is what asks for the C++ runtime by its name")
    own = [
        os.path.join(place, "msvcp140.dll")
        for package in runtime.BESIDE
        for place in importlib.util.find_spec(package).submodule_search_locations
        if os.path.isfile(os.path.join(place, "msvcp140.dll"))
    ]
    there = os.path.join(runtime._system(), "msvcp140.dll")
    assert own, "the wheels of Qt bring the C++ runtime"
    script = tmp_path / "without_qt.py"
    script.write_text(WITHOUT_QT, encoding="utf8")
    launcher = Path(__file__).resolve().parent.parent / "packaging" / "launcher.py"
    env = dict(os.environ, SPD_DC_HOME=str(tmp_path / "home"))
    done = subprocess.run(
        [sys.executable, str(script), str(launcher), system],
        cwd=launcher.parent.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout.strip().splitlines()[-1])
    print(system, found, runtime._version(own[0]), runtime._version(there))
    # The packages of the GPU were loaded as a worker process loads them, into a process without Qt.
    assert found["error"] == "" and found["qt"] == []
    # They ask for the runtime by its name, and were given the one that the process held
    # before them: there is one copy in the process, and no second from another place.
    assert len(found["held"]) == 1 and os.path.samefile(found["held"][0], found["named"])
    held = found["held"][0]
    if found["before"]:
        # What numpy or scipy had loaded by its name stays: a library is not exchanged.
        assert found["held"] == found["before"]
    elif system == "alone" or runtime._version(own[0]) >= runtime._version(there):
        assert any(os.path.samefile(held, path) for path in own)
    else:
        assert os.path.samefile(held, there)


def test_build_deletes_again_what_a_scanner_held(shop, tmp_path, monkeypatch):
    table, host, made, loaded = shop
    stage = packaging("stage")
    app = tmp_path / "dist" / "SPD DC Calculator"
    (app / "_internal").mkdir(parents=True)
    store = app / "_internal" / "gpu" / runtime.STORE
    install = runtime.install

    def held(*args, **kwargs):
        # The folder of downloads could not be deleted: a scanner was reading a wheel in it.
        target = install(*args, **kwargs)
        store.mkdir()
        (store / table[0].name).write_bytes(b"held")
        return target

    monkeypatch.setattr(runtime, "install", held)
    monkeypatch.setattr(stage, "PAUSE", 0.0)
    stage.stage(app, source=made, tell=lambda line: None)
    assert not store.exists() and runtime._whole(app / "_internal" / "gpu" / runtime.SET)
    # One that stays held stops the build: it would be packed with the libraries.
    tried = []
    monkeypatch.setattr(stage, "rmtree", lambda path, ignore_errors: tried.append(path))
    with pytest.raises(RuntimeError, match="not as expected") as raised:
        stage.stage(app, source=made, tell=lambda line: None)
    assert f"'{runtime.STORE}'" in str(raised.value) and tried == [store] * stage.TRIES
