from PySide6.QtCore import QPointF, Qt
from PySide6.QtQuick import QQuickItem, QQuickWindow
from PySide6.QtTest import QTest


def quick_control(host, name):
    root = host.contentItem() if isinstance(host, QQuickWindow) else host.rootObject()
    items = [root]
    while items:
        item = items.pop()
        if item.objectName() == name:
            return item
        items.extend(item.childItems())
    item = root.findChild(QQuickItem, name)
    assert item is not None, name
    return item


def click_quick_control(host, name):
    item = quick_control(host, name)
    center = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
    QTest.mouseClick(host, Qt.MouseButton.LeftButton, pos=center.toPoint())
