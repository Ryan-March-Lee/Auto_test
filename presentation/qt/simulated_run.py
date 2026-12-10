"""协调器持有的仿真运行上下文。

上下文只保存一次进入仿真运行后**不可变**的装配事实：真实 ``PreparedRun``、冻结
读数、运行级端口、仿真作用域路径与结果查询、标记与快放倍数。它不读文件、不创建
运行、不解释读数；这些都已由 application 仿真准备端口完成，具体装配留在 app。

端口所有权与正式运行一致：协调器是唯一所有者，worker 只使用端口；阶段成功由协调器
调用 ``end_stage()`` 结算并保留端口，失败/取消由协调器关闭。重连只按同一份冻结读数
重建端口（:meth:`SimulatedRunContext.with_new_port`），不重新读文件、不创建第二个
运行。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from application.dto.measurement_results import MeasurementType
from application.dto.prepared_run import PreparedRun
from application.dto.simulated_run import SimulatedRunAssembly, SimulationPaths
from application.dto.simulation_readings import SimulationReadings
from application.errors import ConfigurationError
from application.ports.gui_data_service import ResultQueryPort
from application.ports.simulation import SimulationPortFactory
from application.simulation_run import SimulationMarker


@dataclass(frozen=True)
class SimulatedRunContext:
    """一次已提交仿真运行的只读上下文；端口由协调器持有。"""

    prepared_run: PreparedRun
    readings: Mapping[MeasurementType, SimulationReadings]
    port: Any
    paths: SimulationPaths
    results: ResultQueryPort
    marker: SimulationMarker
    time_scale: float
    #: 端口重建入口必须显式注入；表现层不默认导入 app 装配实现。
    port_factory: SimulationPortFactory

    def __post_init__(self) -> None:
        if self.port is None:
            raise ConfigurationError("仿真运行上下文缺少运行级端口")
        object.__setattr__(
            self, "time_scale", _validated_context_fields(
                self.readings, self.paths, self.results, self.marker, self.time_scale
            )
        )

    @classmethod
    def from_assembly(
        cls,
        assembly: SimulatedRunAssembly,
        *,
        port_factory: SimulationPortFactory,
    ) -> "SimulatedRunContext":
        """把应用层装配结果收敛为协调器上下文，并构建本次运行端口。"""
        if not isinstance(assembly, SimulatedRunAssembly):
            raise TypeError(
                "SimulatedRunContext.from_assembly 需要 SimulatedRunAssembly，"
                f"收到 {type(assembly).__name__}"
            )
        # 先校验不依赖端口的上下文事实，再创建资源；校验失败时不能留下无人接管的端口。
        scale = _validated_context_fields(
            assembly.readings,
            assembly.paths,
            assembly.results,
            assembly.marker,
            assembly.time_scale,
        )
        return cls(
            prepared_run=assembly.prepared_run,
            readings=assembly.readings,
            port=port_factory(assembly.readings),
            paths=assembly.paths,
            results=assembly.results,
            marker=assembly.marker,
            time_scale=scale,
            port_factory=port_factory,
        )

    @property
    def run_id(self) -> str:
        return self.marker.run_id

    def with_new_port(self) -> "SimulatedRunContext":
        """用同一份冻结读数重建端口；不重新加载数据、不创建运行。"""
        return replace(self, port=self.port_factory(self.readings))


def _validated_context_fields(readings, paths, results, marker, scale) -> float:
    """在创建端口前校验上下文事实，并返回规范化的等待倍率。"""
    if not isinstance(readings, Mapping) or not readings:
        raise ConfigurationError("仿真运行上下文必须携带至少一个阶段的冻结读数")
    if paths is None:
        raise ConfigurationError("仿真运行上下文缺少仿真作用域路径服务")
    if results is None:
        raise ConfigurationError("仿真运行上下文缺少仿真作用域结果查询")
    if not isinstance(marker, SimulationMarker):
        raise ConfigurationError(
            "仿真运行上下文必须携带 SimulationMarker，"
            f"收到 {type(marker).__name__}"
        )
    if isinstance(scale, bool) or not isinstance(scale, (int, float)) or scale <= 0:
        raise ConfigurationError(f"仿真运行上下文的时间倍率非法: {scale!r}")
    return float(scale)


__all__ = ["SimulatedRunContext"]
