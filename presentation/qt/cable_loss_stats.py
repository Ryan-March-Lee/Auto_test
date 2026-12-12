"""线损统计与显示格式：纯计算，不依赖 QWidget。

一条线缆的统计是页面已显示频点的最大值、最小值与算术平均；缺数据时三项同时为空，
显示层统一写 ``—``。本模块由 Widgets 监控台（``cable_loss_monitor``）与共享投影
（``cable_loss_projection``）共同消费，保持统计口径、空值与舍入规则只有一份实现。
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from statistics import fmean

__all__ = ["CableLossStats"]

#: 每格里的三行统计；顺序固定，界面与无障碍文本共用同一组标签。
_STAT_ROWS = (("Max", "maximum"), ("Min", "minimum"), ("Avg", "average"))

#: 没有数值时统一写一个破折号，不伪造 0.000。
_PLACEHOLDER = "—"


@dataclass(frozen=True)
class CableLossStats:
    """一条线缆到目前为止的损耗统计；三项要么都有值，要么都没有。"""

    maximum: float | None = None
    minimum: float | None = None
    average: float | None = None

    def __post_init__(self) -> None:
        values = (self.maximum, self.minimum, self.average)
        present = 0
        for value in values:
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError("线缆损耗统计必须是数值或 None")
            if not math.isfinite(float(value)):
                raise ValueError("线缆损耗统计只接受有限数值")
            present += 1
        if present not in (0, len(values)):
            raise ValueError("最大、最小与平均损耗必须同时有值或同时为空")
        if present and not (self.minimum <= self.average <= self.maximum):
            raise ValueError("线缆损耗统计的大小顺序不符：Min ≤ Avg ≤ Max")

    @classmethod
    def from_values(cls, values: Iterable[float]) -> "CableLossStats":
        """按一组已测量的损耗计算统计量；空序列返回全空占位。"""
        samples: list[float] = []
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError("线缆损耗统计只能由数值构成")
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("线缆损耗统计只接受有限数值")
            samples.append(number)
        if not samples:
            return cls()
        return cls(
            maximum=max(samples),
            minimum=min(samples),
            average=fmean(samples),
        )


def _format_value(value: float | None) -> str:
    """统一三位小数；真值与负零都写成 ``0.000``，避免出现 ``-0.000``。"""
    if value is None:
        return _PLACEHOLDER
    number = float(value)
    if number == 0.0:
        number = 0.0
    return f"{number:.3f}"
