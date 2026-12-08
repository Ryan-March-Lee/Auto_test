"""Deterministic controls for tests that exercise real Qt worker threads.

The events synchronize test and worker threads without timing-dependent sleeps.  The
bounded event pump is only a fallback for GUI callbacks; thread completion is always
confirmed with the explicit ``finished`` event or ``QThread.wait()``.
"""

from __future__ import annotations

from threading import Event

from PySide6.QtCore import QCoreApplication, QElapsedTimer, QEventLoop, QThread, QTimer


class BlockingTaskControls:
    """A callable that blocks until released and reports its thread lifecycle."""

    def __init__(self):
        self.started = Event()
        self.release = Event()
        self.finished = Event()
        self.error: BaseException | None = None

    def __call__(self):
        self.started.set()
        try:
            self.release.wait()
        except BaseException as error:  # propagated by the test, never by the worker
            self.error = error
            raise
        finally:
            self.finished.set()

    def wait_started(self, timeout_ms: int = 3000) -> bool:
        return self.started.wait(timeout_ms / 1000)

    def wait_finished(self, timeout_ms: int = 3000) -> bool:
        return self.finished.wait(timeout_ms / 1000)

    def unblock(self) -> None:
        self.release.set()


class ControlledQThread(QThread):
    """Real QThread whose work remains blocked until the test releases it."""

    def __init__(self, controls: BlockingTaskControls):
        super().__init__()
        self.controls = controls

    def run(self) -> None:
        self.controls()


def pump_until(predicate, *, timeout_ms: int = 3000) -> bool:
    """Pump the GUI event loop until a condition holds, without a fixed sleep."""
    timer = QElapsedTimer()
    timer.start()
    while not predicate():
        if timer.elapsed() >= timeout_ms:
            return False
        QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 10)
        QThread.msleep(1)
    return True


class GuiHeartbeat:
    """Observe GUI timers while a background task is deliberately blocked."""

    def __init__(self, interval_ms: int = 5):
        self._timer = QTimer()
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._tick)
        self.ticks = 0

    def _tick(self) -> None:
        self.ticks += 1

    def start(self) -> None:
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def wait_for_tick(self, previous: int, *, timeout_ms: int = 3000) -> bool:
        return pump_until(lambda: self.ticks > previous, timeout_ms=timeout_ms)


__all__ = [
    "BlockingTaskControls",
    "ControlledQThread",
    "GuiHeartbeat",
    "pump_until",
]
