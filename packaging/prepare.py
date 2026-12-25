"""Generate Windows resources and collect notices from the installed runtime wheels."""

import platform
import sys
from importlib.metadata import PackageNotFoundError, distribution, version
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

# The Python packages of GPU factorization, where the build environment has them (extra: bundle).
GPU = (
    ("nvmath-python", "https://github.com/NVIDIA/nvmath-python"),
    ("cuda-bindings", "https://github.com/NVIDIA/cuda-python"),
    ("cuda-core", "https://github.com/NVIDIA/cuda-python"),
    ("cuda-pathfinder", "https://github.com/NVIDIA/cuda-python"),
)
NVIDIA = """
nvmath-python and the CUDA Python packages above are distributed under the
Apache License 2.0. Copyright NVIDIA Corporation and affiliates.

GPU factorization loads NVIDIA cuDSS, cuBLAS and CUDA NVRTC. These libraries
are NOT part of this installer and are not distributed with the application.
When the user asks for it, the application downloads the wheels that NVIDIA
publishes on PyPI to the user's computer, verifies them against fixed SHA-256
hashes and unpacks the libraries into the user's profile, with the license
texts that the wheels carry. Their use is subject to NVIDIA's license terms:
the NVIDIA CUDA Toolkit End User License Agreement (cuBLAS, NVRTC) and the
License Agreement for NVIDIA Math Libraries Software Development Kits (cuDSS).
"""


def bundled():
    """The GPU packages that this build carries, as (name, version, link) rows."""
    rows = []
    for name, link in GPU:
        try:
            rows.append((name, version(name), link))
        except PackageNotFoundError:
            pass
    return rows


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
    gpu = bundled()
    rows += gpu
    width = max(len(f"{name} {number}") for name, number, _ in rows) + 3
    qt = qVersion()
    return COMPONENTS.format(
        table="\n".join(f"{f'{name} {number}':<{width}}{link}" for name, number, link in rows),
        qt=qt,
        series=".".join(qt.split(".")[:2]),
        pyside=version("PySide6-Essentials"),
    ) + (NVIDIA if gpu else "")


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
        *(name for name, _, _ in bundled()),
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
