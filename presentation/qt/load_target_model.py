"""测量页“加载数据”入口的纯数据模型。

统一入口只描述页面已经保存的事实：可加载来源的键、按钮文案与当前来源。
本模块不打开对话框、不读文件，也不碰应用层；Qt Quick 页面只消费这里的纯数据结果。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

UNFINISHED_LOAD_KEY = "unfinished_measurements"
UNFINISHED_LOAD_LABEL = "未完成测量"

__all__ = [
    "LoadTarget",
    "UNFINISHED_LOAD_KEY",
    "UNFINISHED_LOAD_LABEL",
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
    """把页面保存的选择转成“文件名 + 测量时间”；没有选择时返回 ``None``。"""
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
