"""Generate Windows resources and collect notices from the installed runtime wheels."""

import sys
from importlib.metadata import distribution
from pathlib import Path
from shutil import copyfile

from PySide6.QtGui import QGuiApplication, QIcon

app = QGuiApplication([])
build = Path("build")
build.mkdir(exist_ok=True)
icon = QIcon("spd_dc/icon.svg").pixmap(256, 256).toImage()
if not icon.save(str(build / "calculator.ico")):
    raise RuntimeError("Unable to render app icon")

notices = build / "notices"
notices.mkdir(exist_ok=True)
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
