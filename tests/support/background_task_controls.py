"""Deterministic controls for tests that exercise real Qt worker threads.

The events synchronize test and worker threads without timing-dependent sleeps.  GUI
waiting uses a bounded Qt event loop so timers and queued callbacks remain responsive;
only non-GUI callers use blocking ``Event``/``QThread.wait()`` waits.
"""

from __future__ import annotations

import math
import time
from threading import Event

from PySide6.QtCore import QCoreApplication, QEventLoop, QThread, QTimer


class BlockingTaskControls:
    """A callable that blocks until released and reports its thread lifecycle."""

    def __init__(self, *, exit_release: Event | None = None):
        self.started = Event()
        self.release = Event()
        # A second gate keeps the callable alive after ``release`` so tests can
        # observe the real QThread exit separately from the work callable.
        self.exit_release = exit_release
        self.finished = Event()
        self.error: BaseException | None = None

    def __call__(self):
        self.started.set()
        try:
            self.release.wait()
            if self.exit_release is not None:
                self.exit_release.wait()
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

    def __init__(self, controls: BlockingTaskControls, parent=None):
        super().__init__(parent)
        self.controls = controls

    def run(self) -> None:
        self.controls()


def _is_gui_thread() -> bool:
    app = QCoreApplication.instance()
    return app is not None and QThread.currentThread() is app.thread()


def wait_for_thread_start(
    thread: QThread, controls: BlockingTaskControls, *, timeout_ms: int = 3000
) -> bool:
    """Wait until worker code has started and confirm its QThread is running.

    GUI callers pump events while waiting; non-GUI callers wait on the Event.
    Neither path starts a second worker or treats a timeout as successful startup.
    """
    if _is_gui_thread():
        return pump_until(
            lambda: controls.started.is_set() and thread.isRunning(),
            timeout_ms=timeout_ms,
        )
    return controls.wait_started(timeout_ms) and thread.isRunning()


def wait_for_thread_exit(
    thread: QThread,
    controls: BlockingTaskControls | None = None,
    *,
    timeout_ms: int = 3000,
) -> bool:
    """Wait for the worker callable and QThread to exit within one budget.

    GUI callers keep processing timers and queued signals throughout the wait.
    Non-GUI callers may block on the Event and QThread, using the same deadline
    for both stages. A timeout never deletes or force-stops the thread.
    """
    timeout_ms = max(0, timeout_ms)
    deadline = time.monotonic() + timeout_ms / 1000
    if _is_gui_thread():
        return pump_until(
            lambda: (
                (controls is None or controls.finished.is_set())
                and not thread.isRunning()
            ),
            timeout_ms=timeout_ms,
        )
    work_finished = controls is None or controls.finished.is_set()
    if not work_finished:
        remaining_ms = max(0, math.ceil((deadline - time.monotonic()) * 1000))
        if not controls.wait_finished(remaining_ms):
            return False
    remaining_ms = max(0, math.ceil((deadline - time.monotonic()) * 1000))
    return thread.wait(remaining_ms)


def release_and_wait(
    thread: QThread,
    controls: BlockingTaskControls,
    *,
    timeout_ms: int = 3000,
) -> bool:
    """Release a blocked worker and wait for both its callable and QThread to exit."""
    controls.unblock()
    return wait_for_thread_exit(thread, controls, timeout_ms=timeout_ms)


def pump_until(predicate, *, timeout_ms: int = 3000) -> bool:
    """Pump the GUI event loop until a condition holds, without a fixed sleep.

    This must be called from the Qt GUI thread.  The polling and timeout timers are
    event-driven, so the loop remains responsive to timers and queued callbacks.
    """
    app = QCoreApplication.instance()
    if app is None:
        raise RuntimeError("pump_until() requires a QCoreApplication")
    if QThread.currentThread() is not app.thread():
        raise RuntimeError("pump_until() must be called from the Qt GUI thread")
    if predicate():
        return True

    loop = QEventLoop()
    poll_timer = QTimer()
    timeout_timer = QTimer()
    poll_timer.setInterval(1)
    timeout_timer.setSingleShot(True)

    def evaluate() -> None:
        if predicate():
            loop.quit()

    poll_timer.timeout.connect(evaluate)
    timeout_timer.timeout.connect(loop.quit)
    poll_timer.start()
    timeout_timer.start(max(0, timeout_ms))
    try:
        loop.exec()
    finally:
        poll_timer.stop()
        timeout_timer.stop()
    return predicate()


class GuiHeartbeat:
    """Observe GUI timers while a background task is deliberately blocked."""

    def __init__(self, interval_ms: int = 5):
        if interval_ms <= 0:
            raise ValueError("interval_ms must be positive")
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

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.stop()


__all__ = [
    "BlockingTaskControls",
    "ControlledQThread",
    "GuiHeartbeat",
    "pump_until",
    "release_and_wait",
    "wait_for_thread_exit",
    "wait_for_thread_start",
]
