"""把欢迎页模式按钮的绘制项注册给 QML 组件。

QML 是声明式语言，无法直接调用 Widgets 的 ``paintEvent``；要让两个入口看到同一份按钮
画面，就把整块绘制做成一个 ``QQuickPaintedItem``
（``mode_button_item.ModeButtonPaintedItem``），它内部调用
``welcome_paint.paint_mode_button``。这里负责把它注册成 QML 类型，``QuickHost`` 与独立窗口
的引擎在加载任何组件之前各调用一次。

Qt 对同一 ``(模块, 版本, 名称)`` 的重复注册会返回失败码，因此这里用模块级标记记住
“已经注册过”，重复调用直接返回。
"""

from __future__ import annotations

from PySide6.QtQml import qmlRegisterType

from .mode_button_item import ModeButtonPaintedItem

__all__ = ["MODE_BUTTON_URI", "register_mode_button_type", "register_card_types", "register_action_type"]

#: QML 模块名与版本：组件里写 ``import ParityButton 1.0``。
MODE_BUTTON_URI = "ParityButton"
_registered = False


def register_mode_button_type() -> None:
    """把 ``ModeButtonPainted`` 注册给 QML；已注册过时什么也不做。"""
    global _registered
    if _registered:
        return
    qmlRegisterType(ModeButtonPaintedItem, MODE_BUTTON_URI, 1, 0, "ModeButtonPainted")
    _registered = True


def register_card_types() -> None:
    """把卡片相关的绘制项注册给 QML：仪器卡片正面、投影与“查找设备”卡面。"""
    from .card_paint_types import register_card_types as _register

    _register()


def register_action_type() -> None:
    """把页面胶囊按钮的绘制项注册给 QML（与 Widgets 自绘按钮同一份画法）。"""
    from .action_pill_item import register_action_type as _register

    _register()
