"""Qt worker construction with explicitly injected application factories."""

from __future__ import annotations

from functools import partial
from typing import Any, Callable, Mapping

from application.dto.measurement_results import MeasurementType
from application.measurements.timing import simulation_sleep_fn

from .measurement_controller_contract import MeasurementCommand, WorkerFactories
from .measurement_state import MeasurementKind
from .workers import (
    AmplifierWorker,
    CableLossWorker,
    DriverMappingWorker,
    ResumeCableLossWorker,
)


def build_resume_cable_loss_worker(
    *,
    gate: Any,
    request: Any,
    stage_task_id: str | None = None,
    mode: str | None = None,
) -> ResumeCableLossWorker:
    """构造原页异步续测 worker；只转发注入的安全门与请求。"""
    return ResumeCableLossWorker(
        gate=gate,
        request=request,
        stage_task_id=stage_task_id,
        mode=mode,
    )


def build_measurement_worker_factories(
    *,
    measurement_factories: Mapping[str, Callable[..., Any]],
    simulated_context_provider: Callable[[], Any] | None = None,
) -> WorkerFactories:
    """Build workers from injected factories; never import application adapters.

    worker 只接收命令携带的运行契约：配置来源由运行目录冻结快照决定，命令上的
    ``config_path`` 只是页面输入元数据，不再进入 worker 或装配入口。

    仿真上下文非空时，先激活阶段，再注入本次仿真的路径服务和快放 ``sleep_fn``。
    """
    factories = dict(measurement_factories)
    required = {
        "create_cable_loss_measurement",
        "create_driver_mapping_measurement",
        "create_amplifier_measurement",
    }
    missing = required.difference(factories)
    if missing:
        raise TypeError("测量工厂缺失: " + ", ".join(sorted(missing)))
    if not all(callable(factories[name]) for name in required):
        raise TypeError("测量工厂必须是可调用对象")

    def resolve_context() -> Any:
        if simulated_context_provider is None:
            return None
        return simulated_context_provider()

    def cable_loss_factory(
        command: MeasurementCommand, *, measurement_port: Any = None
    ) -> Any:
        context = resolve_context()
        if context is None:
            return CableLossWorker(
                prepared_run=command.prepared_run,
                measurement_port=measurement_port,
                measurement_factory=factories["create_cable_loss_measurement"],
                measurement_mode="formal",
            )
        return _simulated_worker(
            context,
            MeasurementType.CABLE_LOSS,
            lambda: CableLossWorker(
                prepared_run=command.prepared_run,
                sleep_fn=_sleep_fn(context),
                measurement_port=measurement_port,
                measurement_factory=_measurement_factory(
                    "create_cable_loss_measurement", context, factories
                ),
                measurement_mode="mock",
            ),
        )

    def driver_mapping_factory(
        command: MeasurementCommand, *, measurement_port: Any = None
    ) -> Any:
        context = resolve_context()
        if context is None:
            return DriverMappingWorker(
                prepared_run=command.prepared_run,
                cable_loss_path=command.cable_loss_path,
                cable_loss_digest=command.cable_loss_digest,
                measurement_port=measurement_port,
                measurement_factory=factories["create_driver_mapping_measurement"],
            )
        return _simulated_worker(
            context,
            MeasurementType.DRIVER_POWER_MAPPING,
            lambda: DriverMappingWorker(
                prepared_run=command.prepared_run,
                cable_loss_path=command.cable_loss_path,
                cable_loss_digest=command.cable_loss_digest,
                sleep_fn=_sleep_fn(context),
                measurement_port=measurement_port,
                measurement_factory=_measurement_factory(
                    "create_driver_mapping_measurement", context, factories
                ),
            ),
        )

    def amplifier_factory(
        command: MeasurementCommand, *, measurement_port: Any = None
    ) -> Any:
        context = resolve_context()
        if context is None:
            return AmplifierWorker(
                prepared_run=command.prepared_run,
                cable_loss_path=command.cable_loss_path,
                driver_mapping_path=command.driver_mapping_path,
                cable_loss_digest=command.cable_loss_digest,
                driver_mapping_digest=command.driver_mapping_digest,
                measurement_port=measurement_port,
                measurement_factory=factories["create_amplifier_measurement"],
            )
        return _simulated_worker(
            context,
            MeasurementType.AMPLIFIER,
            lambda: AmplifierWorker(
                prepared_run=command.prepared_run,
                cable_loss_path=command.cable_loss_path,
                driver_mapping_path=command.driver_mapping_path,
                cable_loss_digest=command.cable_loss_digest,
                driver_mapping_digest=command.driver_mapping_digest,
                sleep_fn=_sleep_fn(context),
                measurement_port=measurement_port,
                measurement_factory=_measurement_factory(
                    "create_amplifier_measurement", context, factories
                ),
            ),
        )

    return {
        MeasurementKind.CABLE_LOSS: cable_loss_factory,
        MeasurementKind.DRIVER_MAPPING: driver_mapping_factory,
        MeasurementKind.AMPLIFIER: amplifier_factory,
    }


def _simulated_worker(context: Any, measurement_type: MeasurementType, build: Callable[[], Any]) -> Any:
    """绑定阶段后再构造正式 worker；激活失败在 worker 启动前抛出。"""
    context.port.activate(measurement_type)
    return build()


def _sleep_fn(context: Any) -> Callable[[float], None]:
    """按上下文时间倍率构造 application 快放 ``sleep_fn``。"""
    return simulation_sleep_fn(context.time_scale)


def _measurement_factory(
    name: str, context: Any, factories: Mapping[str, Callable[..., Any]]
) -> Callable[..., Any]:
    """Bind the injected factory to this simulation's path service."""
    return partial(factories[name], paths=context.paths)


__all__ = ["build_measurement_worker_factories", "build_resume_cable_loss_worker"]
