"""The NVIDIA libraries that GPU factorization loads: cuDSS, cuBLAS and NVRTC for CUDA 12.

NVIDIA publishes them as wheels on PyPI, under licence terms of its own. install() fetches these
wheels, checks each against the hash below and unpacks the libraries. The build of the installer
does this once, into the folder of the program, so that the application comes with them and
fetches nothing on the computer of its user, which need not reach the internet. An application
that came without them, as one that runs from its source does, fetches them into a folder of the
user. activate() makes a process load them from the one place or the other. Where the libraries
are installed in another way, with pip or with the CUDA Toolkit, nvmath-python finds them by
itself and nothing here is needed.
"""

import ctypes
import hashlib
import json
import os
import queue
import shutil
import struct
import sys
import threading
import time
from dataclasses import dataclass
from http.client import HTTPException
from importlib.util import find_spec
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile

from .preferences import home

SET = "cu12-1"  # name of this set of libraries, which changes with the wheels below
STORE = "downloads"  # folder beside the set for what is fetched, deleted when the set is unpacked
HOST = "https://files.pythonhosted.org/packages"
MANIFEST = "manifest.json"
BLOCK = 1024 * 1024
# Connections in a row that may bring nothing before a file is given up, and times a file may
# start over because the host sent it from its first byte when the rest was asked for.
ATTEMPTS = 4
SECONDS = 60.0  # longest wait for the file host
PAUSE = 1.5  # seconds before a connection is tried again
SPARE = 64 * BLOCK  # room that stays free on the disk
BUSY = "GPU 구성 요소가 사용 중입니다. 진행 중인 계산과 다른 창을 닫고 다시 시도하세요."
ANSI = "mbcs"  # how Windows reads a path that a library hands to it as bytes


@dataclass(frozen=True)
class Wheel:
    title: str  # what it holds
    terms: str  # the licence that NVIDIA publishes it under
    name: str  # file name on PyPI
    place: str  # folder of the file on the file host of PyPI
    sha256: str
    size: int
    files: tuple  # (member, bytes) of each library that is unpacked
    licence: str  # member with the text of the licence

    @property
    def url(self):
        return f"{HOST}/{self.place}/{self.name}"


EULA = "NVIDIA CUDA Toolkit End User License Agreement"
# The libraries for Windows on x64. cuDSS imports cuBLAS and NVRTC, and cuBLAS imports cuBLASLt.
WHEELS = {
    "win32": (
        Wheel(
            "cuBLAS 12.9.2.10",
            EULA,
            "nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl",
            "20/e2/fc9a0e985249d873150276d5afb02e39a66817fedbf1a385724393e505ed",
            "623f43027d40d44ceadf0043f002bd25cf353e8f13ce90b9a87057019f560661",
            553_162_896,
            (
                ("nvidia/cublas/bin/cublasLt64_12.dll", 668_673_536),
                ("nvidia/cublas/bin/cublas64_12.dll", 102_518_272),
            ),
            "nvidia_cublas_cu12-12.9.2.10.dist-info/licenses/License.txt",
        ),
        Wheel(
            "CUDA NVRTC 12.9.86",
            EULA,
            "nvidia_cuda_nvrtc_cu12-12.9.86-py3-none-win_amd64.whl",
            "52/de/823919be3b9d0ccbf1f784035423c5f18f4267fb0123558d58b813c6ec86",
            "72972ebdcf504d69462d3bcd67e7b81edd25d0fb85a2c46d3ea3517666636349",
            76_408_187,
            (
                ("nvidia/cuda_nvrtc/bin/nvrtc64_120_0.dll", 89_832_960),
                ("nvidia/cuda_nvrtc/bin/nvrtc-builtins64_129.dll", 7_217_664),
            ),
            "nvidia_cuda_nvrtc_cu12-12.9.86.dist-info/licenses/License.txt",
        ),
        Wheel(
            "cuDSS 1.0.0.35",
            "License Agreement for NVIDIA Math Libraries Software Development Kits",
            "nvidia_cudss_cu12-1.0.0.35-py3-none-win_amd64.whl",
            "57/d4/b95515f604ea238363f6079a6d2fde3e0b5ac13d022310e3859174435477",
            "8526cf87914a2f047f2e470778f4665bf76794e3e2ffc541e3847d25e8b82b07",
            218_489_456,
            (
                ("nvidia/cu12/bin/cudss64_1.dll", 301_424_752),
                ("nvidia/cu12/bin/cudss_mtlayer_vcomp14064_1.dll", 92_272),
            ),
            "nvidia_cudss_cu12-1.0.0.35.dist-info/licenses/LICENSE.txt",
        ),
    )
}
# What activate() loads, each after the libraries it imports. The others are loaded by these.
ORDER = {"win32": ("cublasLt64_12.dll", "cublas64_12.dll", "nvrtc64_120_0.dll", "cudss64_1.dll")}

