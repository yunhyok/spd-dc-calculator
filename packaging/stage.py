"""Put the NVIDIA libraries into the packaged application, where it looks for what came with it.

The build of the installer runs this after PyInstaller. The wheels are fetched from PyPI, or
taken from a folder, each is checked against its hash, and the libraries are unpacked with the
texts of their licences, by the code that did this on the computer of the user before
version 0.4.0. Nothing but the libraries is left in the application.
"""

import sys
import time
from pathlib import Path, PurePosixPath
from shutil import copyfile, rmtree

from spd_dc import runtime

CONTENTS = "_internal"  # where PyInstaller puts what a program brings along: its sys._MEIPASS
TRIES = 20  # times the folder of downloads is deleted again before the build gives up
PAUSE = 0.5  # seconds between them


def expected():
    """The files of the set, by their paths in its folder."""
    wheels = runtime.wheels()
    libraries = {PurePosixPath(member).name for wheel in wheels for member, _ in wheel.files}
    licences = {f"licenses/{wheel.name.split('-')[0]}.txt" for wheel in wheels}
    return libraries | licences | {runtime.MANIFEST}


def stage(app, source=None, notices=None, tell=print):
    """Unpack the libraries into the application in the folder app, and return their folder.

    source is a folder that holds the wheels, for a build without the internet. The texts of
    the licences are also copied to the folder notices, which the installer puts with the others.
    """
    base = Path(app) / CONTENTS
    if not base.is_dir():
        raise RuntimeError(f"not a packaged application: {app}")
    target = base / "gpu" / runtime.SET
    tenth = [-1]

    def report(part, text):
        if int(part * 10) > tenth[0]:
            tenth[0] = int(part * 10)
            tell(f"NVIDIA libraries: {10 * tenth[0]:3d} %")

    runtime.install(report, source=Path(source) if source else None, target=target)
    # What was downloaded is deleted at the end. A virus scanner may hold such a file for a
    # moment, so the folder is deleted again for a while. It must not be packed if that failed.
    store = target.parent / runtime.STORE
    for _ in range(TRIES):
        if not store.exists():
            break
        time.sleep(PAUSE)
        rmtree(store, ignore_errors=True)
    found = {path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file()}
    beside = sorted(path.name for path in target.parent.iterdir() if path != target)
    if found != expected() or beside or not runtime._whole(target):
        raise RuntimeError(
            f"the libraries are not as expected in {target.parent}: "
            f"missing {sorted(expected() - found)}, not expected {sorted(found - expected()) + beside}"
        )
    for name in sorted(found):
        tell(f"{(target / name).stat().st_size:>13,d}  {name}")
    if notices:
        kept = Path(notices) / "NVIDIA"
        kept.mkdir(parents=True, exist_ok=True)
        for path in sorted((target / "licenses").iterdir()):
            copyfile(path, kept / path.name)
    return target


def main(arguments):
    if not 1 <= len(arguments) <= 3:
        raise SystemExit("usage: stage.py APPLICATION [NOTICES [WHEELS]]")
    app, notices, source = (*arguments, None, None)[:3]
    # The messages of the application are Korean, and the console of a build may have no Hangul.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")
    try:
        target = stage(app, source or None, notices or None)
    except RuntimeError as error:
        raise SystemExit(f"NVIDIA libraries: {error}") from error
    print(f"NVIDIA libraries: {target}")


if __name__ == "__main__":
    main(sys.argv[1:])
