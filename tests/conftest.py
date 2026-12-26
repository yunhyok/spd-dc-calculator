"""What every test starts from: a folder of its own for the user, and a GPU that was looked for.

No test reads or writes the settings of the person who runs it, downloads anything, or starts a
check of a real GPU by the way. A test that is about the check asks for it itself. The system is
one that the libraries of NVIDIA are not fetched for, whatever the tests run on, and a window
that waits for an answer fails the test instead of holding it for ever.
"""

import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

import spd_dc.gpu as gpu
import spd_dc.runtime as runtime

NONE = gpu.Verdict(False, "시험 환경에는 GPU가 없습니다.", gpu.ABSENT)
# What waits for an answer of the user. A test that is about one answers it itself.
MODAL = (
    (QDialog, ("exec",)),
    (QMessageBox, ("exec", "about", "critical", "information", "question", "warning")),
    (QFileDialog, ("getExistingDirectory", "getOpenFileName", "getSaveFileName")),
)


@pytest.fixture
def ascii_path(tmp_path):
    # Pytest includes the Windows account name in tmp_path, even for the ASCII control case.
    if str(tmp_path).isascii():
        yield tmp_path
        return
    for root in (gettempdir(), os.getcwd()):
        if root.isascii():
            with TemporaryDirectory(dir=root) as folder:
                yield Path(folder)
            return
    pytest.skip("The ASCII control case needs an ASCII temporary or checkout path")


@pytest.fixture(autouse=True)
def apart(tmp_path, monkeypatch):
    monkeypatch.setenv("SPD_DC_HOME", str(tmp_path / "user"))
    monkeypatch.setattr(runtime, "PAUSE", 0.0)
    monkeypatch.setattr(runtime, "_supported", False)
    monkeypatch.setattr(gpu, "_refused", False)
    assert runtime.SYSTEM == sys.platform
    monkeypatch.setattr(runtime, "SYSTEM", "none")
    unanswered = []

    def refuse(name):
        def asked(*args, **more):
            unanswered.append(name)
            raise AssertionError(f"{name} would wait for an answer that no test gives")

        return asked

    for owner, names in MODAL:
        for name in names:
            monkeypatch.setattr(owner, name, refuse(f"{owner.__name__}.{name}"))
    held = list(runtime._held)
    # A check of the GPU in this process sets the threads of OpenMP for the libraries it loads.
    threads = os.environ.get("OMP_NUM_THREADS")
    gpu.settle(NONE)
    yield
    assert not unanswered
    gpu.settle(None)
    runtime._held[:] = held
    if threads is None:
        os.environ.pop("OMP_NUM_THREADS", None)
    else:
        os.environ["OMP_NUM_THREADS"] = threads