_held = []  # the libraries of this process, which stay loaded
SYSTEM = sys.platform  # the key of this system in the tables here


def wheels():
    """The wheels for this system. There are none where install() has nothing to offer."""
    return WHEELS.get(SYSTEM, ())


def offered():
    """Whether install() has something to fetch here. An application that came with them has not."""
    return bool(wheels()) and not bundled()


def sizes():
    """Bytes to download, and bytes of the libraries once they are unpacked."""
    return sum(w.size for w in wheels()), sum(size for w in wheels() for _, size in w.files)


def _program():
    """The folder of the packaged application that holds what came with it. None from the source."""
    return getattr(sys, "_MEIPASS", None) if getattr(sys, "frozen", False) else None


def packaged():
    """Whether this is the packaged application, which brings the runtime libraries it needs."""
    return _program() is not None


def shipped():
    """Where the libraries are that came with the application. None where it runs from its source."""
    base = _program()
    return Path(base) / "gpu" / SET if base else None


def fetched():
    """Where the libraries are that this application fetched for its user."""
    return home() / "gpu" / SET


def bundled():
    """Whether the application came with the libraries, all of them. It uses these then."""
    place = shipped()
    return place is not None and _whole(place)


def folder():
    """Where the libraries are loaded from: what came with the application, or else what it fetched."""
    return shipped() if bundled() else fetched()


def spelled():
    """Whether cuDSS can open its threading layer by the path that nvmath-python gives it.

    nvmath-python writes this path in UTF-8, and cuDSS opens it with a call of Windows that
    reads the bytes in the code page of the system. The two agree on ASCII, and on every path
    where that code page is UTF-8. They do not on a folder with Hangul in its name where the
    code page is 949, which a folder of the user often is and the folder of the program
    seldom. Libraries from elsewhere are not looked at here.
    """
    if SYSTEM != "win32" or not _held:
        return True
    path = str(folder())
    if path.isascii():
        return True  # the same bytes in every code page of Windows, which is not asked then
    try:
        return path.encode(ANSI) == path.encode()
    except LookupError:
        return True  # no such code page here, so nothing to compare
    except (UnicodeError, OSError):
        return False  # letters that the code page has not, or Windows did not convert them


def _listed(where):
    """The libraries that a folder says it holds, by name with their sizes."""
    try:
        manifest = json.loads((where / MANIFEST).read_text(encoding="utf8"))
        files = manifest["files"] if manifest["set"] == SET else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return files if isinstance(files, dict) else {}


def _whole(where):
    """Whether every library of the set is in a folder, with the size it had when unpacked."""
    files = _listed(where)
    expected = {PurePosixPath(member).name: size for w in wheels() for member, size in w.files}
    try:
        return (
            bool(expected)
            and files == expected
            and all((where / name).stat().st_size == size for name, size in files.items())
        )
    except OSError:
        return False


def installed():
    """Whether the libraries are there to be loaded, with the application or as it fetched them."""
    return _whole(folder())


# cuDSS and nvmath-python are linked to the C++ runtime of Microsoft and bring none along. Windows
# has it once the Visual C++ Redistributable is installed, and Qt has a copy beside these packages.
NEEDS = {"win32": ("msvcp140.dll",)}
BESIDE = ("PySide6", "shiboken6")
_supported = False


