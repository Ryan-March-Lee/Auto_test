from time import monotonic

from PySide6.QtCore import QObject, QPointF, Qt
from PySide6.QtQuick import QQuickItem
from PySide6.QtTest import QTest


def stage_buttons(rail):
    row = rail.rootObject().findChild(QQuickItem, "stageButtons")
    return [item for item in row.childItems() if item.objectName().startswith("stage_")]


def stage_button(rail, key):
    return next(item for item in stage_buttons(rail) if item.objectName() == f"stage_{key}")


def click_stage(rail, key):
    button = stage_button(rail, key)
    center = button.mapToScene(QPointF(button.width() / 2, button.height() / 2))
    QTest.mouseClick(rail, Qt.MouseButton.LeftButton, pos=center.toPoint())


def wait_for_quick(predicate, timeout_ms=1500):
    deadline = monotonic() + timeout_ms / 1000
    while not predicate():
        if monotonic() >= deadline:
            return False
        QTest.qWait(10)
    return True


def pulse_running(rail):
    return rail.rootObject().findChild(QObject, "stagePulse").property("running")


def completion_running(rail, key):
    button = stage_button(rail, key)
    return button.property("completionRunning")
