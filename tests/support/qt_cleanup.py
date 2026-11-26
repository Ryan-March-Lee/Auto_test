"""离屏 Qt 用例的控件销毁工具。

``close()`` 不保证销毁对象；这里在确认控件接受关闭后投递 ``DeferredDelete``。
持有线程的 fixture 必须先安全停机，不得强制销毁拒绝关闭的控件。
"""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEvent
from shiboken6 import isValid


def flush_deferred_deletes() -> None:
    """执行所有已排队的 ``DeferredDelete``，让 C++ 对象真正销毁。"""
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def destroy_widgets(*widgets) -> None:
    """关闭并销毁给定控件，最后统一投递排队的删除事件。"""
    refused = []
    try:
        for widget in widgets:
            if widget is not None and isValid(widget):
                if widget.close():
                    widget.deleteLater()
                else:
                    refused.append(type(widget).__name__)
    finally:
        flush_deferred_deletes()
    if refused:
        raise AssertionError(f"控件拒绝关闭；请先安全收尾：{', '.join(refused)}")


__all__ = ["destroy_widgets", "flush_deferred_deletes"]