def _open(path):
    return ctypes.WinDLL(path)


def _loaded(name):
    """Whether this process holds a library of that name already, wherever it was loaded from."""
    if not hasattr(ctypes, "WinDLL"):
        return False
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetModuleHandleW.restype = ctypes.c_void_p
    kernel.GetModuleHandleW.argtypes = (ctypes.c_wchar_p,)
    return bool(kernel.GetModuleHandleW(name))


def _system():
    """The folder of Windows with the libraries that are installed for all programs."""
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")


def _version(path):
    """The version that a library file states of itself, as four numbers, or () if it states none."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return ()
    # The version resource is named in 16-bit letters. Its fixed part follows the name and begins
    # with a number that marks it, and the version of the file comes two numbers later.
    named = data.find("VS_VERSION_INFO".encode("utf-16-le"))
    at = data.find(struct.pack("<I", 0xFEEF04BD), named, named + 64) if named >= 0 else -1
    if at < 0 or len(data) < at + 16:
        return ()
    upper, lower = struct.unpack_from("<II", data, at + 8)
    return (upper >> 16, upper & 0xFFFF, lower >> 16, lower & 0xFFFF)


def _spare(name):
    """Load a library that the compiled code of GPU factorization imports by its name.

    A process that holds one already keeps it. That is every process of the packaged
    application, with or without a window: the run-time hook of PyInstaller for PySide6 imports
    QtCore as the process starts, and with it the copy of the runtime beside Qt (14.44).

    A process without Qt, as a worker process of the application run from its source, is given
    the newer of that copy and the one of the system, by its path, and the copy beside Qt if
    they are the same. nvmath-python and cuDSS were built with compilers of Microsoft from 2025
    (14.44 and 14.43), and Microsoft requires the runtime to be at least as new as the newest
    compiler of what uses it: in a runtime from before version 14.40, locking a mutex of such
    code can read through a null pointer. What is installed on a computer may be years older
    than that, more so where the computer does not reach the internet. Returns None if there is
    no runtime anywhere: what needs it then tells what is missing.
    """
    if _loaded(name):
        try:
            return _open(name)
        except OSError:
            pass
    found = []
    for package in BESIDE:
        try:
            spec = find_spec(package)
        except (ImportError, ValueError):
            spec = None
        for place in (spec.submodule_search_locations or ()) if spec else ():
            found.append(os.path.join(place, name))
    found.append(os.path.join(_system(), name))
    # Sorting keeps the order of equal ones, and a file that states no version comes last.
    for path in sorted(filter(os.path.isfile, found), key=_version, reverse=True):
        try:
            return _open(path)
        except OSError:
            pass
    try:
        return _open(name)  # wherever else Windows finds one
    except OSError:
        return None


def support():
    """Load what nvmath-python and cuDSS are linked to, once in a process, before either is loaded.

    A process with Qt has the C++ runtime from Qt. One without, as a worker process of the
    application run from its source, would be given the one of the system, however old, by
    whatever asks for it by its name first.
    """
    global _supported
    if not _supported:
        _supported = True
        for name in NEEDS.get(SYSTEM, ()):
            _spare(name)


def activate():
    """Load the installed libraries into this process, where nvmath-python then finds them.

    Returns whether they are loaded. Without an installed set only support() is called, and
    nvmath-python looks for the libraries where pip or the CUDA Toolkit put them.
    """
    support()
    if _held:
        return True
    if not installed():
        return False
    where = str(folder())
    # NVRTC loads its built-in functions by name, which Windows looks up along PATH.
    os.environ["PATH"] = where + os.pathsep + os.environ.get("PATH", "")
    held = []
    if hasattr(os, "add_dll_directory"):
        held.append(os.add_dll_directory(where))
    for name in ORDER.get(SYSTEM, ()):
        held.append(_open(os.path.join(where, name)))
    _held.extend(held)
    return True


def _kept(store, wheel):
    """Bytes of a wheel that the folder of downloads holds, whole or as the part that was received."""
    for name in (wheel.name, wheel.name + ".part"):
        try:
            return min((store / name).stat().st_size, wheel.size)
        except OSError:
            pass
    return 0


def _room(path, need):
    try:
        free = shutil.disk_usage(path).free
    except OSError:
        return
    if free < need + SPARE:
        raise RuntimeError(
            f"디스크 공간이 부족합니다 · {path} · 필요 {need / 1e9:.1f} GB, 여유 {free / 1e9:.1f} GB"
        )


class _Other(Exception):
    """The host answered with something that is not the file."""


class _Local(Exception):
    """The file that is being received could not be opened or written."""


def _local(call, *args):
    """Open or write the file that is being received. What fails here is not the connection."""
    try:
        return call(*args)
    except OSError as error:
        raise _Local(error) from error


def _receive(url, headers, replies, halt):
    """Read one answer of the file host, in a thread of its own, into the queue replies.

    First comes what the answer says of itself (status, Content-Length, Content-Range and
    Content-Type), then each block of the content, then an empty block at its end, or the
    exception that ended it. A read that waits for the host cannot be given up from outside.
    So whoever asked sets halt and leaves this thread, which ends by itself once the host
    answers or the wait runs out.
    """

    def put(item):
        while not halt.is_set():
            try:
                replies.put(item, timeout=0.2)
                return True
            except queue.Full:
                pass
        return False

    try:
        with urlopen(Request(url, headers=headers), timeout=SECONDS) as response:
            head = response.headers
            told = (head.get(name) for name in ("Content-Length", "Content-Range", "Content-Type"))
            if not put((response.status, *told)):
                return
            while block := response.read(BLOCK):
                if not put(block):
                    return
        put(b"")
    except Exception as error:
        put(error)


def _meant(wheel, have, status, length, span, kind):
    """Check that an answer is this wheel, from the byte that was asked for. Returns that byte.

    A proxy or a sign-in page answers with a page of its own, which must not be kept as a part
    of the file. What says nothing about its size is taken, and the hash decides in the end.
    """
    if (kind or "").strip().lower().startswith("text/"):
        raise _Other(f"Content-Type {kind}")
    try:
        if status == 206:
            unit, _, rest = (span or "").partition(" ")
            where, _, total = rest.partition("/")
            begin = int(where.partition("-")[0])
            if unit != "bytes" or begin != have or (total != "*" and int(total) != wheel.size):
                raise _Other(f"Content-Range {span}")
            return begin
        if length is not None and int(length) != wheel.size:
            raise _Other(f"{int(length):,} bytes")
    except ValueError:
        raise _Other(f"Content-Range {span} · Content-Length {length}") from None
    return 0


def _fetch(wheel, target, advance, check):
    """Download one wheel to target and check it against its hash. A partial file is continued.

    check is called a few times a second, also while the host is silent, and may raise to stop.
    """
    part = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    have = 0
    if part.exists():
        if part.stat().st_size >= wheel.size:
            part.unlink()
        else:
            with part.open("rb") as stream:
                while block := stream.read(BLOCK):
                    check()
                    digest.update(block)
                    have += len(block)
                    advance(have)
    failure = None
    idle = 0  # connections in a row that brought nothing
    over = 0  # times the host sent the file from its start when the rest was asked for
    while have < wheel.size and idle < ATTEMPTS and over < ATTEMPTS:
        check()
        if failure is not None or idle:
            time.sleep(PAUSE)
        got = 0
        replies, halt = queue.Queue(8), threading.Event()
        headers = {"Range": f"bytes={have}-"} if have else {}
        reader = threading.Thread(
            target=_receive, args=(wheel.url, headers, replies, halt), daemon=True
        )
        reader.start()
        stream = None
        try:
            while have < wheel.size:
                try:
                    item = replies.get(timeout=0.2)
                except queue.Empty:
                    check()
                    continue
                if isinstance(item, Exception):
                    raise item
                if isinstance(item, tuple):
                    if _meant(wheel, have, *item) != have:
                        # The host sent the whole file, not the rest of it. What was received is
                        # lost, and so is this once more if the connection breaks off.
                        digest, have, over = hashlib.sha256(), 0, over + 1
                    stream = _local(part.open, "ab" if have else "wb")
                    continue
                if not item:
                    break
                check()
                _local(stream.write, item)
                digest.update(item)
                have += len(item)
                got += len(item)
                advance(have)
            if have < wheel.size:
                failure = ConnectionError("연결이 끊겼습니다")
        except HTTPError as error:
            if error.code < 500 and error.code != 429:
                raise RuntimeError(f"내려받기 실패 · {wheel.name} · HTTP {error.code}") from error
            failure = error
        except _Other as error:
            raise RuntimeError(
                f"내려받기 실패 · {wheel.name} · 파일 호스트가 다른 내용을 보냈습니다 ({error})\n"
                "프록시나 보안 프로그램이 응답을 바꾸는지 확인하거나, 다른 PC에서 받은 파일로 설치하세요."
            ) from error
        except _Local as error:
            # A full disk or a folder that takes no file: another connection would not help.
            raise RuntimeError(
                f"내려받은 파일을 저장할 수 없습니다 · {part.parent} · {error}\n"
                "디스크의 여유 공간과 이 폴더에 쓸 권한을 확인하세요."
            ) from error
        except (OSError, HTTPException, ValueError) as error:
            # A connection that failed or broke off: the next one asks for what is missing.
            failure = error
        finally:
            halt.set()
            if stream:
                stream.close()
        idle = 0 if got else idle + 1
    if have < wheel.size and over >= ATTEMPTS:
        raise RuntimeError(
            f"내려받기 실패 · {wheel.name} · 연결이 끊길 때마다 파일 호스트가 처음부터 다시 보냈습니다\n"
            "프록시가 이어받기를 막는지 확인하거나, 다른 PC에서 받은 파일로 설치하세요."
        )
    if have < wheel.size:
        reason = getattr(failure, "reason", failure)
        raise RuntimeError(
            f"내려받기 실패 · {wheel.name} · {reason or '연결이 끊겼습니다'}\n"
            "인터넷 연결과 프록시 설정을 확인한 뒤 다시 시도하면 받은 곳부터 이어집니다."
        )
    if digest.hexdigest() != wheel.sha256:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"내려받은 파일이 게시된 해시와 다릅니다 · {wheel.name}")
    part.replace(target)


def _same(wheel, path, advance, check):
    """Whether the file at path is this wheel, by its size and hash."""
    try:
        if path.stat().st_size != wheel.size:
            return False
        digest = hashlib.sha256()
        done = 0
        with path.open("rb") as stream:
            while block := stream.read(BLOCK):
                check()
                digest.update(block)
                done += len(block)
                advance(done)
    except OSError:
        return False
    return digest.hexdigest() == wheel.sha256


def _unpack(wheel, path, into, advance, check):
    """Unpack the libraries of one wheel and the text of its licence. Returns their names and sizes."""
    files = {}
    done = 0
    with ZipFile(path) as archive:
        for member, size in wheel.files:
            info = archive.getinfo(member)
            if info.file_size != size:
                raise BadZipFile(member)
            name = PurePosixPath(member).name
            with archive.open(info) as source, (into / name).open("wb") as target:
                while block := source.read(BLOCK):
                    check()
                    target.write(block)
                    done += len(block)
                    advance(done)
            files[name] = size
        licences = into / "licenses"
        licences.mkdir(exist_ok=True)
        (licences / (wheel.name.split("-")[0] + ".txt")).write_bytes(archive.read(wheel.licence))
    return files


def _swap(fresh, target):
    """Put the folder fresh in the place of target. A scanner may hold new files for a moment."""
    for attempt in range(3):
        try:
            if target.exists():
                shutil.rmtree(target)
            fresh.replace(target)
            return
        except OSError as error:
            if attempt == 2:
                raise RuntimeError(BUSY) from error
            time.sleep(PAUSE)


def install(report=lambda part, text: None, check=lambda: None, source=None, target=None):
    """Fetch the wheels, or take them from the folder source, and unpack the libraries.

    report receives the part that is done, from 0 to 1, and a line of text. check may raise to
    stop: what was downloaded stays, and the next call goes on from there. The libraries go to
    the folder of the user, or to target, which the build of the installer names in the program
    it packs. Returns the folder.
    """
    chosen = wheels()
    if not chosen:
        raise RuntimeError("이 운영체제에서는 GPU 구성 요소를 pip로 설치합니다.")
    target = Path(target) if target else fetched()
    store = target.parent / STORE
    fresh = target.with_name(SET + ".new")
    download, unpacked = sizes()
    total = download + unpacked
    try:
        store.mkdir(parents=True, exist_ok=True)
        if fresh.exists():
            shutil.rmtree(fresh)
    except OSError as error:
        raise RuntimeError(f"GPU 구성 요소 폴더를 준비할 수 없습니다 · {error}") from error
    base = 0

    def advance(done, text):
        report(min((base + done) / total, 1.0), text)

    try:
        paths = []
        for k, wheel in enumerate(chosen):
            step = f"GPU 구성 요소 {k + 1} / {len(chosen)}   ·   {wheel.title}"
            given = source / wheel.name if source else None
            kept = store / wheel.name

            def verify(done, step=step):
                advance(done, f"{step}   ·   파일 확인 중")

            def receive(done, step=step, wheel=wheel):
                advance(
                    done, f"{step}   ·   내려받는 중 {done / 1e6:,.0f} / {wheel.size / 1e6:,.0f} MB"
                )

            advance(0, step)
            if given and _same(wheel, given, verify, check):
                paths.append(given)
            elif kept.exists() and _same(wheel, kept, verify, check):
                paths.append(kept)
            elif source:
                raise RuntimeError(
                    f"선택한 폴더에 이 파일이 없거나 게시된 해시와 다릅니다 · {wheel.name}"
                )
            else:
                # A whole file that is not this wheel is of no use, and is not counted below.
                kept.unlink(missing_ok=True)
                # What a run before this one received is on the disk already.
                _room(store, sum(w.size - _kept(store, w) for w in chosen[k:]) + unpacked)
                _fetch(wheel, kept, receive, check)
                paths.append(kept)
            base += wheel.size
        _room(store, unpacked)
        fresh.mkdir()
        files = {}
        for wheel, path in zip(chosen, paths, strict=True):

            def unpack(done, wheel=wheel):
                advance(done, f"GPU 구성 요소 설치 중   ·   {wheel.title}")

            files.update(_unpack(wheel, path, fresh, unpack, check))
            base += sum(size for _, size in wheel.files)
        manifest = {"set": SET, "wheels": [w.name for w in chosen], "files": files}
        (fresh / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf8")
        _swap(fresh, target)
    except (BadZipFile, KeyError) as error:
        raise RuntimeError(f"구성 요소 파일의 내용이 예상과 다릅니다 · {error}") from error
    except OSError as error:
        raise RuntimeError(f"GPU 구성 요소를 설치할 수 없습니다 · {error}") from error
    finally:
        shutil.rmtree(fresh, ignore_errors=True)
    shutil.rmtree(store, ignore_errors=True)
    report(1.0, "GPU 구성 요소 설치 완료")
    return target


def present():
    """Whether anything that was fetched is on the disk, also a download that was not finished.

    What came with the application is not meant: that goes when the application is uninstalled.
    """
    try:
        return fetched().parent.exists()
    except OSError:
        return False  # a folder that cannot be looked at, on a share that is gone for one


def remove():
    """Delete the fetched libraries and what was downloaded for them. A scanner may hold a file."""
    for attempt in range(3):
        try:
            shutil.rmtree(fetched().parent)
        except FileNotFoundError:
            pass
        except OSError as error:
            if attempt == 2:
                raise RuntimeError(BUSY) from error
            time.sleep(PAUSE)
            continue
        return
