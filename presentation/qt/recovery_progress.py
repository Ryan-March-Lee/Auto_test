"""主功放页面共用的非阻塞恢复进度窗。"""

from pathlib import Path

from PySide6.QtCore import QObject, Property, Signal, Slot

from app.events import RecoveryProgressEvent

from .measurement_state import MeasurementKind, MeasurementStatus
from .quick.application_window import load_application_window
from .quick.theme import quick_theme


_PHASE_TEXT = {
    "reconnecting": "正在重新连接电源",
    "scanning": "正在搜索电源地址",
    "verifying": "正在复核恢复结果",
    "failed": "电源恢复失败",
    "stopping": "正在停止测量",
}
class RecoveryProgressWindow(QObject):
    changed = Signal()

    def __init__(self, owner, *, parent_window, request_stop):
        super().__init__(owner)
        self._parent_window = parent_window
        self._request_stop = request_stop
        self._engine = None
        self._window = None
        self._event = None
        self._stopping = False

    @Property(str, notify=changed)
    def phaseText(self):
        if self._stopping:
            return _PHASE_TEXT["stopping"]
        if self._event and self._event.device_kind == "spectrum_analyzer":
            if self._event.phase == "reconnecting":
                return "正在重新连接频谱仪"
            if self._event.phase == "failed":
                return "频谱仪故障后未能恢复测量"
        return _PHASE_TEXT[self._event.phase] if self._event else ""

    supply = Property(str, lambda self: self._event.supply_id if self._event else "", notify=changed)
    @Property(str, notify=changed)
    def message(self):
        if self._event is None:
            return ""
        return self._event.message

    total = Property(int, lambda self: max(0, self._event.total) if self._event else 0, notify=changed)
    done = Property(int, lambda self: max(0, min(self.total, self._event.done)) if self._event else 0,
                    notify=changed)
    stopping = Property(bool, lambda self: self._stopping, notify=changed)

    def receive(self, event: RecoveryProgressEvent, state) -> None:
        if state.kind is not MeasurementKind.AMPLIFIER:
            return
        status = state.status
        if status not in (MeasurementStatus.RUNNING, MeasurementStatus.STOPPING):
            return
        if event.phase == "recovered":
            self.clear()
            return
        if event.phase not in _PHASE_TEXT:
            return
        self._event = event
        self._stopping = status is MeasurementStatus.STOPPING or event.phase == "stopping"
        self.changed.emit()
        if self._window is None:
            self._engine, self._window = load_application_window(
                {"recovery": self, "theme": quick_theme()},
                source=Path(__file__).with_name("quick") / "RecoveryProgressWindow.qml",
                fit_to_screen=False,
            )
            self._engine.setParent(self)
        if not self._window.isVisible():
            parent = self._parent_window()
            self._window.setTransientParent(parent)
            screen = parent.screen() if parent is not None else self._window.screen()
            if screen is not None:
                center = screen.availableGeometry().center()
                self._window.setPosition(center.x() - self._window.width() // 2,
                                         center.y() - self._window.height() // 2)
            self._window.show()

    def sync_state(self, state) -> None:
        if self._event is None:
            return
        if state.kind is not MeasurementKind.AMPLIFIER or state.status not in {
            MeasurementStatus.RUNNING, MeasurementStatus.STOPPING,
        }:
            self.clear()
        elif state.status is MeasurementStatus.STOPPING and not self._stopping:
            self._stopping = True
            self.changed.emit()

    def clear(self) -> None:
        if self._event is None:
            return
        if self._window is not None:
            self._window.hide()
        self._event = None
        self._stopping = False
        self.changed.emit()

    def close(self) -> None:
        self.clear()
        if self._engine is not None:
            self._engine.deleteLater()
            self._engine = self._window = None

    @Slot()
    def stop(self) -> None:
        if self._event is not None and not self._stopping:
            self._request_stop()


__all__ = ["RecoveryProgressWindow"]
