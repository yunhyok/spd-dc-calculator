"""What every test starts from: a folder of its own for the user, and a GPU that was looked for.

No test reads or writes the settings of the person who runs it, downloads anything, or starts a
check of a real GPU by the way. A test that is about the check asks for it itself.
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest

import spd_dc.gpu as gpu
import spd_dc.runtime as runtime

NONE = gpu.Verdict(False, "시험 환경에는 GPU가 없습니다.", gpu.ABSENT)


@pytest.fixture(autouse=True)
def apart(tmp_path, monkeypatch):
    monkeypatch.setenv("SPD_DC_HOME", str(tmp_path / "user"))
    monkeypatch.setattr(runtime, "PAUSE", 0.0)
    held = list(runtime._held)
    # A check of the GPU in this process sets the threads of OpenMP for the libraries it loads.
    threads = os.environ.get("OMP_NUM_THREADS")
    gpu.settle(NONE)
    yield
    gpu.settle(None)
    runtime._held[:] = held
    if threads is None:
        os.environ.pop("OMP_NUM_THREADS", None)
    else:
        os.environ["OMP_NUM_THREADS"] = threads
