"""Application use case for adopting an explicitly selected external stage result."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from application.dto import AmplifierMeasurementInputs
from application.dto.measurement_requests import (
    StageResultDigest,
    coerce_input_path,
    coerce_stage_digest,
)
from application.dto.prepared_run import PreparedRun
from application.inputs.explicit_stage_input import load_selected_stage_result
from application.measurements.driver_target_grid import require_driver_target_grid
from application.ports.result_input_reader import LoadedMeasurementResultReader
from application.ports.stage_result_repository import (
    LoadedStageResult,
    MeasurementStage,
    StageResultRepository,
)
from application.run_service import (
    RunNotResumable,
    ensure_run_snapshots_are_intact,
    has_run_contract,
)
from application.run_stages import RunStageRecorder, StageInputUnavailable
from domain.measurement.values import CableLossTable, Frequency


def driver_mode_enabled(prepared_run: PreparedRun) -> bool:
    """Read driver mode from the current run's frozen configuration."""
    plan = getattr(prepared_run.configuration, "test_plan", None)
    return bool(getattr(plan, "driver_enabled", False))


def test_frequencies(prepared_run: PreparedRun) -> tuple[Any, ...]:
    """Read test frequencies from the current run's frozen configuration."""
    plan = getattr(prepared_run.configuration, "test_plan", None)
    return tuple(getattr(plan, "frequencies", ()) or ())


def validate_imported_cable_loss(
    loss_data: Mapping[str, Any],
    *,
    frequencies: tuple[Any, ...],
    consumer: str,
    driver_enabled: bool,
) -> None:
    """Confirm imported cable loss covers the consumer's frequencies and paths."""
    raw = loss_data.get("cable_losses")
    table = CableLossTable.from_mapping(raw, source="外部线损结果")
    for value in frequencies:
        frequency = value if isinstance(value, Frequency) else Frequency.from_ghz(value)
        profile = table.profile_at(frequency)
        if consumer == "driver_mapping":
            profile.require_driver_output_path()
        elif consumer == "amplifier":
            profile.require_dut_output_path()
            if not driver_enabled:
                profile.require_dut_input_path()
        elif consumer == "cable_loss":
            # 线损阶段必须覆盖运行配置频点；具体线缆路径按实际消费用途校验。
            continue
        else:
            raise ValueError(f"未知的线损结果使用阶段: {consumer!r}")


class ExternalStageResultAdoption:
    """Validate an explicit result, then register its reference in the frozen run.

    The use case owns compatibility rules and adoption ordering. Repositories and the
    run-scoped recorder are injected so application never constructs infrastructure.
    """

    def __init__(
        self,
        *,
        stage_results: StageResultRepository,
        input_reader: LoadedMeasurementResultReader,
        recorder_factory: Callable[[PreparedRun], RunStageRecorder],
    ) -> None:
        self._stage_results = stage_results
        self._input_reader = input_reader
        self._recorder_factory = recorder_factory

    def adopt(
        self,
        prepared_run: PreparedRun,
        stage: MeasurementStage | str,
        path: Path | str,
        *,
        digest: StageResultDigest | None,
        consumer: str,
    ) -> bool:
        if not has_run_contract(prepared_run):
            raise RunNotResumable(
                "运行契约缺失：硬件装配与测量必须绑定 runs/<run_id>/ 运行目录"
                "（运行标识、运行目录、运行仓储与冻结快照解析入口）；"
                "请先完成配置并点击“连接仪器”"
            )
        ensure_run_snapshots_are_intact(prepared_run)
        target = MeasurementStage(stage)
        stage_path = coerce_input_path(path, "stage_result_path")
        checked_digest = coerce_stage_digest(
            digest,
            stage_path,
            field_name="stage_result_digest",
            path_name="stage_result_path",
        )
        loaded = load_selected_stage_result(
            self._stage_results,
            target,
            stage_path,
            digest=checked_digest,
            label="线损" if target is MeasurementStage.CABLE_LOSS else "驱动映射",
        )
        self._validate_compatibility(prepared_run, target, loaded, consumer)
        return self._recorder_factory(prepared_run).adopt_external_stage_result(
            target,
            loaded.reference,
            note=(
                "采用外部导入的线损结果"
                if target is MeasurementStage.CABLE_LOSS
                else "采用外部导入的驱动映射结果"
            ),
        )

    def _validate_compatibility(
        self,
        prepared_run: PreparedRun,
        target: MeasurementStage,
        loaded: LoadedStageResult,
        consumer: str,
    ) -> None:
        driver_enabled = driver_mode_enabled(prepared_run)
        frequencies = test_frequencies(prepared_run)
        if target is MeasurementStage.CABLE_LOSS:
            loss_data = self._input_reader.read_cable_loss_result(loaded.result)
            validate_imported_cable_loss(
                loss_data,
                frequencies=frequencies,
                consumer="cable_loss",
                driver_enabled=driver_enabled,
            )
            validate_imported_cable_loss(
                loss_data,
                frequencies=frequencies,
                consumer=consumer,
                driver_enabled=driver_enabled,
            )
        elif target is MeasurementStage.DRIVER_MAPPING:
            if consumer != "amplifier" or not driver_enabled:
                raise StageInputUnavailable(
                    "驱动映射结果只能用于当前运行启用驱动模式的主功放阶段"
                )
            inputs = AmplifierMeasurementInputs.from_run_configuration(
                prepared_run.configuration
            )
            mapping = self._input_reader.read_driver_mapping_result(loaded.result)
            require_driver_target_grid(inputs, mapping)
