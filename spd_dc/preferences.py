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


PAUSES = (0, 0.01, 0.03, 0.06)  # seconds before each attempt at a file that Windows holds back


def _kept():
    """What the file holds. Nothing where there is none or it makes no sense, None if it cannot be read."""
    try:
        values = json.loads((home() / FILE).read_text(encoding="utf8"))
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    except (ValueError, RecursionError):
        return {}
    return values if isinstance(values, dict) else {}


def _waited():
    """What the file holds, asked again while another program on Windows briefly prevents reading it."""
    for delay in PAUSES:
        if delay:
            time.sleep(delay)
        kept = _kept()
        if kept is not None:
            return kept
    return None


def read():
    """Everything that was written, as a dictionary. It is empty where nothing can be read."""
    # A window that started from nothing would write its defaults over what was kept when it closes.
    return _waited() or {}


def write(**values):
    """Add values to what is kept. Returns whether they are on the disk."""
    target = home() / FILE
    spare = target.with_name(f"{FILE}.{os.getpid()}.new")
    try:
        kept = _waited()
        if kept is None:
            # It is there and cannot be read. What it holds is not replaced by a part of it.
            return False
        kept.pop("width_um", None)  # Through 0.7.1 the fallback trace width was adjustable.
        target.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps({**kept, **values}, ensure_ascii=False, indent=2) + "\n"
        spare.write_text(text, encoding="utf8")
        for delay in PAUSES:
            if delay:
                time.sleep(delay)
            try:
                spare.replace(target)
                return True
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33):
                    raise
    except (OSError, ValueError, RecursionError):
        pass
    # What could not take the place of the file is not left beside it, one for each process.
    try:
        spare.unlink(missing_ok=True)
    except OSError:
        pass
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
