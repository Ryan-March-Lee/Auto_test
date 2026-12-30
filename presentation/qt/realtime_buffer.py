"""实时测量数据的缓存、频点浏览状态与压缩目标带。

基线缓冲仍是纯 Python，不导入 Qt 控件；主功放结果通过
:func:`presentation.qt.plot_figure.compression_target_bands` 复用绘图内核的目标带
定义（该导入闭包会加载 matplotlib 与 Qt 图形栈）。本模块只被 presentation 层的
页面与会话消费，没有无绘图生产入口依赖它。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from math import isfinite
from typing import Any

from .plot_figure import PlotTargetBand, compression_target_bands


def normalize_frequency(value: Any) -> float | None:
    """将频率转换为稳定的有限浮点标识。"""
    try:
        frequency = float(value)
    except (TypeError, ValueError):
        return None
    return frequency if isfinite(frequency) else None


class RealtimeMeasurementBuffer:
    """按频率保存实时数据，并维护用户浏览与自动跟随语义。"""

    def __init__(self, *, follow_arrivals: bool = False) -> None:
        self._data: dict[str, dict[str, Any]] = {}
        self._frequencies: list[float] = []
        self._follow_arrivals = follow_arrivals
        self._latest_frequency: float | None = None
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
        self._latest_frequency = frequency
        if frequency not in self._frequencies:
            self._frequencies.append(frequency)
            self._frequencies.sort()
        if not self.user_browsing and self._frequencies:
            self.current_index = self._latest_index()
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
        self.user_browsing = self.current_index != self._latest_index()
        return self.current()

    def next(self) -> dict[str, Any] | None:
        if self.current_index >= len(self._frequencies) - 1:
            # 已经在最后一个频点：再点“下一个”表示回到自动跟随，而不是什么都不做。
            self.follow_latest()
            return self.current()
        self.current_index += 1
        self.user_browsing = self.current_index != self._latest_index()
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
        self.user_browsing = index != self._latest_index()
        return True

    def _latest_index(self) -> int:
        if self._follow_arrivals and self._latest_frequency is not None:
            return self._frequencies.index(self._latest_frequency)
        return len(self._frequencies) - 1

    def follow_latest(self) -> None:
        """回到自动跟随最新频点的状态；空列表时保持索引 0。"""
        self.user_browsing = False
        if self._frequencies:
            self.current_index = self._latest_index()

    def bands_for(self, frequency: Any) -> tuple[Any, ...]:
        """某个频点的绘图目标带；没有目标带的测量类型返回空元组。

        视图侧的刷新路径统一读这个入口，因此持有目标带的缓冲（主功放）与不持有
        目标带的缓冲（线损、驱动映射）共用同一段发布代码。
        """
        return ()

    def clear(self) -> None:
        self._data.clear()
        self._frequencies.clear()
        self._latest_frequency = None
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


class AmplifierResults(RealtimeMeasurementBuffer):
    """主功放实时结果的唯一所有者：频点缓存、压缩目标带、浏览与清理。

    双端共享这一份状态：Widgets 主功放页与独立 QML ``AmplifierSession`` 都从它读取
    频点、浏览位置与目标带；刷新计时和绘制仍留在各自的视图侧。目标带只由这一处
    计算——实时点到达时按该点的压缩类型与增益，载入正式结果时按结果行整体替换，
    两处不会各算一份。Widgets 视图当前不绘制目标带，因此这里的状态不改变其画面。
    """

    def __init__(self, *, follow_arrivals: bool = False) -> None:
        super().__init__(follow_arrivals=follow_arrivals)
        self._bands: dict[float, tuple[PlotTargetBand, ...]] = {}
        self._pending = False

    @property
    def pending(self) -> bool:
        """自上次终止收尾（:meth:`flush`）或清空以来是否累积了新结果。

        视图按自己的节奏刷新（Widgets 数据到达即绘制，Quick 用计时器合并绘制）；
        本标志只表示“自上次终止收尾后状态变了”，由 :meth:`flush` 在失败/停止/完成
        的归档交接前清零。
        """
        return self._pending

    def store(self, value: Mapping[str, Any]) -> bool:
        if not super().store(value):
            return False
        self._remember_bands_from_point(value)
        self._pending = True
        return True

    def replace_bands(self, entries: Iterable[Any]) -> None:
        """用一次载入的正式结果整体替换目标带。

        ``entries`` 的每一项是 ``(频率, 小信号增益, 压缩类型)``；不合法项跳过，不让
        一次坏行把已经显示的目标带清空成半份。调用方在把结果写进缓存后调用本方法，
        目标带来源因此只可能是“本次运行的点”或“本次载入的结果”，不混用。
        """
        bands: dict[float, tuple[PlotTargetBand, ...]] = {}
        for entry in entries:
            try:
                frequency, small_signal_gain, compression_type = entry
            except (TypeError, ValueError):
                continue
            value = normalize_frequency(frequency)
            if value is None:
                continue
            computed = compression_target_bands(small_signal_gain, compression_type)
            if computed:
                bands[value] = computed
        self._bands = bands
        self._pending = True

    def bands_for(self, frequency: Any) -> tuple[PlotTargetBand, ...]:
        """某个频点的压缩目标带；没有该频点的目标带时返回空元组。"""
        value = normalize_frequency(frequency)
        if value is None:
            return ()
        return self._bands.get(value, ())

    def clear(self) -> None:
        super().clear()
        self._bands.clear()
        self._pending = True

    def flush(self) -> None:
        """把当前状态标记为已交给视图；视图侧的刷新计时由各自适配器负责。"""
        self._pending = False

    def _remember_bands_from_point(self, value: Mapping[str, Any]) -> None:
        frequency = normalize_frequency(value.get("frequency"))
        if frequency is None:
            return
        bands = compression_target_bands(
            value.get("small_signal_gain_db", value.get("small_signal_gain")),
            value.get("compression_type"),
        )
        if bands:
            self._bands[frequency] = bands


__all__ = [
    "AmplifierResults",
    "RealtimeMeasurementBuffer",
    "DriverMappingBuffer",
    "normalize_frequency",
]
