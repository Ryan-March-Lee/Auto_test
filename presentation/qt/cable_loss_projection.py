"""Shared cable-loss point merging and display projection."""

import math
from collections.abc import Mapping
from dataclasses import dataclass

from application.dto import CableLossMeasurementResult
from domain.measurement.values import Frequency

from .cable_loss_monitor import CableLossStats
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
