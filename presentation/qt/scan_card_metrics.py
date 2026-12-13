"""“查找设备”卡片的留白与悬停度量：Widgets 宿主与 QML 主题共用同一份数值。

这些值原先定义在 :mod:`presentation.qt.scan_card`（QWidget 宿主）里；独立 QML 路径只经
``quick/theme.py`` 读它们，却因此把整个宿主模块带进模块级闭包。本模块只做数值登记，
不导入 Qt，也不导入任何宿主。

- :data:`SCAN_CARD_HEADROOM`：结果区上沿为投影留出的一圈空白；
- :data:`BACKDROP_MARGIN_X` / :data:`BACKDROP_MARGIN_Y`：装饰覆盖层比卡片四边各大多少；
- :data:`HOVER_DURATION`：悬停 0.6s 缓动时长（与 QML ``motionScanHoverMs`` 同值）。
"""

SCAN_CARD_HEADROOM = 12
BACKDROP_MARGIN_X = 8
BACKDROP_MARGIN_Y = 8
HOVER_DURATION = 600

__all__ = [
    "BACKDROP_MARGIN_X",
    "BACKDROP_MARGIN_Y",
    "HOVER_DURATION",
    "SCAN_CARD_HEADROOM",
]
