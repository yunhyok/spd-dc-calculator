"""Per-user application settings and the selections for the last drawing."""

import json
import os
import sys
import time
from pathlib import Path

from .resources import Performance

FILE = "settings.json"


def home():
    """The folder of this user that holds the settings and the GPU libraries."""
    chosen = os.environ.get("SPD_DC_HOME")
    if chosen:
        # In full, also where it was named from the current folder: Windows takes a folder of
        # libraries only by its full path, and the letters of that path are what is looked at.
        return Path(os.path.abspath(chosen))
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "SPD DC Calculator"
    base = os.environ.get("XDG_DATA_HOME")
    return (Path(base) if base else Path.home() / ".local" / "share") / "spd-dc-calculator"


def read():
    """Everything that was written, as a dictionary. It is empty where nothing can be read."""
    try:
        values = json.loads((home() / FILE).read_text(encoding="utf8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return values if isinstance(values, dict) else {}


def write(**values):
    """Add values to what is kept. Returns whether they are on the disk."""
    kept = {**read(), **values}
    target = home() / FILE
    spare = target.with_name(f"{FILE}.{os.getpid()}.new")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        spare.write_text(json.dumps(kept, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
        # A reader on Windows can briefly prevent replacing the old file.
        for delay in (0, 0.01, 0.03, 0.06):
            if delay:
                time.sleep(delay)
            try:
                spare.replace(target)
                return True
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33):
                    raise
    except (OSError, ValueError, RecursionError):
        return False
    return False


def load():
    """The performance settings of the last run, or the defaults."""
    kept = read()
    try:
        workers = kept.get("workers", 0)
        if isinstance(workers, bool) or not isinstance(workers, int):
            workers = 0
        return Performance(workers=workers, gpu=kept.get("gpu") is not False)
    except ValueError:
        return Performance()


def save(performance, **conditions):
    return write(workers=performance.workers, gpu=performance.gpu, **conditions)
