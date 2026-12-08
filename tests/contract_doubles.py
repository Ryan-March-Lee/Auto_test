"""正式测量链路测试共用的运行契约替身。

判据只有一份：:func:`application.run_service.has_run_contract`，它要求运行标识、
运行目录、运行仓储与可调用的 ``hardware_connection_path()`` 四项齐备：

- **正式链路测试**必须用真实 ``PreparedRun`` 或本模块的契约替身；
- **禁止**用 ``object()``、``SimpleNamespace(run_id=...)`` 这类“非空但不带契约”的
  空替身把流程跑通——那会让“构造即满足契约”变成一句空话；
- 需要证明“没有运行契约就必须失败”时，用 ``contract_run(...)`` 显式把某一项置
  ``None`` 造出对应的不满足替身，并断言明确失败。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

from application.dto import (
    CableLossMeasurementResult,
    CableLossRow,
    DriverMappingInput,
    DriverMappingRawPoint,
    DriverMappingTargetPoint,
    DriverPowerMappingMeasurementResult,
    generate_measurement_id,
    measurement_result_filename,
)
from application.ports.stage_result_repository import (
    LoadedStageResult,
    MeasurementStage,
    StageResultReference,
)

DEFAULT_RUN_ID = "20260101T000000Z_contract"


class _Unset:
    """占位符：区分“调用方没传”与“调用方显式传 None”。"""

    def __repr__(self) -> str:  # pragma: no cover - 仅用于调试输出
        return "<unset>"


_UNSET = _Unset()


def _default_hardware_connection_path(run_id: str):
    def hardware_connection_path(self=None) -> Path:
        return Path("runs") / run_id / "inputs" / "hardware_config.json"

    return hardware_connection_path


def contract_run(
    run_id: str = DEFAULT_RUN_ID,
    *,
    run_directory: Any = _UNSET,
    run_repository: Any = _UNSET,
    hardware_connection_path: Any = _UNSET,
    **overrides: Any,
):
    """返回满足运行契约判据的最小替身：只读属性，不连接任何设备。

    显式把某项传 ``None``（或删掉它）即得到“不满足契约”的替身，用于失败断言。
    """
    attributes: dict[str, Any] = {
        "run_id": run_id,
        "run_directory": (
            Path("runs") / run_id if run_directory is _UNSET else run_directory
        ),
        "run_repository": object() if run_repository is _UNSET else run_repository,
        "hardware_connection_path": (
            _default_hardware_connection_path(run_id)
            if hardware_connection_path is _UNSET
            else hardware_connection_path
        ),
    }
    attributes.update(overrides)
    return type("ContractRun", (), attributes)()


class RecordingStageRecorder:
    """阶段记录器替身：满足用例所需接口，记录调用而不触碰磁盘。

    正式测量链路必须绑定一次运行并由它登记阶段状态与结果引用，因此用例测试必须
    注入一个记录器；本替身提供与 :class:`application.run_stages.RunStageRecorder`
    相同的方法签名，并把每次调用记在 ``started`` / ``completed`` / ``failed`` /
    ``cancelled`` / ``skipped`` / ``verified`` / ``stage_references`` 里，便于断言
    “正式结果写入阶段目录、运行目录只登记引用”。

    ``missing_stages`` 指定的阶段在 :meth:`verified_result_path` 上抛出
    :class:`application.run_stages.StageInputUnavailable`，用于“前置输入缺失必须
    失败”的失败断言（清单第 3.0 节第 3 条）。
    """

    def __init__(
        self,
        run_id: str = DEFAULT_RUN_ID,
        *,
        inputs: dict[str, str] | None = None,
        missing_stages: tuple[str, ...] = (),
    ) -> None:
        self.run_id = run_id
        self.inputs = dict(inputs or {})
        self.missing_stages = tuple(missing_stages)
        self.started: list[str] = []
        self.completed: list[tuple[str, Any, dict[str, Any]]] = []
        self.failed: list[tuple[str, str]] = []
        self.failed_cleanup: list[tuple[str, Any]] = []
        self.cancelled: list[tuple[str, str | None]] = []
        self.cancelled_cleanup: list[tuple[str, Any]] = []
        self.failed_operation_ids: list[str | None] = []
        self.cancelled_operation_ids: list[str | None] = []
        self.skipped: list[tuple[str, str | None]] = []
        self.partials: list[tuple[str, Any, str]] = []
        self.stage_references: list[tuple[str, Any]] = []
        self.verified: list[str] = []
        self.calibration_sources: list[tuple[Any, ...]] = []
        self.completed_runs = 0

    def start(self, stage: str, *, now: Any = None) -> None:
        self.started.append(stage)

    def complete(
        self,
        stage: str,
        payload: Any,
        *,
        result_path: str | None = None,
        extra_files: Any = None,
        description: str | None = None,
        now: Any = None,
    ) -> Any:
        path = result_path or f"inputs/{stage}.json"
        self.completed.append(
            (stage, payload, {"result_path": path, "extra_files": dict(extra_files or {})})
        )
        return SimpleNamespace(path=path)

    def complete_with_stage_result(
        self,
        stage: str,
        reference: Any,
        *,
        result_path: str | None = None,
        extra_files: Any = None,
        description: str | None = None,
        note: str | None = None,
        now: Any = None,
    ) -> Any:
        """记录“运行时结果已写入阶段目录、运行目录只登记引用”的调用。"""
        path = result_path or f"inputs/{stage}.json"
        self.stage_references.append((stage, reference))
        self.completed.append(
            (
                stage,
                reference,
                {"result_path": path, "extra_files": dict(extra_files or {})},
            )
        )
        return SimpleNamespace(path=path)

    def adopt_external_stage_result(
        self, stage: str, reference: Any, *, note: str, now: Any = None
    ) -> bool:
        self.complete_with_stage_result(
            stage, reference, description="外部阶段结果", note=note, now=now
        )
        return True

    def fail(
        self,
        stage: str,
        error: str,
        *,
        cleanup: Any = None,
        now: Any = None,
        operation_id: str | None = None,
    ) -> None:
        self.failed.append((stage, error))
        self.failed_cleanup.append((stage, cleanup))
        self.failed_operation_ids.append(operation_id)

    def cancel(
        self,
        stage: str,
        reason: str | None = None,
        *,
        cleanup: Any = None,
        now: Any = None,
        operation_id: str | None = None,
    ) -> None:
        self.cancelled.append((stage, reason))
        self.cancelled_cleanup.append((stage, cleanup))
        self.cancelled_operation_ids.append(operation_id)

    def save_partial(
        self,
        stage: str,
        payload: Any,
        *,
        result_path: str | None = None,
        description: str | None = None,
        now: Any = None,
    ) -> Any:
        path = result_path or f"results/{stage}_partial.json"
        self.partials.append((stage, payload, path))
        return SimpleNamespace(path=path)

    def skip(self, stage: str, *, note: str | None = None, now: Any = None) -> None:
        self.skipped.append((stage, note))

    def complete_run(self, *, now: Any = None) -> None:
        self.completed_runs += 1

    def verified_result_path(self, stage: str) -> Path:
        from application.run_stages import StageInputUnavailable

        if stage in self.missing_stages:
            raise StageInputUnavailable(
                f"当前运行 {self.run_id} 的阶段 {stage} 尚未完成，不能作为后续阶段的输入"
            )
        self.verified.append(stage)
        relative = self.inputs.get(stage, f"inputs/{stage}.json")
        return Path("runs") / self.run_id / relative

    def record_calibration_inputs(self, sources: Any, *, now: Any = None) -> Any:
        """记录本次测量登记的外部校准输入来源。"""
        recorded = tuple(sources)
        self.calibration_sources.append(recorded)
        return None

    def result_paths(self) -> dict[str, str]:
        """返回本次测试写入的阶段结果路径（阶段 → 相对路径）。"""
        return {stage: details["result_path"] for stage, _payload, details in self.completed}

    def partial_paths(self) -> dict[str, str]:
        """返回本次测试写入的部分结果路径（阶段 → 相对路径）。"""
        return {stage: path for stage, _payload, path in self.partials}


def amplifier_inputs(
    *,
    frequency_ghz: float = 1.0,
    start_power_dbm: float = -20.0,
    stop_power_dbm: float = -20.0,
    step_db: float = 1.0,
    power_scan_plans: tuple[tuple[float, float, float], ...] | None = None,
    compression_db: float = 1.0,
    attenuator_db: float = 10.0,
    max_input_power_dbm: float = 100.0,
    driver_enabled: bool = False,
    driver_max_input_power_dbm: float | None = 20.0,
    supplies: tuple[tuple[str, str], ...] = (("PS1", "CH2"),),
    drain: tuple[str, str] | None = None,
    voltage_v: float = 28.0,
    current_a: float = 1.0,
):
    """构造主功放正式输入替身。

    技术债步骤 8 起，主功放用例只消费 :class:`AmplifierMeasurementInputs`；测试不再
    拼历史配置字典。默认值对应“1 GHz、-20 dBm 单点扫描、1 dB 压缩、驱动关闭”，
    供电按 ``supplies`` 的给定顺序形成上电计划。漏极默认取最后一条路由；需要验证
    “漏极不在最后/不在 CH1”时用 ``drain`` 显式指定（须属于 ``supplies``）。

    ``power_scan_plans`` 按 ``(start, step, stop)`` 给出多段计划；省略时用
    ``start_power_dbm`` / ``step_db`` / ``stop_power_dbm`` 合成一段。
    """
    from application.dto import (
        AmplifierMeasurementInputs,
        ChannelSetting,
        DrainChannel,
        PowerPlan,
        PowerScanSchedule,
        PowerSweep,
        SupplyChannel,
    )
    from domain.measurement.values import Decibels, Frequency, PowerDbm

    sweeps = (
        tuple(
            PowerSweep(
                start=PowerDbm(start),
                stop=PowerDbm(stop),
                step=Decibels(step),
            )
            for start, step, stop in power_scan_plans
        )
        if power_scan_plans is not None
        else (
            PowerSweep(
                start=PowerDbm(start_power_dbm),
                stop=PowerDbm(stop_power_dbm),
                step=Decibels(step_db),
            ),
        )
    )
    routes = tuple(
        SupplyChannel(supply_id=supply_id, channel=channel)
        for supply_id, channel in supplies
    )
    drain_route = (
        SupplyChannel(supply_id=drain[0], channel=drain[1])
        if drain is not None
        else (routes[-1] if routes else None)
    )
    settings = {
        route: ChannelSetting(voltage_v=voltage_v, current_a=current_a)
        for route in routes
    }
    return AmplifierMeasurementInputs(
        frequencies=(Frequency.from_ghz(frequency_ghz),),
        power_scan_schedule=PowerScanSchedule(plans=sweeps),
        compression_target=Decibels(compression_db),
        attenuator=Decibels(attenuator_db),
        max_dut_input_power=PowerDbm(max_input_power_dbm),
        driver_enabled=driver_enabled,
        driver_max_input_power=(
            PowerDbm(driver_max_input_power_dbm)
            if driver_max_input_power_dbm is not None
            else None
        ),
        dut_power_plan=PowerPlan(power_sequence=routes),
        channel_settings=settings,
        drain_channel=DrainChannel(
            routes=(drain_route,) if drain_route is not None else ()
        ),
    )


class MappingInputReader:
    """测量输入读取器替身：按阶段返回固定文档，并记下被读取的路径/结果。"""

    def __init__(
        self,
        *,
        cable_loss: Any = None,
        driver_mapping: Any = None,
        error: Exception | None = None,
    ) -> None:
        self.cable_loss = cable_loss
        self.driver_mapping = driver_mapping
        self.error = error
        self.paths: list[Path] = []
        self.results: list[tuple[str, Any]] = []

    def read_cable_loss(self, path: Any) -> Any:
        self.paths.append(Path(path))
        if self.error is not None:
            raise self.error
        if self.cable_loss is None:
            raise FileNotFoundError(f"线损输入不存在: {path}")
        return self.cable_loss

    def read_driver_mapping(self, path: Any) -> Any:
        self.paths.append(Path(path))
        if self.error is not None:
            raise self.error
        if self.driver_mapping is None:
            raise FileNotFoundError(f"驱动映射输入不存在: {path}")
        return self._driver_mapping()

    def read_cable_loss_result(self, result: Any) -> Any:
        self.results.append(("cable_loss", result))
        if self.error is not None:
            raise self.error
        if self.cable_loss is None:
            raise FileNotFoundError("线损输入不存在")
        return self.cable_loss

    def read_driver_mapping_result(self, result: Any) -> Any:
        self.results.append(("driver_mapping", result))
        if self.error is not None:
            raise self.error
        if self.driver_mapping is None:
            raise FileNotFoundError("驱动映射输入不存在")
        return self._driver_mapping()

    def _driver_mapping(self) -> Any:
        if isinstance(self.driver_mapping, DriverMappingInput):
            return self.driver_mapping
        return _driver_mapping_input(self.driver_mapping)


def _driver_mapping_input(mapping: Mapping[str, Mapping[str, float]]) -> DriverMappingInput:
    """把测试用的原始“源功率 -> 输出”表包装成正式双层输入。"""
    raw_points = tuple(
        DriverMappingRawPoint(
            frequency_ghz=frequency,
            source_power_dbm=float(source),
            driver_output_power_dbm=float(output),
        )
        for frequency, bucket in mapping.items()
        for source, output in bucket.items()
    )
    target_points = tuple(
        DriverMappingTargetPoint(
            frequency_ghz=point.frequency_ghz,
            target_input_power_dbm=point.driver_output_power_dbm,
            source_power_dbm=point.source_power_dbm,
            driver_output_power_dbm=point.driver_output_power_dbm,
        )
        for point in raw_points
    )
    return DriverMappingInput(raw_points=raw_points, target_points=target_points)


def loaded_stage_result(
    stage: MeasurementStage | str,
    *,
    run_id: str = "run-source",
    measurement_id: str | None = None,
    sha256: str = "a" * 64,
    size_bytes: int = 1,
    cable_losses: Mapping[str, Mapping[str, float]] | None = None,
) -> LoadedStageResult:
    """构造一份“已通过仓库加载”的阶段结果替身。

    阶段目录边界与磁盘读取由真实仓库用例覆盖；这里只提供用例层所需的正式 DTO 与
    文件事实（身份、绝对路径、摘要、大小、来源运行），使“显式路径必须经阶段仓库
    加载”的分支可以在不触碰磁盘的情况下验证。
    """
    target = (
        stage if isinstance(stage, MeasurementStage) else MeasurementStage(stage)
    )
    identity = measurement_id or generate_measurement_id()
    if target is MeasurementStage.CABLE_LOSS:
        losses = cable_losses or {
            "1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
        }
        result: Any = CableLossMeasurementResult(
            run_id=run_id,
            measurement_id=identity,
            points=tuple(
                CableLossRow(frequency_ghz=frequency, cable_losses=values)
                for frequency, values in losses.items()
            ),
        )
    else:
        result = DriverPowerMappingMeasurementResult(
            run_id=run_id,
            measurement_id=identity,
            raw_points=(),
            target_points=(),
        )
    path = (
        Path.cwd()
        / "test_results"
        / target.value
        / measurement_result_filename(identity)
    )
    reference = StageResultReference(
        stage=target,
        measurement_id=identity,
        path=path,
        sha256=sha256,
        size_bytes=size_bytes,
    )
    return LoadedStageResult(reference=reference, result=result)


def loaded_stage_result_for_digest(
    stage: MeasurementStage | str,
    digest: Any,
    *,
    run_id: str = "run-source",
    measurement_id: str | None = None,
    cable_losses: Mapping[str, Mapping[str, float]] | None = None,
) -> LoadedStageResult:
    """构造与“选择时摘要”一致的结果替身，供带摘要的用例分支使用。"""
    return loaded_stage_result(
        stage,
        run_id=run_id,
        measurement_id=measurement_id,
        sha256=digest.sha256,
        size_bytes=digest.size_bytes,
        cable_losses=cable_losses,
    )


class StageResultRepositoryStub:
    """阶段结果仓库替身：返回预置的已加载结果，记录加载/保存调用。"""

    def __init__(
        self,
        *,
        loaded: Mapping[MeasurementStage | str, LoadedStageResult] | None = None,
        save_error: Exception | None = None,
    ) -> None:
        self.loaded = {
            (
                key
                if isinstance(key, MeasurementStage)
                else MeasurementStage(key)
            ): value
            for key, value in (loaded or {}).items()
        }
        self.save_error = save_error
        self.loads: list[tuple[MeasurementStage, Path]] = []
        self.saves: list[tuple[Any, Any]] = []

    def load(self, stage: Any, path: Any) -> LoadedStageResult:
        target = (
            stage if isinstance(stage, MeasurementStage) else MeasurementStage(stage)
        )
        self.loads.append((target, Path(path)))
        if target not in self.loaded:  # pragma: no cover - 测试配置错误
            raise AssertionError(f"测试替身没有预置阶段 {target.value} 的加载结果")
        return self.loaded[target]

    def save(self, stage: Any, result: Any) -> StageResultReference:
        self.saves.append((stage, result))
        if self.save_error is not None:
            raise self.save_error
        raise AssertionError("测试替身没有预置保存行为")


__all__ = [
    "DEFAULT_RUN_ID",
    "amplifier_inputs",
    "contract_run",
    "loaded_stage_result",
    "loaded_stage_result_for_digest",
    "MappingInputReader",
    "RecordingStageRecorder",
    "StageResultRepositoryStub",
]
