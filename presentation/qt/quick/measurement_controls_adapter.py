"""Qt Quick measurement action adapter shared by the Quick and Widgets front ends."""

from PySide6.QtCore import QObject, Property, Signal, Slot

from application.dto import MeasurementStatus

from ..measurement_controls import (
    CONTINUE_BUTTON_TEXT,
    RESTART_BUTTON_TEXT,
    START_BUTTON_TEXT,
)


_STATUS_TEXT = {
    MeasurementStatus.IDLE: "等待测量",
    MeasurementStatus.PREPARING: "正在准备测量",
    MeasurementStatus.RUNNING: "测量进行中",
    MeasurementStatus.WAITING_FOR_CONTINUE: "等待确认路径 1 接线",
    MeasurementStatus.STOPPING: "正在停止测量",
    MeasurementStatus.CANCELLED: "测量已停止",
    MeasurementStatus.COMPLETED: "测量已完成",
    MeasurementStatus.FAILED: "测量失败",
    MeasurementStatus.EMERGENCY_STOPPED: "测量已急停",
}


class ControlAdapter(QObject):
    changed = Signal()
    action_requested = Signal(str)

    def __init__(self, parent, labels):
        super().__init__(parent)
        self._state = (True, False, True, _STATUS_TEXT[MeasurementStatus.IDLE])
        self._labels = {
            "start": START_BUTTON_TEXT,
            "stop": "停止测量",
            "load": "加载数据",
            "diagram": "查看连接图",
            "restart": RESTART_BUTTON_TEXT,
            **labels,
        }
        self._start_text = self._labels["start"]
        self._restart_text = RESTART_BUTTON_TEXT
        self._can_restart = False
        self._resume_session = None

    @Property(QObject, notify=changed)
    def resumeSession(self):
        return self._resume_session

    @resumeSession.setter
    def resumeSession(self, session):
        if session is not self._resume_session:
            self._resume_session = session
            self.changed.emit()

    @Property(str, notify=changed)
    def startText(self):
        return self._start_text

    @Property(str, constant=True)
    def stopText(self):
        return self._labels["stop"]

    @Property(str, constant=True)
    def loadText(self):
        return self._labels["load"]

    @Property(str, constant=True)
    def diagramText(self):
        return self._labels["diagram"]

    @Property(str, notify=changed)
    def restartText(self):
        return self._restart_text

    @Property(bool, notify=changed)
    def canRestart(self):
        return self._can_restart

    def set_resume_loaded(self, loaded: bool, *, can_restart: bool | None = None):
        """切换主按钮文案与重新开始可用性（不改存储、不触发测量）。"""
        self.set_labels(
            start_text=CONTINUE_BUTTON_TEXT if loaded else self._labels["start"],
            restart_text=RESTART_BUTTON_TEXT,
        )
        self._can_restart = bool(loaded) if can_restart is None else bool(can_restart)
        self.changed.emit()

    def set_labels(self, *, start_text=None, restart_text=None):
        changed = False
        if start_text is not None and start_text != self._start_text:
            self._start_text = str(start_text)
            changed = True
        if restart_text is not None and restart_text != self._restart_text:
            self._restart_text = str(restart_text)
            changed = True
        if changed:
            self.changed.emit()

    def publish(
        self,
        *,
        start,
        stop,
        load,
        status,
        confirming=False,
        start_text=None,
        restart_enabled=None,
        restart_text=None,
    ):
        text = "等待确认路径 1 接线" if confirming else _STATUS_TEXT.get(status, "等待测量")
        state = (start, stop, load, text)
        changed = state != self._state
        self._state = state
        if start_text is not None and start_text != self._start_text:
            self._start_text = str(start_text)
            changed = True
        if restart_text is not None and restart_text != self._restart_text:
            self._restart_text = str(restart_text)
            changed = True
        if restart_enabled is not None and bool(restart_enabled) != self._can_restart:
            self._can_restart = bool(restart_enabled)
            changed = True
        if changed:
            self.changed.emit()

    @Property(bool, notify=changed)
    def canStart(self):
        return self._state[0]

    @Property(bool, notify=changed)
    def canStop(self):
        return self._state[1]

    @Property(bool, notify=changed)
    def canLoad(self):
        return self._state[2]

    @Property(str, notify=changed)
    def statusText(self):
        return self._state[3]

    @Slot(str)
    def request(self, action):
        self.action_requested.emit(action)
