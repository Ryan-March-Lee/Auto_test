"""Stable data contracts shared by simulated-run assembly and presentation.

The app composition root owns file writes, repositories and concrete instrument
ports. This module only freezes the facts handed to the coordinator; it must not
import app or infrastructure implementations.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

from application.dto.measurement_results import MeasurementType
from application.dto.prepared_run import PreparedRun
from application.dto.simulation_readings import SimulationReadings
from application.measurements.timing import require_simulation_time_scale
from application.ports.gui_data_service import ResultQueryPort
from application.ports.run_repository import RunRepositoryPort
from application.simulation_run import SimulationMarker


class SimulationPaths(Protocol):
    """Path-service capability consumed by simulated measurement workers.

    The concrete path service remains infrastructure. Application/presentation
    contracts only require the simulation-scoped root and stage directories.
    """

    @property
    def root(self) -> Path: ...

    @property
    def test_results_dir(self) -> Path: ...

    @property
    def cable_loss_results_dir(self) -> Path: ...

    @property
    def driver_mapping_results_dir(self) -> Path: ...

    @property
    def amplifier_results_dir(self) -> Path: ...


@dataclass(frozen=True)
class SimulatedRunAssembly:
    """一次成功的仿真运行装配结果；创建后不再被调用方改写。"""

    prepared_run: PreparedRun
    readings: Mapping[MeasurementType, SimulationReadings]
    paths: SimulationPaths
    run_repository: RunRepositoryPort
    results: ResultQueryPort
    marker: SimulationMarker
    config_draft: Path
    time_scale: float

    def __post_init__(self) -> None:
        if not isinstance(self.prepared_run, PreparedRun):
            raise TypeError(
                "仿真运行装配必须携带 PreparedRun，"
                f"收到 {type(self.prepared_run).__name__}"
            )
        if not isinstance(self.readings, Mapping):
            raise TypeError("仿真运行装配的读数必须是按阶段索引的映射")
        frozen: dict[MeasurementType, SimulationReadings] = {}
        for key, value in self.readings.items():
            measurement_type = (
                key if isinstance(key, MeasurementType) else MeasurementType(key)
            )
            if not isinstance(value, SimulationReadings):
                raise TypeError(
                    f"阶段 {measurement_type.value} 的读数必须是 SimulationReadings"
                )
            if value.measurement_type is not measurement_type:
                raise ValueError(
                    "仿真运行装配把 "
                    f"{value.measurement_type.value} 读数登记在 "
                    f"{measurement_type.value} 阶段"
                )
            frozen[measurement_type] = value
        object.__setattr__(self, "readings", MappingProxyType(frozen))
        object.__setattr__(self, "config_draft", Path(self.config_draft))
        object.__setattr__(
            self, "time_scale", require_simulation_time_scale(self.time_scale)
        )


@dataclass(frozen=True)
class SimulationDiscardOutcome:
    """一次未提交仿真运行的补偿结果。

    补偿是两条独立删除（运行目录、输入草稿），任一失败都让结果不可判定为“已清理”：
    调用方必须据此进入人工清理，而不是只看到一条日志就继续下一次事务。``errors``
    保留原始异常，供界面/诊断说明残留原因。
    """

    run_id: str
    run_removed: bool
    draft_removed: bool
    errors: tuple[BaseException, ...] = ()

    @property
    def ok(self) -> bool:
        """运行目录与输入草稿是否都已确认删除。"""
        return self.run_removed and self.draft_removed

    def describe(self) -> str:
        """把清理结果与残留原因收敛成一段可展示文本。"""
        if self.ok:
            return f"仿真运行 {self.run_id} 已撤销"
        residual = []
        if not self.run_removed:
            residual.append("运行目录")
        if not self.draft_removed:
            residual.append("输入草稿")
        reasons = "；".join(str(error) for error in self.errors) or "未知原因"
        return (
            f"仿真运行 {self.run_id} 撤销未完成"
            f"（残留: {'、'.join(residual)}）: {reasons}"
        )


__all__ = [
    "SimulatedRunAssembly",
    "SimulationDiscardOutcome",
    "SimulationPaths",
]
