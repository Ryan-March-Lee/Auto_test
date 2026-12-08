"""离屏 Qt 用例的控件销毁工具。

``close()`` 不保证销毁对象；这里在确认控件接受关闭后投递 ``DeferredDelete``。
持有线程的 fixture 必须先安全停机，不得强制销毁拒绝关闭的控件。
"""

from __future__ import annotations

import weakref

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QGuiApplication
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


def destroy_qml_window(window, engine):
    """通过公开销毁入口释放引擎，返回根窗口与宿主的弱引用。

    调用方仍需删除自己持有的 ``window`` / ``engine`` 局部变量，再断言返回的
    弱引用已释放。辅助函数本身不保留包装对象，也不以源码扫描代替销毁证据。
    """
    wrapper = weakref.ref(window)
    engine_wrapper = weakref.ref(engine)
    engine.destroy()
    engine.destroy()  # 公开入口必须幂等。
    flush_deferred_deletes()
    if isValid(window):
        raise AssertionError("QML 根窗口在引擎销毁后仍然有效")
    app = QGuiApplication.instance()
    if app is not None and any(candidate is window for candidate in app.topLevelWindows()):
        raise AssertionError("QML 根窗口仍残留为顶层窗口")
    return wrapper, engine_wrapper


__all__ = ["destroy_qml_window", "destroy_widgets", "flush_deferred_deletes"]
