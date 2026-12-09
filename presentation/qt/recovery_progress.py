"""主功放页面共用的非阻塞恢复进度窗。"""

import weakref
from pathlib import Path

import shiboken6
from PySide6.QtCore import QObject, Property, Signal, Slot

from application.dto.measurement_events import RecoveryProgressEvent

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


class RecoveryProgressAdapter(QObject):
    """QML 只消费进度快照和停止请求，不持有恢复窗或页面。"""

    changed = Signal()

    def __init__(self, recovery, parent=None):
        super().__init__(parent)
        self._recovery = weakref.ref(recovery)
        self._run_id = None

    @property
    def recovery(self):
        target = self._recovery()
        return target if target is not None and not target._closed else None

    @property
    def run_id(self):
        return self._run_id

    def accept(self, run_id):
        self._run_id = run_id

    def _value(self, name, default):
        recovery = self.recovery
        return getattr(recovery, name) if recovery is not None else default

    phaseText = Property(str, lambda self: self._value("phaseText", ""), notify=changed)
    supply = Property(str, lambda self: self._value("supply", ""), notify=changed)
    message = Property(str, lambda self: self._value("message", ""), notify=changed)
    total = Property(int, lambda self: self._value("total", 0), notify=changed)
    done = Property(int, lambda self: self._value("done", 0), notify=changed)
    attempt = Property(int, lambda self: self._value("attempt", 0), notify=changed)
    stopping = Property(bool, lambda self: self._value("stopping", False), notify=changed)

    @Slot()
    def stop(self):
        recovery = self.recovery
        if recovery is not None:
            recovery.stop()


class RecoveryProgressWindow(QObject):
    changed = Signal()

    def __init__(self, owner, *, parent_window, request_stop, run_id_provider):
        super().__init__(owner)
        if not callable(run_id_provider):
            raise TypeError("run_id_provider 必须可调用")
        self._parent_window = parent_window
        self._request_stop = request_stop
        self._run_id_provider = run_id_provider
        self._engine = None
        self._window = None
        self._event = None
        self._stopping = False
        self._closed = False
        self._adapter = None

    @property
    def window(self):
        """当前根窗口只留弱引用；引擎销毁后不再返回失效的包装对象。"""
        target = self._window
        window = target() if target is not None else None
        if window is None and self._engine is not None and shiboken6.isValid(self._engine):
            # QQmlApplicationEngine 不保留根对象的 Python 包装器；仅当 C++ 根对象
            # 仍存活时按需取回包装器，绝不因此强引用根对象。
            roots = self._engine.rootObjects()
            if len(roots) == 1 and shiboken6.isValid(roots[0]):
                window = roots[0]
                self._window = weakref.ref(window)
        return window if window is not None and shiboken6.isValid(window) else None

    @property
    def engine(self):
        return self._engine

    @property
    def closed(self):
        return self._closed

    def _parent(self):
        if not callable(self._parent_window):
            return None
        parent = self._parent_window()
        return parent if parent is not None and shiboken6.isValid(parent) else None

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
        return self._event.message if self._event else ""

    total = Property(int, lambda self: max(0, self._event.total) if self._event else 0, notify=changed)
    done = Property(int, lambda self: max(0, min(self.total, self._event.done)) if self._event else 0,
                    notify=changed)
    stopping = Property(bool, lambda self: self._stopping, notify=changed)

    @Property(int, notify=changed)
    def attempt(self):
        return max(0, getattr(self._event, "attempt", 0)) if self._event else 0

    def receive(self, event: RecoveryProgressEvent, state) -> None:
        if self._closed or state.kind is not MeasurementKind.AMPLIFIER:
            return
        status = state.status
        if status not in (MeasurementStatus.RUNNING, MeasurementStatus.STOPPING):
            return
        # controller 负责 worker 绑定身份过滤；恢复窗再校验当前活动 run，
        # 防止已排队的旧事件（包括 recovered）改写新运行的快照。
        active_run_id = self._run_id_provider()
        if active_run_id is None or event.run_id != active_run_id:
            return
        if event.phase == "recovered":
            self.clear()
            return
        if event.phase not in _PHASE_TEXT:
            return
        self._event = event
        self._stopping = status is MeasurementStatus.STOPPING or event.phase == "stopping"
        if self._adapter is None:
            adapter = RecoveryProgressAdapter(self)
            adapter.accept(event.run_id)
            engine = None
            try:
                engine, window = load_application_window(
                    {"recovery": adapter, "theme": quick_theme()},
                    source=Path(__file__).with_name("quick") / "RecoveryProgressWindow.qml",
                    fit_to_screen=False,
                )
                engine.setParent(self)
                self._window = weakref.ref(window)
            except (OSError, ValueError, RuntimeError, TypeError):
                self._engine = self._window = self._adapter = None
                if engine is not None:
                    engine.deleteLater()
                raise
            self._engine = engine
            self._adapter = adapter
        else:
            adapter = self._adapter
            adapter.accept(event.run_id)
        self.changed.emit()
        adapter.changed.emit()
        window = self.window
        if window is None:
            return
        if not window.isVisible():
            parent = self._parent()
            window.setTransientParent(parent)
            screen = parent.screen() if parent is not None else window.screen()
            if screen is not None:
                center = screen.availableGeometry().center()
                window.setPosition(center.x() - window.width() // 2,
                                   center.y() - window.height() // 2)
            window.show()

    def sync_state(self, state) -> None:
        if self._closed or self._event is None:
            return
        if state.kind is not MeasurementKind.AMPLIFIER or state.status not in {
            MeasurementStatus.RUNNING, MeasurementStatus.STOPPING,
        }:
            self.clear()
        elif state.status is MeasurementStatus.STOPPING and not self._stopping:
            self._stopping = True
            self.changed.emit()
            if self._adapter is not None:
                self._adapter.changed.emit()

    def clear(self) -> None:
        """重置并隐藏进度，保留引擎与根窗口供下次恢复复用。"""
        if self._closed:
            return
        window = self.window
        if window is not None:
            window.hide()
        self._event = None
        self._stopping = False
        self.changed.emit()
        if self._adapter is not None:
            self._adapter.accept(None)
            self._adapter.changed.emit()

    def close(self) -> None:
        """不可逆终态；只销毁引擎，恢复对象仍由所属页面管理。"""
        if self._closed:
            return
        self.clear()
        self._closed = True
        self._event = None
        self._stopping = False
        window = self.window
        if window is not None:
            window.hide()
        engine, self._engine = self._engine, None
        self._window = None
        self._adapter = None
        if engine is not None:
            engine.deleteLater()

    @Slot()
    def stop(self) -> None:
        if not self._closed and self._event is not None and not self._stopping:
            self._request_stop()


__all__ = ["RecoveryProgressAdapter", "RecoveryProgressWindow"]
