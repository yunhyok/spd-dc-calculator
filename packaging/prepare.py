"""Generate Windows resources and collect notices from the installed runtime wheels."""

import platform
import sys
from importlib.metadata import distribution, version
from pathlib import Path
from shutil import copyfile

import shapely
from PySide6.QtCore import qVersion
from PySide6.QtGui import QGuiApplication, QIcon

COMPONENTS = """SPD DC Calculator for Windows

The following components are distributed under their respective terms.
See the accompanying component licenses. These notices apply to the
third-party components and do not set a license for the application.

{table}

Qt {qt}, PySide6 Essentials and Shiboken6 {pyside} are used as unmodified
shared libraries under LGPL v3. Copyright The Qt Company Ltd. and other
contributors. The libraries can be replaced by compatible versions.
The user may reverse engineer the application to debug modifications
to the LGPL libraries. GPL v3 and LGPL v3 texts are included here.
Sources:
https://download.qt.io/archive/qt/{series}/{qt}/submodules/
https://code.qt.io/cgit/pyside/pyside-setup.git/tree/?h=v{pyside}
https://code.qt.io/cgit/qt/qtbase.git/tree/?h=v{qt}
https://code.qt.io/cgit/qt/qtsvg.git/tree/?h=v{qt}
"""


def components():
    """The list of what the installer carries, with the versions that this build bundles."""
    python = platform.python_version()
    geos = ".".join(map(str, shapely.geos_version))
    names = {name: version(name) for name in ("numpy", "scipy", "shapely", "XlsxWriter", "PyInstaller")}
    rows = [
        (
            "Python",
            python,
            f"https://www.python.org/downloads/release/python-{python.replace('.', '')}/",
        ),
        ("NumPy", names["numpy"], f"https://github.com/numpy/numpy/tree/v{names['numpy']}"),
        ("SciPy", names["scipy"], f"https://github.com/scipy/scipy/tree/v{names['scipy']}"),
        ("Shapely", names["shapely"], f"https://github.com/shapely/shapely/tree/{names['shapely']}"),
        ("GEOS", geos, f"https://download.osgeo.org/geos/geos-{geos}.tar.bz2"),
        ("XlsxWriter", names["XlsxWriter"], "https://github.com/jmcnamara/XlsxWriter"),
        (
            "PyInstaller",
            names["PyInstaller"],
            f"https://github.com/pyinstaller/pyinstaller/tree/v{names['PyInstaller']}",
        ),
    ]
    width = max(len(f"{name} {number}") for name, number, _ in rows) + 3
    qt = qVersion()
    return COMPONENTS.format(
        table="\n".join(f"{f'{name} {number}':<{width}}{link}" for name, number, link in rows),
        qt=qt,
        series=".".join(qt.split(".")[:2]),
        pyside=version("PySide6-Essentials"),
    )


def main():
    app = QGuiApplication([])
    build = Path("build")
    build.mkdir(exist_ok=True)
    icon = QIcon("spd_dc/icon.svg").pixmap(256, 256).toImage()
    if not icon.save(str(build / "calculator.ico")):
        raise RuntimeError("Unable to render app icon")
    del app

    notices = build / "notices"
    notices.mkdir(exist_ok=True)
    (notices / "Components.txt").write_text(components(), encoding="ascii", newline="\r\n")
    copyfile(Path(sys.base_prefix) / "LICENSE.txt", notices / "Python.txt")
    for name in [
        "numpy",
        "scipy",
        "shapely",
        "XlsxWriter",
        "PySide6-Essentials",
        "shiboken6",
        "PyInstaller",
    ]:
        dist = distribution(name)
        for item in dist.files:
            if not item.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")):
                continue
            if ".." in item.parts or "Commercial" in item.name:
                continue
            dest = notices / str(item)
            dest.parent.mkdir(parents=True, exist_ok=True)
            copyfile(dist.locate_file(item), dest)


if __name__ == "__main__":
    main()
