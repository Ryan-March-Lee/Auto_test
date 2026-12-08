"""离屏 Qt 用例的控件销毁工具。

``close()`` 不保证销毁对象；这里在确认控件接受关闭后投递 ``DeferredDelete``。
持有线程的 fixture 必须先安全停机，不得强制销毁拒绝关闭的控件。
"""

from __future__ import annotations

from dataclasses import dataclass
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


def _top_level_windows() -> tuple:
    """Return strong C++ wrappers so id() cannot be reused during comparison."""
    app = QGuiApplication.instance()
    if app is None:
        return ()
    return tuple(app.topLevelWindows())


def _describe_window(window) -> str:
    return f"{type(window).__name__}:{window.objectName()}"


@dataclass(frozen=True)
class QmlWindowDestruction:
    """一次 QML 销毁的运行时证据；只持弱引用，不延长宿主寿命。"""

    root_ref: weakref.ReferenceType
    engine_ref: weakref.ReferenceType
    root_cpp_destroyed: bool
    unexpected_top_level_windows: tuple[str, ...] = ()

    def report(self) -> str:
        return (
            f"root_released={self.root_ref() is None}, "
            f"engine_released={self.engine_ref() is None}, "
            f"root_cpp_destroyed={self.root_cpp_destroyed}, "
            f"unexpected_top_level_remaining={len(self.unexpected_top_level_windows)}"
        )

    def assert_released(self) -> None:
        """删除强引用后，确认 Python/C++ 对象和顶层窗口均已实际释放。"""
        if self.root_ref() is not None:
            raise AssertionError(f"QML 根窗口包装对象仍未释放（{self.report()}）")
        if self.engine_ref() is not None:
            raise AssertionError(f"QML 引擎包装对象仍未释放（{self.report()}）")
        if not self.root_cpp_destroyed:
            raise AssertionError(f"QML 根窗口 C++ 对象仍有效（{self.report()}）")
        if self.unexpected_top_level_windows:
            raise AssertionError(
                "QML 销毁后残留额外顶层窗口："
                f"{self.unexpected_top_level_windows}（{self.report()}）"
            )

    def __iter__(self):
        # 兼容只读取两个弱引用的既有调用方。
        yield self.root_ref
        yield self.engine_ref


def destroy_qml_window(window, engine, *, close=True) -> QmlWindowDestruction:
    """关闭并通过公开销毁入口释放引擎，记录实际销毁证据。

    销毁前建立顶层窗口基线；销毁后只报告基线之外仍存活的窗口，避免把测试夹具
    或其他测试已创建的窗口误判为本次泄漏。目标窗口的 C++ 失效单独验证。
    调用方仍需删除自己持有的 ``window`` / ``engine`` 局部变量，再调用
    ``assert_released()``。辅助函数本身不保留包装对象，也不以源码扫描代替销毁证据。
    """
    wrapper = weakref.ref(window)
    engine_wrapper = weakref.ref(engine)
    baseline = _top_level_windows()
    if close and not window.close():
        raise AssertionError("QML 根窗口拒绝关闭；请先完成业务安全收尾")
    engine.destroy()
    engine.destroy()  # 公开入口必须幂等。
    flush_deferred_deletes()
    root_cpp_destroyed = not isValid(window)
    if not root_cpp_destroyed:
        raise AssertionError("QML 根窗口在引擎销毁后仍然有效")
    remaining = _top_level_windows()
    unexpected = tuple(
        _describe_window(candidate) for candidate in remaining
        if candidate not in baseline
    )
    if unexpected:
        raise AssertionError(f"QML 销毁后残留额外顶层窗口：{unexpected}")
    return QmlWindowDestruction(
        wrapper, engine_wrapper, root_cpp_destroyed, unexpected
    )


__all__ = [
    "QmlWindowDestruction", "destroy_qml_window", "destroy_widgets", "flush_deferred_deletes",
]
