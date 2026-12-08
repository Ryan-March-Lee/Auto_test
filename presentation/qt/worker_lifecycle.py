"""Worker 信号绑定和引用清理协调器。"""

from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QObject, QThread, Qt


class _QtCallback(QObject):
    """Give queued worker callbacks a receiver on the controller's thread."""

    def __init__(self, callback: Callable[..., None]):
        super().__init__()
        self._callback = callback

    def dispatch(self, *args: Any) -> None:
        self._callback(*args)


class WorkerLifecycleCoordinator:
    """把 Qt worker 的连接细节从 controller 中隔离出来。"""

    def __init__(self, handlers: dict[str, Callable[..., Any]], thread_finished: Callable[[], Any]):
        self._handlers = handlers
        self._thread_finished = thread_finished
        self._slots: list[tuple[Any, Callable[..., Any]]] = []
        self._receivers: list[_QtCallback] = []
        self._binding: object | None = None
        self._thread_signal: Any = None

    @property
    def thread_signal(self) -> Any:
        return self._thread_signal

    def bind(self, worker: Any) -> None:
        self.disconnect()
        binding = self._binding = object()
        queued = isinstance(worker, QThread)
        signals = getattr(worker, "signals", None)
        for name, slot in self._handlers.items():
            signal = getattr(signals, name, None)
            if signal is not None:
                self._connect(signal, slot, binding, queued)
        signal = getattr(worker, "finished", None)
        worker_signal = getattr(signals, "finished", None)
        if signal is not None and signal is not worker_signal:
            self._connect(signal, self._thread_finished, binding, queued)
            self._thread_signal = signal

    def _connect(self, signal, handler, binding, queued: bool) -> None:
        def deliver(*args):
            # disconnect() does not retract calls already queued by Qt.
            if self._binding is binding:
                handler(*args)

        if queued:
            receiver = _QtCallback(deliver)
            slot = receiver.dispatch
            signal.connect(slot, Qt.ConnectionType.QueuedConnection)
            self._receivers.append(receiver)
        else:
            slot = deliver
            signal.connect(slot)
        self._slots.append((signal, slot))

    def disconnect(self) -> None:
        self._binding = None
        for signal, slot in self._slots:
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError, ValueError):
                pass
        self._slots.clear()
        self._receivers.clear()
        self._thread_signal = None


__all__ = ["WorkerLifecycleCoordinator"]
