"""Elapsed and remaining time of a task that reports the part of its work that is done."""

import time
from collections import deque
from datetime import datetime, timedelta


def clock(seconds):
    """A duration as 0:07, 12:34 or 1:02:03."""
    hours, rest = divmod(int(max(seconds, 0)), 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def about(seconds):
    """Remaining time in words, no finer than it can be known."""
    if seconds < 5:
        return "5초 이내"
    if seconds < 57.5:
        return f"약 {5 * round(seconds / 5)}초"
    if seconds < 595:
        minutes, seconds = divmod(10 * round(seconds / 10), 60)
        return f"약 {minutes}분 {seconds}초" if seconds else f"약 {minutes}분"
    hours, minutes = divmod(round(seconds / 60), 60)
    if hours and minutes:
        return f"약 {hours}시간 {minutes}분"
    return f"약 {hours}시간" if hours else f"약 {minutes}분"


def arrival(seconds, now=None):
    """Clock time at which the task ends, with the date if that is another day."""
    now = now or datetime.now()
    end = now + timedelta(seconds=seconds)
    return end.strftime("%H:%M" if end.date() == now.date() else "%m-%d %H:%M")


class Pace:
    """Remaining time from the progress of the whole run and of its last half minute, in equal parts.

    Suspend the estimate when an indivisible operation outlasts the sampling window.
    """

    WINDOW = 30.0

    def __init__(self, now=time.monotonic):
        self.now = now
        self.began = now()
        self.advanced = self.began
        self.part = 0.0
        self.marks = deque([(self.began, 0.0)])

    def update(self, part):
        moment = self.now()
        if self.part < min(float(part), 1.0):
            self.part = min(float(part), 1.0)
            self.advanced = moment
        if moment - self.marks[-1][0] >= 1.0:
            self.marks.append((moment, self.part))
            while len(self.marks) > 2 and moment - self.marks[1][0] >= self.WINDOW:
                self.marks.popleft()

    def elapsed(self):
        return self.now() - self.began

    def paused(self):
        return 0 < self.part < 1 and self.now() - self.advanced >= self.WINDOW

    def remaining(self):
        """Seconds left, or None while too little is known."""
        moment = self.now()
        elapsed = moment - self.began
        if self.part >= 1.0:
            return 0.0
        if self.paused() or self.part <= 0.0 or elapsed < 3.0 or (self.part < 0.005 and elapsed < 15.0):
            return None
        overall = self.part / elapsed
        then, was = self.marks[0]
        recent = (self.part - was) / (moment - then) if moment - then >= 5.0 else overall
        return (1.0 - self.part) / (0.5 * (overall + recent))
