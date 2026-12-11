"""配置快照的展示格式化。

快照仓储在元数据里保存 UTC ISO 时间；用户看到的是本地时间。Widgets 快照对话框、
Quick 快照列表与后续适配器都从这里取同一份格式，不再各自实现或跨模块导入私有函数。
"""

from __future__ import annotations

from datetime import datetime

__all__ = ["format_saved_at"]


def format_saved_at(value: str) -> str:
    """把快照元数据里的 UTC ISO 时间显示成本地时间；解析失败时保留原文。"""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return str(value)
    if moment.tzinfo is None:
        return moment.strftime("%Y-%m-%d %H:%M:%S")
    return moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")
