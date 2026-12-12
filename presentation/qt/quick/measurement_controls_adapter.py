"""Qt Quick measurement action adapter shared by the Quick and Widgets front ends."""

from PySide6.QtCore import QObject, Property, Signal, Slot

from application.dto import MeasurementStatus


_STATUS_TEXT = {
    MeasurementStatus.IDLE: "等待测量",
    MeasurementStatus.PREPARING: "正在准备测量",
    MeasurementStatus.RUNNING: "测量进行中",
    MeasurementStatus.WAITING_FOR_CONTINUE: "等待确认路径 2 接线",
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
        self._labels = {"start": "开始测试", "stop": "停止测量", "load": "加载数据", "diagram": "查看连接图", **labels}

    @Property(str, constant=True)
    def startText(self): return self._labels["start"]

    @Property(str, constant=True)
    def stopText(self): return self._labels["stop"]

    @Property(str, constant=True)
    def loadText(self): return self._labels["load"]

    @Property(str, constant=True)
    def diagramText(self): return self._labels["diagram"]

    def publish(self, *, start, stop, load, status, confirming=False):
        text = "等待确认路径 1 接线" if confirming else _STATUS_TEXT.get(status, "等待测量")
        state = (start, stop, load, text)
        if state != self._state:
            self._state = state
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
