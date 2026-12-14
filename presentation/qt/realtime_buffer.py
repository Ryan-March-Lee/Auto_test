"""实时测量数据的纯 Python 缓存和频点浏览状态。"""

from __future__ import annotations

from collections.abc import Mapping
from math import isfinite
from typing import Any


def normalize_frequency(value: Any) -> float | None:
    """将频率转换为稳定的有限浮点标识。"""
    try:
        frequency = float(value)
    except (TypeError, ValueError):
        return None
    return frequency if isfinite(frequency) else None


class RealtimeMeasurementBuffer:
    """按频率保存实时数据，并维护用户浏览与自动跟随语义。"""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}
        self._frequencies: list[float] = []
        self.current_index = 0
        self.user_browsing = False

    @property
    def data(self) -> dict[str, dict[str, Any]]:
        return {key: value.copy() for key, value in self._data.items()}

    @property
    def frequencies(self) -> list[float]:
        return list(self._frequencies)

    def store(self, value: Mapping[str, Any]) -> bool:
        if "frequency" not in value:
            return False
        frequency = normalize_frequency(value["frequency"])
        if frequency is None:
            return False
        current_frequency = (
            self._frequencies[self.current_index]
            if self._frequencies and 0 <= self.current_index < len(self._frequencies)
            else None
        )
        key = str(frequency)
        normalized = dict(value)
        normalized["frequency"] = frequency
        self._data[key] = normalized
        if frequency not in self._frequencies:
            self._frequencies.append(frequency)
            self._frequencies.sort()
        if not self.user_browsing and self._frequencies:
            self.current_index = len(self._frequencies) - 1
        elif current_frequency is not None:
            self.current_index = self._frequencies.index(current_frequency)
        return True

    def current(self) -> dict[str, Any] | None:
        if not self._frequencies or not 0 <= self.current_index < len(self._frequencies):
            return None
        frequency = str(self._frequencies[self.current_index])
        value = self._data.get(frequency)
        return value.copy() if value is not None else None

    def previous(self) -> dict[str, Any] | None:
        if self.current_index <= 0:
            return self.current()
        self.current_index -= 1
        self.user_browsing = True
        return self.current()

    def next(self) -> dict[str, Any] | None:
        if self.current_index >= len(self._frequencies) - 1:
            # 已经在最后一个频点：再点“下一个”表示回到自动跟随，而不是什么都不做。
            self.follow_latest()
            return self.current()
        self.current_index += 1
        self.user_browsing = self.current_index != len(self._frequencies) - 1
        return self.current()

    def index_of(self, value: Any) -> int | None:
        """按频率值查索引；无效值或未测量时返回 ``None``。"""
        frequency = normalize_frequency(value)
        if frequency is None:
            return None
        try:
            return self._frequencies.index(frequency)
        except ValueError:
            return None

    def select(self, index: int) -> bool:
        """直接切到指定频点；越界索引返回 ``False``，不抛异常打断点击。

        点击历史频点表示“我要固定查看这个频点”，而点击当前最新频点表示“回到
        实时测量视图”。后者会恢复自动跟随，使后续到达的新频点像用户没有手动浏览
        过一样自动成为当前显示频点。
        """
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("频点索引必须是整数")
        if not 0 <= index < len(self._frequencies):
            return False
        self.current_index = index
        self.user_browsing = index != len(self._frequencies) - 1
        return True

    def follow_latest(self) -> None:
        """回到自动跟随最新频点的状态；空列表时保持索引 0。"""
        self.user_browsing = False
        if self._frequencies:
            self.current_index = len(self._frequencies) - 1

    def clear(self) -> None:
        self._data.clear()
        self._frequencies.clear()
        self.current_index = 0
        self.user_browsing = False


_DRIVER_MAPPING_IDENTITY_COLUMNS = ("input_power_sg", "output_power_driver")


def _value_at(values: Any, index: int) -> Any:
    if isinstance(values, (list, tuple)) and index < len(values):
        return values[index]
    return None


def _matching_sweep_row(rows, incoming):
    identity = [name for name in _DRIVER_MAPPING_IDENTITY_COLUMNS if name in incoming]
    if not identity:
        identity = list(incoming)
    for row in rows:
        if all(row.get(name) == incoming[name] for name in identity):
            return row
    return None


def _merge_sweep_columns(existing, incoming):
    """把单个扫频点并入同一频点的列；没有新信息时返回 ``None``。"""
    if not isinstance(incoming, Mapping) or not incoming:
        return None
    existing = existing if isinstance(existing, Mapping) else {}
    columns = list(existing)
    for name in incoming:
        if name not in columns:
            columns.append(name)
    length = max(
        (len(values) for values in existing.values() if isinstance(values, (list, tuple))),
        default=0,
    )
    rows = [
        {name: _value_at(existing.get(name), index) for name in columns}
        for index in range(length)
    ]
    changed = False
    # 存量实时点只有输入/输出功率；补上增益列时按同一约定（输出 - 输入）派生，
    # 避免空值污染整列。
    if "gain" in columns:
        for row in rows:
            if row.get("gain") is None:
                pin = row.get("input_power_sg")
                pout = row.get("output_power_driver")
                if pin is not None and pout is not None:
                    row["gain"] = pout - pin
                    changed = True
    match = _matching_sweep_row(rows, incoming)
    if match is None:
        rows.append(dict(incoming))
        changed = True
    else:
        for name, value in incoming.items():
            if match.get(name) != value:
                match[name] = value
                changed = True
    if not changed:
        return None
    return {name: [row.get(name) for row in rows] for name in columns}


class DriverMappingBuffer(RealtimeMeasurementBuffer):
    """驱动映射页的共享缓冲：实时点与正式/存量结果按频点合并并去重。

    双端只把归一化后的功率点交给 :meth:`merge_point`；扫频列合并、完全相同点的
    去重与阅读状态都留在这一份实现里。``merge_point`` 只计算合并结果、不写入缓存，
    调用方仍通过各自的实时入口发布，从而保留 Widgets/Quick 既有的发布与浏览语义。
    """

    def merge_point(self, point: Any) -> dict[str, Any] | None:
        """并入一个归一化功率点；该点已存在且无新字段时返回 ``None``。"""
        frequency = normalize_frequency(getattr(point, "frequency", None))
        if frequency is None:
            return None
        sweep = point.sweep_data()
        incoming = {name: values[0] for name, values in sweep.items() if values}
        key = str(frequency)
        existing = self._data.get(key)
        existing_columns = (
            existing.get("sweep_data") if isinstance(existing, Mapping) else None
        )
        merged = _merge_sweep_columns(existing_columns, incoming)
        if merged is None:
            return None
        text = getattr(point, "frequency_text", None)
        return {"frequency": text if text else frequency, "sweep_data": merged}


__all__ = ["RealtimeMeasurementBuffer", "DriverMappingBuffer", "normalize_frequency"]
