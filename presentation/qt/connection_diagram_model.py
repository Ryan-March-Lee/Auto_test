"""连接图类型选择、构建与尺寸计算：Widgets 与 Quick 共用的纯呈现模型。

连接图是可选能力（依赖 matplotlib 绘图实现），因此图渲染失败不会抛出到窗口：
调用方拿到空图与原因，由各自宿主决定退化方式（对话框禁用确认、QML 浮层显示原因），
同时原因仍写入日志。
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any, Callable

from matplotlib.figure import Figure

from infrastructure.logging.app_logging import get_logger

#: 诊断日志沿用宿主模块的类别：图渲染失败原来记录在 ``connection_dialog`` 下，
#: 抽取只换实现落点，不改现场排障时使用的日志类别。
logger = get_logger("presentation.qt.connection_dialog")

#: 对话框宽度（px）。高度按图形宽高比推算：连接图是横长的，固定 640 高会留下大块空白。
_DIALOG_WIDTH = 920
#: 图形下方的按钮行、边距与图注占用的高度（px）。
_DIALOG_CHROME_HEIGHT = 78
#: 只用于查看的连接图类型及其窗口标题：不承担现场接线确认。
#: 两种宿主（原生对话框与独立 QML 浮层）显示同一个标题，查看意图只有一个说法。
VIEW_ONLY_DIAGRAM_TITLES = MappingProxyType({
    "cable_loss_paths": "线损测量连接图",
    "cable_loss_paths_no_driver": "线损测量连接图",
    "driver_mapping_view": "驱动映射连接图",
})
#: 只读预览型连接图的类型集合；接线确认必须另用确认型单图。
VIEW_ONLY_DIAGRAM_TYPES = frozenset(VIEW_ONLY_DIAGRAM_TITLES)


def cable_loss_path2_diagram_type(driver_enabled: bool, *, view_only: bool = False) -> str:
    """Choose the path 2 confirmation or the corresponding two-path preview."""
    name = "cable_loss_paths" if view_only else "cable_loss_path2"
    return name if driver_enabled else f"{name}_no_driver"


def driver_mapping_diagram_type(*, view_only: bool = False) -> str:
    """驱动映射的连接图类型：查看用只读预览，启动确认用确认型单图。

    “查看接线图”只表达查看意图，按钮只有“关闭”；启动时的现场接线确认是另一个
    操作，仍走 ``driver_mapping`` 的取消/我已正确连接。两条路径分开命名，避免页面
    再次把查看结果当成启动确认。
    """
    return "driver_mapping_view" if view_only else "driver_mapping"


def dialog_size(figure: Figure, *, round_to_nearest: bool = False) -> tuple[int, int]:
    """按图形宽高比给出对话框尺寸，宽图不被拉成一条细带、也不留大片空白。

    ``round_to_nearest`` 只在混合入口的接线确认窗使用：该宿主在原实现里用
    ``round()`` 取整，纯抽取必须保持既有窗口几何，因此两条取整策略并存而不是
    统一改写。原生对话框与独立 QML 浮层沿用 ``int()`` 截断。
    """
    figure_width = figure.get_figwidth() or 1.0
    ratio = figure.get_figheight() / figure_width
    scaled = _DIALOG_WIDTH * ratio
    height = (round(scaled) if round_to_nearest else int(scaled)) + _DIALOG_CHROME_HEIGHT
    return _DIALOG_WIDTH, max(280, min(height, 640))


def _diagram_factories(connection_diagram: Any) -> dict[str, Callable[[], Figure]]:
    """连接图类型 -> 显式实现方法；不使用方法名字符串路由。"""
    return {
        "cable_loss_path1": connection_diagram.create_cable_loss_path1,
        "cable_loss_path2": connection_diagram.create_cable_loss_path2,
        "cable_loss_path2_no_driver": lambda: connection_diagram.create_cable_loss_path2(driver_enabled=False),
        "cable_loss_paths": connection_diagram.create_cable_loss_combined,
        "cable_loss_paths_no_driver": lambda: connection_diagram.create_cable_loss_combined(driver_enabled=False),
        "driver_mapping": connection_diagram.create_driver_mapping,
        "driver_mapping_view": connection_diagram.create_driver_mapping,
        "amplifier_test": connection_diagram.create_amplifier_test,
        "amplifier_test_no_driver": connection_diagram.create_amplifier_test_no_driver,
    }


def build_diagram(diagram_type: str) -> tuple[Figure, str | None]:
    """返回 ``(连接图, 不可用原因)``；不可用时给空图，原因供宿主显示。"""
    try:
        from presentation.qt.connection_diagrams import ConnectionDiagram
    except ImportError as error:
        logger.info("连接图功能未启用（缺少可选依赖）: %s", error)
        return Figure(), f"连接图功能未启用: {error}"
    factory = _diagram_factories(ConnectionDiagram).get(diagram_type)
    if factory is None:
        logger.warning("未知的连接图类型: %s", diagram_type)
        return Figure(), f"未知的连接图类型: {diagram_type}"
    try:
        return factory(), None
    except (OSError, RuntimeError, ValueError, TypeError) as error:
        logger.warning("连接图渲染失败: %s", error)
        return Figure(), f"连接图渲染失败: {error}"


__all__ = [
    "VIEW_ONLY_DIAGRAM_TITLES",
    "VIEW_ONLY_DIAGRAM_TYPES",
    "build_diagram",
    "cable_loss_path2_diagram_type",
    "dialog_size",
    "driver_mapping_diagram_type",
]
