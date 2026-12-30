"""Read-only discovery of SPICE sources. Never follow model includes or run a simulator."""

import os
import re
import stat
from dataclasses import dataclass, field
from itertools import groupby, islice
from pathlib import Path
from unicodedata import normalize

from . import spice

_EXTENSIONS = {".mod", ".lib", ".cir", ".sp", ".spi", ".spice", ".ckt", ".net", ".txt", ".inc", ".sub"}
_MAX_BYTES = 8 * 1024**2
_MAX_ENTRIES = 100_000
_MAX_INDEX_CHARS = 64 * 1024**2
_COMMENT = re.compile(r"(?m)(?:^[ \t]*\*+|;|(?:^|[ \t])\$)(.*)")
_RESISTOR = re.compile(r"""(?im)^[ \t]*r\S*(?:[ \t]+\S+){2}[ \t]+(?:r[ \t]*=|[\d.+\-{'"])""")
_SWITCH = re.compile(r"(?im)^[ \t]*s\S*(?:[ \t]+\S+){5}(?:[ \t]+(?:on|off))?[ \t]*(?:[;$]|$)")


def _normalize(text):
    return normalize("NFKC", text).casefold().replace("μ", "u")


def _link(status):
    return stat.S_ISLNK(status.st_mode) or (
        getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directory(path):
    for folder in reversed((path, *path.parents)):
        status = folder.lstat()
        if _link(status) or not stat.S_ISDIR(status.st_mode):
            raise ValueError(f"링크가 아닌 라이브러리 폴더를 선택하세요 · {folder}")


def read(path):
    # A folder or file can have been replaced by a link since discovery.
    _directory(path.parent)
    status = path.lstat()
    if _link(status) or not stat.S_ISREG(status.st_mode):
        raise ValueError(f"일반 모델 파일이 아닙니다 · {path}")
    if status.st_size > _MAX_BYTES:
        raise ValueError(f"모델 파일 8 MiB 초과 · {path}")
    with path.open("rb") as stream:
        if not os.path.samestat(status, os.fstat(stream.fileno())):
            raise ValueError(f"모델 파일이 변경되었습니다 · {path}")
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError(f"모델 파일 8 MiB 초과 · {path}")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp949")
    if re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", text):
        raise ValueError(f"바이너리 파일 · {path}")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    declarations = spice.headers(text)
    if not declarations:
        if (
            _RESISTOR.search(text)
            or _SWITCH.search(text)
            or (".param" in text.lower() and re.search(r"(?im)^[ \t]*r\S*(?:[ \t]+\S+){3}", text))
        ):
            declarations = [("", ())]
    return text, declarations


@dataclass(frozen=True, slots=True)
class Entry:
    path: Path
    name: str
    pins: tuple[str, ...]
    info: str
    _key: str = field(repr=False)
    _comments: str = field(repr=False)

    def read(self) -> str:
        """Recheck the selection, including parents replaced by a junction after indexing."""
        text, declarations = read(self.path)
        if (self.name, self.pins) not in declarations:
            raise ValueError(f"모델 이름 또는 핀이 변경되었습니다. 다시 검색하세요 · {self.path}")
        return text


def scan(folder, check=lambda: None, progress=lambda percent, text: None) -> list[Entry]:
    check()
    if not folder:
        raise ValueError("라이브러리 폴더를 선택하세요.")
    root = Path(folder).absolute()
    _directory(root)
    files = []
    skipped = 0

    def inaccessible(error):
        nonlocal skipped
        if Path(error.filename) == root:
            raise error
        skipped += 1

    progress(0, "SPICE 라이브러리 파일 검색 중")
    for directory, subdirs, names in root.walk(on_error=inaccessible):
        check()
        for name in subdirs.copy():
            try:
                if not _link((directory / name).lstat()):
                    continue
            except OSError:
                pass
            subdirs.remove(name)
            skipped += 1
        for name in names:
            if Path(name).suffix.casefold() in _EXTENSIONS:
                files.append(directory / name)
                if len(files) > _MAX_ENTRIES:
                    raise ValueError("모델 파일 10만 개 초과 · 하위 폴더를 선택하세요.")
    entries = []
    characters = 0
    for i, path in enumerate(sorted(files, key=lambda p: str(p).casefold())):
        check()
        progress(100 * i / len(files), f"SPICE 파일 {i + 1:,} / {len(files):,} · {path.name}")
        try:
            text, declarations = read(path)
        except (OSError, ValueError):
            skipped += 1
            continue
        if not declarations:
            skipped += 1
            continue
        if len(entries) + len(declarations) > _MAX_ENTRIES:
            raise ValueError("모델 10만 개 초과 · 하위 폴더를 선택하세요.")
        # A multi-model file shares its comments. Keep only a short preview for the result list.
        comments = " ".join(m[1].strip() for m in _COMMENT.finditer(text) if m[1].strip())
        info = comments[:180]
        comments = _normalize(comments)
        characters += len(comments)
        relative = path.relative_to(root.parent).as_posix()
        for name, pins in declarations:
            key = _normalize(f"{relative}\n{name}")
            characters += len(key) + sum(map(len, pins))
            if characters > _MAX_INDEX_CHARS:
                raise ValueError("모델 검색 색인 용량 초과 · 하위 폴더를 선택하세요.")
            entries.append(Entry(path, name, pins, info, key, comments))
    check()
    progress(100, f"SPICE 모델 {len(entries):,}개 · 건너뜀 {skipped:,}개")
    return entries


def search(entries, query, limit=200) -> list[Entry]:
    terms = _normalize(query).split()
    if not terms:
        return list(islice(entries, limit))

    def matches():
        # Comments apply to the whole file. Prefer a named OFF circuit over an ON sibling.
        others = []
        for comments, group in groupby(entries, key=lambda e: e._comments):
            remaining = [term for term in terms if term not in comments]
            for entry in group:
                if all(term in entry._key for term in remaining):
                    name = _normalize(entry.name or entry.path.stem)
                    if any(term in name for term in terms):
                        yield entry
                    elif len(others) < limit:
                        others.append(entry)
        yield from others

    return list(islice(matches(), limit))
