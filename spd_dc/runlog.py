"""Write each operation to one per-user file, without relying on the Qt event loop."""

import os
import threading
import time
from datetime import datetime
from uuid import uuid4

from . import __version__, preferences, resources

HEARTBEAT = 10.0


def folder():
    return preferences.home() / "logs"


class RunLog:
    """The parent process owns the stream, including when several NETs run in parallel."""

    def __init__(self, title):
        self.title = title
        kind = title.partition(" ")[0]
        if kind not in ("도면", "DCR", "Excel", "GPU"):
            kind = "작업"
        self.path = folder() / f"{datetime.now():%Y%m%d-%H%M%S-%f}-{kind}-{uuid4().hex[:6]}.log"
        self.stream = self.monitor = None
        self.error = ""
        self.lock = threading.Lock()
        self.done = threading.Event()

    def __enter__(self):
        self.began = self.last = time.monotonic()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.stream = self.path.open("x", encoding="utf-8-sig", errors="backslashreplace")
        except (OSError, ValueError) as exc:
            self.error = str(exc)
            return self
        self(f"시작 · {self.title} · SPD DC Calculator {__version__} · PID {os.getpid()}")
        thread = threading.Thread(target=self._watch, daemon=True)
        try:
            thread.start()
        except RuntimeError:
            self("주기적 상태 기록 스레드를 시작할 수 없습니다.")
        else:
            self.monitor = thread
        return self

    def _watch(self):
        # Long native mesh/solver calls may produce no progress callback.
        while not self.done.wait(HEARTBEAT):
            self(None)

    def __call__(self, message):
        with self.lock:
            if self.stream is None or self.error:
                return
            now = time.monotonic()
            if message is None:
                message = f"진행 확인 · 마지막 기록 후 {now - self.last:.1f}초"
                free = resources.memory()[1]
                if free:
                    message += f" · 여유 RAM {free / resources.GIB:.1f} GiB"
            else:
                self.last = now
            # Keep embedded control characters in drawing names from forging another record.
            text = " ".join(message.splitlines())
            stamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
            try:
                self.stream.write(f"{stamp}  +{now - self.began:.3f}s  {text}\n")
                self.stream.flush()
            except (OSError, ValueError) as exc:
                self.error = str(exc)

    def __exit__(self, *_):
        self.done.set()
        if self.monitor:
            self.monitor.join()
        with self.lock:
            if self.stream is not None:
                try:
                    self.stream.close()
                except OSError as exc:
                    self.error = str(exc)
                self.stream = None
