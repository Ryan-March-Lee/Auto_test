"""测量页“加载数据”入口的纯数据模型。

本模块只描述页面**已经保存的事实**如何变成界面文案：可加载的来源（键、按钮文案、
当前已选来源）与来源/tooltip 文本。它不打开对话框、不打开文件选择器、不读文件，
也不碰应用层；QDialog 宿主与模态选择仍在 :mod:`presentation.qt.load_data_dialog`。

Widgets 页面与 Quick 会话共用这里的说法，避免两端各写一套格式。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "LoadTarget",
    "load_tooltip",
    "selection_source_text",
]


@dataclass(frozen=True)
class LoadTarget:
    """一个可加载的数据来源：键、按钮文案与当前已选来源（未选择为 ``None``）。"""

    key: str
    label: str
    source: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip():
            raise ValueError("加载数据键不能为空")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("加载数据按钮文案不能为空")
        if self.source is not None and not isinstance(self.source, str):
            raise TypeError("加载数据来源说明必须是字符串或 None")


def selection_source_text(selection: Any) -> str | None:
    """把页面保存的选择转成“文件名 + 测量时间”；没有选择时返回 ``None``。

    只读页面已经保存的事实，不读取文件、不解析 JSON；页面与对话框都用这一段
    文案，避免两处各写一套格式。
    """
    filename = getattr(selection, "filename", None)
    if not isinstance(filename, str) or not filename.strip():
        return None
    created_at = getattr(selection, "created_at", None)
    if isinstance(created_at, str) and created_at.strip():
        return f"{filename.strip()}\n测量时间：{created_at.strip()}"
    return filename.strip()


def load_tooltip(targets: Sequence[LoadTarget]) -> str:
    """按钮 tooltip：一个入口下每一类数据当前用的是哪份文件。"""
    lines = ["加载数据"]
    for target in targets:
        source = target.source.strip() if isinstance(target.source, str) else ""
        lines.append(f"{target.label}：{source or '未选择'}")
    return "\n".join(lines)
