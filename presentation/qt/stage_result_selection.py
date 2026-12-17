"""阶段结果文件的原生选择器宿主：只负责 ``QFileDialog``，加载逻辑在纯模块里。

页面只发出“用户想加载某类结果”的意图；本模块打开文件选择器，拿到路径后交给
:mod:`presentation.qt.stage_result_loading`：阶段目录边界、JSON、正式 DTO、类型、状态、
schema 与身份全部由阶段结果仓库校验，这里不扫描目录，也不回退到“最新结果”。

独立 QML 路径使用自己的 QML 选择器，只消费 ``stage_result_loading``；本模块只作为
``stage_result_loading`` 缺少显式路径时的惰性原生选择器兼容入口。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtWidgets import QFileDialog, QWidget

from application.ports.gui_data_service import LoadedResultDto
from application.ports.stage_result_repository import MeasurementStage

from .stage_result_loading import load_selected_result

JSON_FILTER = "JSON 文件 (*.json)"


def choose_stage_result(
    parent: QWidget,
    *,
    results: Any,
    directory: Any,
    stage: MeasurementStage | str,
    title: str,
    label: str,
    log: Callable[[str], Any],
    selected_path: str | None = None,
) -> tuple[str, LoadedResultDto] | None:
    """选择并加载一个阶段结果文件；用户取消或加载失败时返回 ``None``。

    可预期的失败由 :func:`stage_result_loading.load_selected_result` 统一处理（用户取消、
    ``OSError``/``ValueError``），不吞掉其他程序错误。调用方在返回 ``None`` 时保持页面
    原样，不覆盖已有选择。
    """
    path = selected_path
    if path is None:
        path, _selected_filter = QFileDialog.getOpenFileName(
            parent, title, str(directory), JSON_FILTER
        )
    return load_selected_result(path, results=results, stage=stage, label=label, log=log)


__all__ = [
    "JSON_FILTER",
    "choose_stage_result",
]
