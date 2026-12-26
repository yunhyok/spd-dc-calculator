"""Elapsed and remaining time as the status bar shows them."""

from datetime import datetime

import pytest

from spd_dc.progress import Pace, about, arrival, clock


def test_durations():
    assert [clock(s) for s in (-3, 0, 7.9, 754, 3723, 360000)] == [
        "0:00",
        "0:00",
        "0:07",
        "12:34",
        "1:02:03",
        "100:00:00",
    ]
    assert [about(s) for s in (0, 4.9, 5, 12, 57.4, 57.5, 61, 594, 595, 3570, 3600, 5430, 90000)] == [
        "5초 이내",
        "5초 이내",
        "약 5초",
        "약 10초",
        "약 55초",
        "약 1분",
        "약 1분",
        "약 9분 50초",
        "약 10분",
        "약 1시간",
        "약 1시간",
        "약 1시간 30분",
        "약 25시간",
    ]
    now = datetime(2026, 3, 1, 23, 58, 30)
    assert arrival(60, now) == "23:59"
    assert arrival(120, now) == "03-02 00:00"
    assert len(arrival(30)) in (5, 11)


def test_remaining_time_follows_the_pace():
    moment = [50.0]
    pace = Pace(lambda: moment[0])

    def after(seconds, part):
        moment[0] += seconds
        pace.update(part)
        return pace.remaining()

    assert pace.remaining() is None and pace.elapsed() == 0
    # Too early to tell.
    assert after(2, 0.02) is None
    assert after(8, 0.1) == pytest.approx(90)
    assert pace.elapsed() == 10
    # A steady pace of one hundredth a second.
    for second in range(11, 61):
        assert after(1, second / 100) == pytest.approx(100 - second, rel=1e-9)
    # The work slows to a tenth: the estimate lies between that of the whole run and of the last half minute.
    for _ in range(30):
        left = after(1, pace.part + 0.001)
    assert pace.part == pytest.approx(0.63)
    assert 0.37 * 90 / 0.63 < left < 0.37 / 0.001
    # Repeated or lower values do not restart the clock.
    assert after(0, 0.2) == pytest.approx(left)
    assert pace.part == pytest.approx(0.63)
    assert after(29, 0.63) is not None
    assert after(1, 0.62) is None and pace.paused()
    moment[0] += 3600
    assert pace.remaining() is None
    assert after(1, 0.72) is not None and not pace.paused()
    assert after(1, 1.0) == 0.0 and after(1, 0.5) == 0.0


def test_no_estimate_from_a_first_sliver():
    moment = [0.0]
    pace = Pace(lambda: moment[0])
    moment[0] = 10
    pace.update(0.001)
    assert pace.remaining() is None
    moment[0] = 20
    pace.update(0.002)
    assert pace.remaining() == pytest.approx(0.998 / 0.0001, rel=0.01)
