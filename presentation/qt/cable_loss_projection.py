"""Shared cable-loss point merging and display projection.

本模块同时持有双端线损页面的结果状态：频点合并、统计、来源文件与最新/浏览频点。
Widgets 线损页与独立 QML 的 ``CableLossSession`` 只消费 :class:`CableLossResults`
的快照并负责各自的刷新计时与绘制，不再各自保存一份投影或来源。
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass

from application.dto import CableLossMeasurementResult
from domain.measurement.values import Frequency

from .cable_loss_stats import CableLossStats
from .measurement_state import CableLossPageResultState
from .realtime_buffer import normalize_frequency

CABLE_LABELS = tuple(f"线缆{index}" for index in range(1, 5))


@dataclass
class CableLossPoint:
    frequency: float
    text: str
    losses: dict[int, float]


def cable_loss_rows(result):
    if isinstance(result, CableLossPageResultState):
        return result.rows
    if isinstance(result, CableLossMeasurementResult):
        return (
            {"frequency": Frequency.from_document_key(row.frequency_ghz).ghz,
             "cable_losses": row.cable_losses.to_mapping()}
            for row in result.points
        )
    return None


class CableLossProjection:
    def __init__(self):
        self.points: dict[float, CableLossPoint] = {}

    def store(self, data):
        if not isinstance(data, Mapping):
            return False
        frequency = normalize_frequency(data.get("frequency"))
        raw = data.get("cable_losses")
        if frequency is None or not isinstance(raw, Mapping):
            return False
        losses = {}
        for index in range(1, 5):
            try:
                value = float(raw.get(f"cable{index}"))
            except (TypeError, ValueError):
                continue
            if math.isfinite(value):
                losses[index] = value
        if not losses:
            return False
        text = str(data["frequency"]).strip()
        point = self.points.get(frequency)
        if point is None:
            self.points[frequency] = CableLossPoint(frequency, text, losses)
        else:
            point.losses.update(losses)
            if text:
                point.text = text
        return True

    def stats(self):
        return tuple(CableLossStats.from_values(
            point.losses[index] for point in self.points.values() if index in point.losses
        ) for index in range(1, 5))

    def summary(self):
        if not self.points:
            return ""
        parts = [f"{len(self.points)} 频点"]
        samples = ((point.losses[index], label, point.text)
                   for index, label in enumerate(CABLE_LABELS, 1)
                   for point in self.points.values() if index in point.losses)
        peak = max(samples, key=lambda sample: sample[0], default=None)
        if peak is not None:
            value, label, text = peak
            suffix = f" @ {text} GHz" if text else ""
            parts.append(f"{label} 峰值 {value:.3f} dB{suffix}")
        return " · ".join(parts)

    def series(self):
        ordered = sorted(self.points.values(), key=lambda point: point.frequency)
        return {
            f"cable{index}": ([point.frequency for point in ordered if index in point.losses],
                              [point.losses[index] for point in ordered if index in point.losses])
            for index in range(1, 5)
        }


@dataclass(frozen=True)
class CableLossSnapshot:
    """一次发布时双端共同消费的只读结果画面。"""

    frequencies: tuple[float, ...]
    current: CableLossPoint | None
    latest: float | None
    selected: float | None
    source: str
    summary: str
    stats: tuple[CableLossStats, ...]
    series: dict[str, tuple[list[float], list[float]]]

    @property
    def point_count(self) -> int:
        return len(self.frequencies)

    @property
    def browsing(self) -> bool:
        """用户是否固定查看某个频点（而不是自动跟随最新频点）。"""
        return self.selected is not None

    @property
    def current_frequency(self) -> float:
        return self.current.frequency if self.current is not None else 0.0


class CableLossResults:
    """线损结果状态的唯一所有者：投影、来源与最新/浏览频点。"""

    def __init__(self) -> None:
        self._projection = CableLossProjection()
        self._latest: float | None = None
        self._selected: float | None = None
        self._source_filename: str | None = None
        self._pending = False

    @property
    def point_count(self) -> int:
        return len(self._projection.points)

    @property
    def latest(self) -> float | None:
        return self._latest

    @property
    def selected(self) -> float | None:
        return self._selected

    @property
    def source_text(self) -> str:
        return f"来源文件：{self._source_filename}" if self._source_filename else ""

    @property
    def pending(self) -> bool:
        """自上次 :meth:`flush` 以来是否还有未发布的点或来源变化。"""
        return self._pending

    def set_source(self, filename: str | None) -> None:
        text = str(filename).strip() if filename is not None else ""
        self._source_filename = text or None
        self._pending = True

    def store(self, data) -> bool:
        if not self._projection.store(data):
            return False
        frequency = normalize_frequency(data.get("frequency"))
        if frequency is not None:
            self._latest = frequency
        self._pending = True
        return True

    def merge(self, rows) -> bool:
        """把一批结构化结果行并入当前频点；``None`` 表示载荷不可显示。"""
        if rows is None:
            return False
        changed = False
        for row in rows:
            if self._projection.store(row):
                changed = True
        if self._latest is None:
            self._latest = max(self._projection.points, default=None)
        if changed:
            self._pending = True
        return True

    def load(self, rows, *, filename: str | None = None) -> bool:
        """用一批结构化结果替换当前显示；不可显示的载荷保留原画面。"""
        if rows is None:
            return False
        materialized = list(rows)
        self.clear()
        for row in materialized:
            self._projection.store(row)
        self._latest = max(self._projection.points, default=None)
        self.set_source(filename)
        return True

    def clear(self) -> None:
        self._projection.points.clear()
        self._latest = None
        self._selected = None
        self._source_filename = None
        self._pending = True

    def select(self, frequency) -> bool:
        """固定查看某个已测频点；选择最新频点即回到自动跟随。"""
        value = normalize_frequency(frequency)
        if value is None or value not in self._projection.points:
            return False
        self._selected = None if value == self._latest else value
        self._pending = True
        return True

    def follow_latest(self) -> None:
        self._selected = None
        self._pending = True

    def stats(self) -> tuple[CableLossStats, ...]:
        return self._projection.stats()

    def series(self) -> dict[str, tuple[list[float], list[float]]]:
        return self._projection.series()

    def summary(self) -> str:
        return self._projection.summary()

    def snapshot(self) -> CableLossSnapshot:
        frequency = self._selected if self._selected is not None else self._latest
        current = self._projection.points.get(frequency) if frequency is not None else None
        return CableLossSnapshot(
            frequencies=tuple(sorted(self._projection.points)),
            current=current,
            latest=self._latest,
            selected=self._selected,
            source=self.source_text,
            summary=self._projection.summary(),
            stats=self._projection.stats(),
            series=self._projection.series(),
        )

    def flush(self) -> CableLossSnapshot:
        """标记当前点与来源已发布，并返回发布时的快照。"""
        self._pending = False
        return self.snapshot()
