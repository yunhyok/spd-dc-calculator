"""The last complete record must be visible even if cleanup never runs."""

import subprocess
import sys

from spd_dc import runlog


def test_abrupt_exit_preserves_the_last_stage():
    script = """
import os
from spd_dc.runlog import RunLog
with RunLog("DCR") as log:
    log("[NET] 메시 시작")
    os._exit(23)
"""
    result = subprocess.run([sys.executable, "-c", script], timeout=30)
    assert result.returncode == 23
    (path,) = runlog.folder().glob("*.log")
    content = path.read_text(encoding="utf-8-sig")
    assert "[NET] 메시 시작" in content
    assert "작업 완료" not in content


def test_runs_are_separate_and_do_not_accept_multiline_net_names():
    with runlog.RunLog("first") as first:
        first("NET\r\n[forged] ok")
    before = first.path.read_bytes()
    with runlog.RunLog("second") as second:
        second("more")
    assert first.path != second.path and before == first.path.read_bytes()
    assert len(before.decode("utf-8-sig").splitlines()) == 2
