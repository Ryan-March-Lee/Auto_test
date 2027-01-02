"""Application-level operations used by the Qt presentation adapters."""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import threading
import time
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from application.configuration_service import load_for_run
from application.archival_service import ResultArchivalService
from application.errors import AutoTestError, ConfigurationError, FailureRecord
from application.ports.run_repository import RunRepositoryError
from application.ports.terminal_accounting import CleanupState
from application.ports.config_repository import ConfigurationRepository
from application.ports.measurement_session import (
    CleanupRecord,
    CleanupStepStatus,
    ReconnectableMeasurementSessionBinding,
    SafetyCleanupError,
)
from application.measurements.cleanup import attach_secondary_error
from domain.configuration.rules import simulated_binding_issues
from infrastructure.discovery.recovery_scanner import create_recovery_scanner
from infrastructure.logging.app_logging import get_logger
from application.dto.prepared_run import PreparedRun
from application.ports.run_preparation import RunPreparationPort
from .run_context import (
    create_prepared_run,
    environment_version,
    load_prepared_run,
)
from instrument.measurement_factory import create_measurement_port
from instrument.flow.cleanup import SafetyCleanupAdapter
from infrastructure.persistence.result_repository import FileMeasurementResultRepository
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from infrastructure.persistence.terminal_accounting import FileTerminalAccounting
from infrastructure.persistence.cleanup_events import FileCleanupEvents
from infrastructure.persistence.artifact_generator import ArchiveArtifactGenerator
from application.inputs import ResultInputReader
from application.inputs.result_input_reader import LoadedResultInputReader
from application.inputs.explicit_stage_input import (
    calibration_input_source,
    load_selected_stage_result,
)
from application.run_stages import (
    RunStageRecorder,
    StageInputUnavailable,
    read_stage_result_reference,
    stage_start_block_reason,
)
from application.measurements import (
    AmplifierMeasurementUseCase,
    CableLossUseCase,
    DriverPowerMappingUseCase,
    validate_amplifier_calibration_inputs,
)
from application.measurements.amplifier_scan_plan import plan_amplifier_run_points
from application.measurements.driver_target_grid import require_driver_target_grid
from domain.measurement.values import CableLossTable
from application.ports.stage_result_repository import (
    LoadedStageResult,
    MeasurementStage,
)
from application.run_service import (
    RunNotResumable,
    ensure_run_snapshots_are_intact as _ensure_run_snapshots_are_intact,
    has_run_contract,
    load_hardware_config,
)
from application.run_stage_adoption import (
    ExternalStageResultAdoption,
    driver_mode_enabled as _driver_mode_enabled,
    test_frequencies as _test_frequencies,
    validate_imported_cable_loss as _validate_imported_cable_loss,
)
from application.simulation_run import is_simulated_run, reject_simulated_prepared_run
from application.dto.simulation_readings import SimulationReadingsError
from application.dto.measurement_events import (
    MessageEvent,
    ProgressEvent,
    RealtimeDataEvent,
    RecoveryProgressEvent,
)
from application.dto import (
    AmplifierCalibrationInputs,
    AmplifierMeasurementInputs,
    AmplifierMeasurementRequest,
    CableLossMeasurementRequest,
    DriverMappingInput,
    DriverMappingRawPoint,
    DriverMappingTargetPoint,
    DriverPowerMappingRequest,
    MeasurementStatus,
    MeasurementType,
    measurement_result_from_document,
)
from application.dto.calibration_inputs import CalibrationInputSource
from application.dto.resume import (
    CreateResumeTaskRequest,
    DeleteResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    RenameResumeTaskRequest,
    RestartResumeTaskRequest,
)
from application.dto.measurement_requests import (
    StageResultDigest,
    coerce_input_path,
    coerce_stage_digest,
)
from application.ports.cancellation import CancellationToken
from application.resume import formal_publish_intent
from application.resume.management_service import ResumeDiscoveryService, ResumeManagementService
from application.resume.safety_gate import (
    ExplicitContinueOutcome,
    ExplicitContinueRequest,
    ResumePrepareContext,
    ResumeSafetyGate,
    ResumeSafetyGateError,
    ResumeSessionRequest,
    ResumeStartupContext,
    run_cable_loss_resume,
)
from application.run_service import (
    STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION,
    build_stage_config_document_body,
    load_run_configuration,
    verify_stage_task_config_snapshot,
)
from application.ports.resume_store import ResumeStoreError
from domain.configuration.document import RunConfiguration
from domain.measurement.calculations import calculate_cable_losses
from domain.measurement.values import Decibels, Frequency
from domain.models import RunContext
from domain.resume.models import (
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    InterruptionKind,
    PlannedMeasurementGrid,
    ResumeContractError,
    StageTaskIdentity,
    TaskDeliveryStatus,
    driver_mapping_frequency_round_has_distinct_raw_support,
    parse_stage_task_id,
    select_driver_mapping_formal_rounds,
)
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    CABLE_LOSS_INPUT_PATH,
    DRIVER_MAPPING_INPUT_PATH,
    HARDWARE_CONFIG_INPUT_PATH,
    RunStatus,
    StageStatus,
    TERMINAL_RUN_STATUSES,
    TERMINAL_STAGE_STATUSES,
    default_stage_result_path,
    utc_now_iso,
)
from infrastructure.filesystem.paths import (
    DEFAULT_PATHS,
    PathScope,
    PathService,
    is_link_or_junction,
    same_absolute_path,
)
from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore


logger = get_logger(__name__)

# 组合根启动协调与恢复边界的预期业务/存储/文件系统异常元组（不使用宽泛 Exception）。
_RECOVERY_BOUNDARY_ERRORS = (
    AutoTestError,
    ResumeStoreError,
    RunRepositoryError,
    OSError,
    TimeoutError,
    ValueError,
    TypeError,
    KeyError,
    RuntimeError,
)


class _CallbackEventSink:
    """Translate application events to the callback contract used by Qt."""

    def __init__(self, callbacks: dict[str, Any]) -> None:
        self.callbacks = callbacks

    def publish(self, event: Any) -> None:
        if isinstance(event, ProgressEvent) and self.callbacks.get("progress_callback"):
            self.callbacks["progress_callback"](int(event.fraction * 100))
        elif isinstance(event, MessageEvent) and self.callbacks.get("message_callback"):
            self.callbacks["message_callback"](event.message)
        elif isinstance(event, RealtimeDataEvent) and self.callbacks.get("data_callback"):
            self.callbacks["data_callback"](dict(event.data))
        elif isinstance(event, RecoveryProgressEvent) and self.callbacks.get("recovery_progress_callback"):
            self.callbacks["recovery_progress_callback"](event)


def connect_instruments(prepared_run: PreparedRun, *, recorder: Any = None) -> Any:
    """Create the configured hardware port from the run's frozen hardware snapshot.

    ``prepared_run`` 是**唯一**的硬件装配输入：运行标识与仓储契约在这里确认后，
    :func:`application.run_service.load_hardware_config` 按 manifest 登记读取并校验
    SHA-256/大小，且校验与解析消费同一次读取的字节，因此“连的是本次运行的仪器”
    可以被证明，校验后文件被替换也不会改变实际装配内容。

    路径**不接受**任何形式的覆盖：函数没有配置路径参数，调用方无法把任意路径塞进
    硬件装配（D12/D17）。测量工厂同样不解析、也不转发路径，它们只把运行对象交给这个
    入口，因此一次装配中运行契约只确认一次；实际装配只读取一次快照内容，不把守卫
    返回的路径重新打开，也不为同一份快照重复执行 manifest 校验。

    没有运行契约的运行对象在这里明确失败（:class:`RunNotResumable`）：连接仪器只
    接受运行目录内冻结的硬件配置，不存在“用调用方配置路径装配”的旁路。

    仿真运行在解析硬件快照、打开任何 VISA 资源之前被拒绝：标记（或生产默认仿真根
    下的运行目录）证明这次运行只允许使用 :class:`instrument.simulation_port`，
    绝不能按冻结的演示地址连接真实仪器。
    """
    reject_simulated_prepared_run(
        prepared_run,
        default_simulation_roots=(
            DEFAULT_PATHS.simulation_root,
            DEFAULT_PATHS.simulation_resume_root,
        ),
    )
    prepared_run = require_run_contract(prepared_run)
    # 保留运行契约对快照路径、登记与可用性的既有守卫；实际消费仍由仓储对同一次
    # 读取的字节做完整性校验，不能把这里返回的路径重新打开作为装配输入。
    prepared_run.hardware_connection_path()
    hardware_config = load_hardware_config(prepared_run.run_repository, prepared_run.run_id)
    return create_measurement_port(
        hardware_config,
        mode="hardware",
        recorder=recorder,
        recovery_scanner_factory=create_recovery_scanner,
    )


def _measurement_port_close_errors(
    port: Any,
) -> tuple[tuple[BaseException, ...], CleanupRecord | None]:
    """Normalize close results while preserving structured cleanup evidence."""
    close = getattr(port, "close_all", None)
    try:
        result = (
            close(close_rf=True)
            if close is not None
            else getattr(port, "safe_shutdown")()
        )
    except SafetyCleanupError as error:
        return (error,), error.record
    if result is None:
        return (), None
    if isinstance(result, BaseException):
        return (result,), None
    if isinstance(result, CleanupRecord):
        if result.succeeded:
            return (), result
        return (SafetyCleanupError(result),), result
    try:
        items = tuple(result)
    except TypeError:
        return (RuntimeError(f"端口关闭返回了无法判定的结果: {result!r}"),), None
    errors = tuple(
        item if isinstance(item, BaseException) else RuntimeError(str(item))
        for item in items
        if item is not None
    )
    return errors, None


def _close_failed_mock_port(port: Any) -> BaseException | None:
    """关闭 Mock 激活/对齐失败时已创建的仿真端口；失败返回真实错误。"""
    close_all = getattr(port, "close_all", None)
    if close_all is None:
        return RuntimeError("Mock 续测端口缺少关闭入口")
    try:
        result = close_all(close_rf=True)
    except (AutoTestError, OSError, RuntimeError, TypeError, ValueError, LookupError) as error:
        return error
    if result is None:
        return None
    if isinstance(result, BaseException):
        return result
    try:
        items = tuple(result)
    except TypeError:
        return RuntimeError(f"Mock 端口关闭返回无法判定的结果: {result!r}")
    errors = [item for item in items if item is not None]
    if not errors:
        return None
    first = errors[0]
    return first if isinstance(first, BaseException) else RuntimeError(str(first))


def _close_owned_measurement_port(
    port: Any, *, primary: BaseException
) -> tuple[BaseException, ...]:
    """Compensate construction failure without replacing its primary exception.

    A failed close remains owned by the caller: the original exception carries the
    port reference so the worker/coordinator can adopt it into the existing manual
    cleanup registry instead of dropping the only remaining reference.
    """
    try:
        errors, record = _measurement_port_close_errors(port)
    except Exception as error:
        errors, record = (error,), None
    if not errors:
        return ()
    if record is None:
        # Legacy close_all() results do not identify which safety steps ran. Keep
        # those steps unknown instead of claiming they were safely skipped.
        record = CleanupRecord(
            rf_output=CleanupStepStatus.UNKNOWN,
            power_supplies=CleanupStepStatus.UNKNOWN,
            resources=CleanupStepStatus.UNKNOWN,
            failures=tuple(
                FailureRecord("resources", error) for error in errors
            ),
        )
    cleanup_error = SafetyCleanupError(record)
    attach_secondary_error(
        primary,
        "cleanup_error",
        "测量对象构造失败后的仪器清理失败",
        cleanup_error,
    )
    primary.cleanup_record = record  # type: ignore[attr-defined]
    primary.unreleased_port = port  # type: ignore[attr-defined]
    logger.error(
        "测量对象构造失败后的仪器清理也失败: %s",
        "；".join(str(error) or type(error).__name__ for error in errors),
    )
    return errors


def prepare_configuration(
    config_path: str,
    *,
    run_id: str | None = None,
    repository: ConfigurationRepository | None = None,
    paths: PathService | None = None,
    run_repository: Any = None,
    hardware_config: Mapping[str, Any] | None = None,
) -> PreparedRun:
    """Create the ``runs/<run_id>/`` run contract before an instrument is created.

    这是唯一的“创建运行”入口：配置必须通过**完整运行校验**，随后冻结为
    ``runs/<run_id>/`` 运行目录快照（``config.json`` + ``manifest.json`` + 硬件配置
    ``inputs/hardware_config.json``），返回携带运行仓储的 :class:`PreparedRun`。
    需要重新打开既有运行时使用 :func:`load_prepared_run`。

    旧的 ``run_contract=False`` 兼容快照分支（只做阶段预检、不创建运行目录）已在重构
    步骤 A2 删除：没有运行目录就没有 ``PreparedRun``，也就没有可追溯的结果边界，因此
    这里不再提供“只预检不建运行”的路径。

    ``hardware_config`` 省略时会从 ``config_path`` 读取硬件装配所需的原始配置并
    一并冻结，使运行目录自包含，硬件连接不再依赖全局可变配置。
    """
    if repository is None:
        # Compatibility composition for historical callers. New application
        # callers should inject the port implementation at the composition root.
        from infrastructure.config.json_config_repository import JsonConfigurationRepository

        repository = JsonConfigurationRepository()
    loaded = load_for_run(repository, config_path)
    if hardware_config is None:
        hardware_config = _load_hardware_config(config_path)
    # 模拟扫描的设备绑定可以保存用于演示，但绝不能进入真实运行：在创建任何运行目录
    # 之前拒绝，避免冻结一份“看起来可运行、其实对着演示地址”的运行快照。
    _reject_simulated_bindings(hardware_config)
    return create_prepared_run(
        loaded,
        run_id=run_id,
        software_version=environment_version(),
        config_path=Path(config_path),
        paths=paths,
        run_repository=run_repository,
        hardware_config=hardware_config,
    )


class GuiRunPreparation:
    """Composition adapter for :class:`RunPreparationPort`.

    Presentation consumes only the two run-preparation operations. Path services and
    default repository construction stay here at the app composition boundary; the Qt
    composition root injects this adapter instead of importing these functions directly.
    """

    def __init__(self, *, paths: PathService | None = None) -> None:
        self._paths = paths

    def prepare(
        self,
        config_path: str,
        *,
        hardware_config: Mapping[str, Any],
        run_id: str | None = None,
    ) -> PreparedRun:
        return prepare_configuration(
            config_path,
            run_id=run_id,
            paths=self._paths,
            hardware_config=hardware_config,
        )

    def load(
        self,
        run_id: str,
        *,
        config_path: Path | None = None,
    ) -> PreparedRun:
        return load_prepared_run(
            run_id,
            config_path=config_path,
            paths=self._paths,
        )


def _load_hardware_config(config_path: str) -> dict[str, Any]:
    """读取硬件装配所需的原始配置，用于冻结进运行目录。"""
    from infrastructure.config.json_io import load_config_file

    config = load_config_file(config_path)
    if not isinstance(config, dict):
        raise ValueError("硬件配置根节点必须是对象")
    return config


def _reject_simulated_bindings(hardware_config: Mapping[str, Any]) -> None:
    """模拟扫描留下的设备绑定不能用于真实运行。

    这是唯一的硬门禁：``validate_config``/启动器只把模拟绑定标成 warning，允许配置
    加载、保存和启动界面；本函数在创建运行目录之前拒绝，避免冻结一份对着演示地址的
    运行快照。
    """
    issues = simulated_binding_issues(hardware_config)
    if not issues:
        return
    details = "；".join(issue.path for issue in issues)
    raise ConfigurationError(
        "配置中的设备绑定来自模拟扫描，不能连接真实仪器："
        "请用“真实网络扫描”重新获取设备并应用后再连接仪器（"
        + details
        + "）"
    )


def _hardware_config_path(prepared_run: PreparedRun) -> str:
    """返回硬件连接与测量应使用的配置路径（运行契约是唯一来源）。

    统一走 :meth:`PreparedRun.hardware_connection_path` 的校验入口：路径缺失、快照被
    删除或 manifest/SHA-256 不一致时抛出 :class:`RunNotResumable`；不带运行契约的对象
    同样明确失败，绝不回退到调用方传入的全局可变配置。
    """
    return str(require_run_contract(prepared_run).hardware_connection_path())


def require_run_contract(prepared_run: PreparedRun) -> PreparedRun:
    """确认传入对象满足运行契约并返回它；不满足时明确失败。

    “运行契约缺失视为调用错误”：这里不做降级、不猜测输入，也不允许后续步骤在没有
    运行目录的情况下连接硬件。判据只复用唯一实现
    :func:`application.run_service.has_run_contract`，不新写一套检查。
    """
    if not has_run_contract(prepared_run):
        raise RunNotResumable(
            "运行契约缺失：硬件装配与测量必须绑定 runs/<run_id>/ 运行目录"
            "（运行标识、运行目录、运行仓储与冻结快照解析入口）；"
            "请先完成配置并点击“连接仪器”"
        )
    return prepared_run


def _stage_recorder(
    prepared_run: PreparedRun, paths: PathService | None = None
) -> RunStageRecorder:
    """当前运行的阶段记录器；运行契约已校验，运行仓储是唯一写入目标。

    同时注入阶段结果仓库：阶段正式结果写入独立阶段目录，运行目录只保存引用文档，
    解析引用时必须再次加载并校验权威结果（步骤 7）。
    """
    service = paths if paths is not None else DEFAULT_PATHS
    repository = prepared_run.run_repository
    runs_root = getattr(repository, "root", None)
    accounting = (
        FileTerminalAccounting(runs_root) if runs_root is not None else None
    )
    return RunStageRecorder(
        repository,
        prepared_run.context.run_id,
        stage_results=FileStageResultRepository(paths=service),
        accounting=accounting,
    )


def _record_calibration_sources(
    prepared_run: PreparedRun,
    paths: PathService | None,
    measurement_type: MeasurementType,
    *loaded: LoadedStageResult,
) -> None:
    """在连接仪器前登记本次实际消费的校准输入来源。

    来源事实直接取自刚刚完成的同一次加载（阶段、身份、路径、摘要、大小与来源运行），
    不重新读取文件。登记失败会在这里抛出，从而在打开仪器或执行 RF 动作前终止启动。
    """
    sources: tuple[CalibrationInputSource, ...] = tuple(
        calibration_input_source(measurement_type, item) for item in loaded
    )
    _stage_recorder(prepared_run, paths).record_calibration_inputs(sources)


def _load_explicit_stage_result(
    path: Path,
    stage: MeasurementStage,
    paths: PathService | None = None,
    *,
    digest: StageResultDigest | None = None,
    label: str,
) -> LoadedStageResult:
    """按阶段结果仓库加载用户显式选择的阶段文件，并复核选择时的摘要。

    显式路径与 ``run_id`` 无关，因此这里不读运行 manifest、不扫描目录，也不查找
    “最新结果”。阶段目录边界、文件名身份、JSON、正式 DTO、类型与 ``completed``
    状态全部由 :meth:`StageResultRepository.load` 一次校验；给出 ``digest`` 时再核对
    文件在选择之后没有被改动或替换。返回**同一次读取**的结果，调用方应直接用它构造
    输入，而不是按路径二次读取。
    """
    repository = FileStageResultRepository(paths=paths or DEFAULT_PATHS)
    return load_selected_stage_result(
        repository, stage, path, digest=digest, label=label
    )


def build_external_stage_result_adoption(
    paths: PathService | None = None,
) -> ExternalStageResultAdoption:
    """构建外部阶段结果采用用例，集中装配当前结果作用域的依赖。"""
    service = paths or DEFAULT_PATHS
    return ExternalStageResultAdoption(
        stage_results=FileStageResultRepository(paths=service),
        input_reader=LoadedResultInputReader(),
        recorder_factory=lambda prepared_run: _stage_recorder(prepared_run, service),
    )


def _preflight_driver_mapping_inputs(
    prepared_run: PreparedRun,
    input_reader: Any,
    paths: PathService | None,
    *,
    cable_loss_path: Path | None,
    cable_loss_digest: StageResultDigest | None = None,
    before_adoption: Callable[[], None] | None = None,
) -> Mapping[str, Any] | None:
    """在连接仪器前确定驱动映射实际消费的线损输入。

    ``cable_loss_path`` 是页面显式选择的阶段结果文件：先按阶段结果仓库校验边界与
    正式结果契约，并核对选择时的摘要与大小，再按**同一次读取**的结果转成线损文档，
    因此显式选择不受“当前运行是否登记线损阶段”影响，也不会消费被替换的文件。

    步骤 17 起新正式测量链路不再读取运行目录的固定校准输入：省略路径时直接以
    :class:`StageInputUnavailable` 在连接仪器前失败，``verified_result_path()`` 只
    保留给旧数据/迁移，不参与新测量输入。
    """
    if cable_loss_path is None:
        raise StageInputUnavailable(
            "驱动映射测量必须显式选择线损结果文件；"
            "新测量链路不再读取当前运行目录的固定校准输入"
        )
    loaded = _load_explicit_stage_result(
        cable_loss_path,
        MeasurementStage.CABLE_LOSS,
        paths,
        digest=cable_loss_digest,
        label="线损",
    )
    loss_data = input_reader.read_cable_loss_result(loaded.result)
    _validate_imported_cable_loss(
        loss_data,
        frequencies=_test_frequencies(prepared_run),
        consumer="cable_loss",
        driver_enabled=_driver_mode_enabled(prepared_run),
    )
    _validate_imported_cable_loss(
        loss_data,
        frequencies=_test_frequencies(prepared_run),
        consumer="driver_mapping",
        driver_enabled=_driver_mode_enabled(prepared_run),
    )
    if before_adoption is not None:
        before_adoption()
    _stage_recorder(prepared_run, paths).adopt_external_stage_result(
        MeasurementStage.CABLE_LOSS,
        loaded.reference,
        note="采用外部导入的线损结果",
    )
    _record_calibration_sources(
        prepared_run, paths, MeasurementType.DRIVER_POWER_MAPPING, loaded
    )
    return loss_data


def _preflight_amplifier_inputs(
    prepared_run: PreparedRun,
    input_reader: Any,
    paths: PathService | None = None,
    *,
    cable_loss_path: Path | None = None,
    driver_mapping_path: Path | None = None,
    cable_loss_digest: StageResultDigest | None = None,
    driver_mapping_digest: StageResultDigest | None = None,
    amplifier_inputs: AmplifierMeasurementInputs | None = None,
    before_adoption: Callable[[], None] | None = None,
) -> AmplifierCalibrationInputs:
    """在连接仪器前读取并校验主功放的校准输入。

    显式路径（页面选择）是新测量链路的唯一来源：先按阶段结果仓库校验阶段目录边界
    与正式结果契约，并核对选择时的摘要与大小，再用**同一次读取**的正式结果构造输入，
    允许线损与驱动映射来自不同运行。省略线损路径（或驱动模式下省略驱动映射路径）
    时直接以 :class:`StageInputUnavailable` 在连接仪器前失败；``verified_result_path()``
    只保留给旧数据/迁移，不参与新测量输入。驱动模式关闭时不读取驱动映射，因此
    ``driver_mapping_path`` 在该模式下不参与校验。

    返回本次读取到的校准输入：调用方在构造正式输入后继续用它校验目标表与 DUT
    功率扫描计划是否逐点一致，并把同一个对象交给用例，正式测量因此不会重复读取
    同一份文件，也不会消费与预检不同的对象。
    """
    if cable_loss_path is None:
        raise StageInputUnavailable(
            "主功放测量必须显式选择线损结果文件；"
            "新测量链路不再读取当前运行目录的固定校准输入"
        )
    loaded_loss = _load_explicit_stage_result(
        cable_loss_path,
        MeasurementStage.CABLE_LOSS,
        paths,
        digest=cable_loss_digest,
        label="线损",
    )
    loss_data = input_reader.read_cable_loss_result(loaded_loss.result)
    driver_enabled = _driver_mode_enabled(prepared_run)
    driver_mapping = None
    loaded_inputs: list[LoadedStageResult] = [loaded_loss]
    if driver_enabled:
        if driver_mapping_path is None:
            raise StageInputUnavailable(
                "驱动模式下的主功放测量必须显式选择驱动映射结果文件；"
                "新测量链路不再读取当前运行目录的固定校准输入"
            )
        loaded_mapping = _load_explicit_stage_result(
            driver_mapping_path,
            MeasurementStage.DRIVER_MAPPING,
            paths,
            digest=driver_mapping_digest,
            label="驱动映射",
        )
        driver_mapping = input_reader.read_driver_mapping_result(
            loaded_mapping.result
        )
        loaded_inputs.append(loaded_mapping)
    validate_amplifier_calibration_inputs(
        loss_data,
        driver_mapping,
        frequencies=_test_frequencies(prepared_run),
        driver_enabled=driver_enabled,
    )
    _validate_imported_cable_loss(
        loss_data,
        frequencies=_test_frequencies(prepared_run),
        consumer="cable_loss",
        driver_enabled=driver_enabled,
    )
    _validate_imported_cable_loss(
        loss_data,
        frequencies=_test_frequencies(prepared_run),
        consumer="amplifier",
        driver_enabled=driver_enabled,
    )
    effective_inputs = amplifier_inputs
    if effective_inputs is None:
        effective_inputs = AmplifierMeasurementInputs.from_run_configuration(
            prepared_run.configuration
        )
    # 外部映射必须与冻结配置目标网格逐点一致；在登记阶段完成前拒绝不兼容结果。
    driver_targets = require_driver_target_grid(effective_inputs, driver_mapping)
    # 整次运行的扫描点在连接仪器前一次算完：任一频点的目标表缺项或源功率越界都
    # 直接失败，不把“第一个频点已上电扫描”的半成品留给运行目录。
    plan_amplifier_run_points(
        effective_inputs,
        loss_table=CableLossTable.from_mapping(
            loss_data["cable_losses"], source="线损输入"
        ),
        driver_targets=driver_targets,
    )
    if before_adoption is not None:
        before_adoption()
    recorder = _stage_recorder(prepared_run, paths)
    recorder.adopt_external_stage_result(
        MeasurementStage.CABLE_LOSS,
        loaded_loss.reference,
        note="采用外部导入的线损结果",
    )
    if driver_enabled:
        if len(loaded_inputs) != 2:
            raise StageInputUnavailable("驱动模式下缺少已校验的驱动映射结果")
        recorder.adopt_external_stage_result(
            MeasurementStage.DRIVER_MAPPING,
            loaded_inputs[1].reference,
            note="采用外部导入的驱动映射结果",
        )
    # 只有阶段采用成功后才写入“本次消费来源”；登记失败不会留下未采用的审计输入。
    _record_calibration_sources(
        prepared_run, paths, MeasurementType.AMPLIFIER, *loaded_inputs
    )
    return AmplifierCalibrationInputs(
        loss_data=loss_data,
        driver_mapping=driver_mapping,
    )


def _input_reader_for(repository: Any) -> Any:
    """构建只接受显式路径的测量输入读取器。

    无路径兼容读取已在重构步骤 B3 删除：所有运行都必须显式提供路径，输入读取
    不再回退到按时间扫描的“最新结果”。
    """
    return ResultInputReader(repository)


def _request_kwargs(
    prepared_run: PreparedRun,
    callbacks: dict[str, Any],
    *,
    cable_loss_path: Path | None = None,
    driver_mapping_path: Path | None = None,
    cable_loss_digest: StageResultDigest | None = None,
    driver_mapping_digest: StageResultDigest | None = None,
) -> dict[str, Any]:
    """Build the shared request inputs at the application composition boundary.

    阶段记录器与自动归档是运行契约的组成部分：运行契约已校验，因此这里**无条件**
    装配，不再有“没有运行就没有阶段记录/交付产物”的分支。

    ``cable_loss_path`` / ``driver_mapping_path`` 是页面显式选择的阶段结果文件
    （步骤 13）。它们与 ``run_id`` 无关，调用方必须原样给出；工厂已在连接仪器前用
    :func:`coerce_input_path` 校验过类型与空值。``*_digest`` 是选择那一刻的文件事实，
    随请求交给用例，使绕过组装层直接构造请求的调用方同样能复核文件未被替换。
    """
    port = callbacks.get("measurement_port")
    if port is None:
        raise ValueError("应用测量请求必须显式包含 measurement_port")
    paths = callbacks.get("paths") or DEFAULT_PATHS
    repository = callbacks.get("result_repository") or FileMeasurementResultRepository(paths=paths)
    run_repository = prepared_run.run_repository
    # CSV 与测试报告都落到当前运行的 artifacts/ 下，是唯一权威归档入口。
    # 生产注入不再附带 FileStageArtifactRepository 阶段目录 sidecar 写入仓库，
    # 避免同一阶段结果同时生成运行目录与阶段目录两份产物。
    from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

    def _resume_store_factory(run_id: str):
        db_path = run_repository.layout(run_id).resume_store_path
        return SqliteResumeStore.for_production(db_path, create_schema=False)

    archival_service = ResultArchivalService(
        runs=run_repository,
        generator=ArchiveArtifactGenerator(run_repository),
        resume_store_factory=_resume_store_factory,
    )
    return {
        "configuration": prepared_run.configuration,
        "context": prepared_run.context,
        "run_directory": Path(prepared_run.run_directory),
        "measurement_port": port,
        # 安全清理通过 application 端口注入：application 不导入具体设备 flow。
        "safety_cleanup": callbacks.get("safety_cleanup") or SafetyCleanupAdapter(port),
        "event_sink": callbacks.get("event_sink"),
        "cleanup_events": callbacks.get("cleanup_events")
        or FileCleanupEvents(Path(prepared_run.run_directory).parent),
        "cancellation_token": callbacks.get("cancellation_token"),
        "result_repository": repository,
        # 所有运行只接受显式输入路径；无路径兼容读取已在步骤 B3 删除。
        "input_reader": callbacks.get("input_reader") or _input_reader_for(repository),
        # 页面显式选择的校准输入来源（步骤 13）；与运行身份无关。
        "cable_loss_path": cable_loss_path,
        "driver_mapping_path": driver_mapping_path,
        # 选择时的文件事实：用例侧同样可以复核，防止绕过组装层时消费被替换的文件。
        "cable_loss_digest": cable_loss_digest,
        "driver_mapping_digest": driver_mapping_digest,
        # 正式结果写入独立阶段目录，运行目录只登记引用（步骤 7）。
        "stage_result_repository": (
            callbacks.get("stage_result_repository")
            or FileStageResultRepository(paths=paths)
        ),
        # S4.2：新阶段任务不再默认注入阶段目录 sidecar 写入仓库；CSV/报告统一由
        # archival_service（ResultArchivalService + ArchiveArtifactGenerator）落到
        # runs/<run_id>/artifacts/ 并登记 manifest ArtifactRecord。
        "stage_artifact_repository": callbacks.get("stage_artifact_repository"),
        "stage_recorder": _stage_recorder(prepared_run, paths),
        "archival_service": archival_service,
        "safety_options": {
            "owns_measurement_port": bool(callbacks.get("owns_measurement_port", False)),
            "close_rf_on_cleanup": True,
            "power_cleanup_required": True,
        },
    }


def _resume_stage_grid(
    configuration: Any, stage: str, stage_task_id: str
) -> PlannedMeasurementGrid:
    """按冻结配置构造目标阶段任务计划网格（与 S2.2/S2.3/S2.4 服务侧同源公式）。"""
    freqs = tuple(float(value) for value in configuration.test_plan.frequencies)
    if stage == "cable_loss":
        return PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=freqs,
            paths=("path1", "path2"),
        )
    if stage == "driver_mapping":
        from application.measurements.driver_mapping import _service_config
        from application.measurements.driver_mapping_service import (
            DriverPowerMappingService,
        )

        targets = tuple(
            item.dbm
            for item in DriverPowerMappingService._target_powers(_service_config(configuration))
        )
        return PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=freqs,
            target_inputs_dbm=targets,
        )
    if stage == "amplifier":
        from application.measurements.amplifier_scan_plan import planned_amplifier_grid

        inputs = AmplifierMeasurementInputs.from_run_configuration(configuration)
        return planned_amplifier_grid(inputs, stage_task_id)
    raise ValueError(f"未知阶段 {stage!r}，无法构造阶段任务网格")


def _stage_source_reference_path(stage: str) -> str:
    mapping = {
        "cable_loss": CABLE_LOSS_INPUT_PATH,
        "driver_mapping": DRIVER_MAPPING_INPUT_PATH,
        "amplifier": AMPLIFIER_RESULT_PATH,
    }
    value = mapping.get(stage)
    if value:
        return value
    fallback = default_stage_result_path(stage)
    if fallback:
        return fallback
    raise ValueError(f"阶段 {stage} 没有固定正式结果引用路径")


def _resume_archival_service(
    run_repository: Any,
    stage_results: Any,
    stage_recorder: Any,
) -> ResultArchivalService:
    """S4.2 唯一权威归档服务：CSV/报告只落 ``runs/<run_id>/artifacts/``。"""
    return ResultArchivalService(
        runs=run_repository,
        generator=ArchiveArtifactGenerator(run_repository),
        resume_store_factory=lambda rid: open_resume_store(run_repository, rid),
        stage_results=stage_results,
        stage_recorder=stage_recorder,
    )


def _read_calibration_body_for_resume(
    paths: PathService,
    stage: str,
    *,
    cable_loss_path: Path | None,
) -> bytes | None:
    """读取本阶段要冻结的校准正式正文原始字节（正文而非路径引用文档）。"""
    if stage == "cable_loss":
        return None
    if cable_loss_path is None:
        raise ValueError(f"阶段 {stage} 创建断点续测存档需要显式线损校准输入路径")
    stage_results = FileStageResultRepository(paths=paths)
    loaded = stage_results.load(MeasurementStage.CABLE_LOSS, Path(cable_loss_path))
    if loaded.raw_bytes is None:
        return loaded.reference.path.read_bytes()
    return bytes(loaded.raw_bytes)


def _ensure_resume_stage_task(
    prepared_run: PreparedRun,
    paths: PathService,
    stage: str,
    *,
    cable_loss_path: Path | None = None,
) -> tuple[SqliteResumeStore, str, PlannedMeasurementGrid]:
    """按 ``stage_task_id={run_id}:{stage}`` 幂等确保独立阶段任务行与冻结正文。

    已存在的任务行不重复创建、不覆盖冻结正文；新任务行同事务写入冻结配置/校准正文。
    只在生产组合根显式开启 ``enable_resume_archive`` 时调用。
    """
    run_repository = prepared_run.run_repository
    run_id = prepared_run.context.run_id
    stage_task_id = f"{run_id}:{stage}"
    db_path = Path(run_repository.layout(run_id).resume_store_path)
    store = SqliteResumeStore.for_production(db_path, create_schema=True)
    presence = store.read_stage_task_presence(stage_task_id)
    if presence.get("retired"):
        raise ResumeStoreError(
            f"阶段任务身份已删除并受墓碑保护，拒绝复用: {stage_task_id}",
            stage_task_id=stage_task_id,
            operation="create_task",
            reason_code="stage_task_id_retired",
        )
    if not presence.get("exists"):
        config_body = build_stage_config_document_body(
            run_repository.read_config(run_id),
            run_repository.read_run_json(run_id, HARDWARE_CONFIG_INPUT_PATH),
        )
        documents = [
            FrozenDocument(
                stage_task_id=stage_task_id,
                kind=FrozenDocumentKind.CONFIG,
                schema_version=STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION,
                body=config_body,
            )
        ]
        cal_body = _read_calibration_body_for_resume(
            paths, stage, cable_loss_path=cable_loss_path
        )
        if cal_body is not None:
            documents.append(
                FrozenDocument(
                    stage_task_id=stage_task_id,
                    kind=FrozenDocumentKind.CALIBRATION,
                    schema_version="1.0",
                    body=cal_body,
                )
            )
        grid = _resume_stage_grid(prepared_run.configuration, stage, stage_task_id)
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, stage),
                grid=grid,
                created_at=utc_now_iso(),
                frozen_documents=tuple(documents),
            )
        )
    else:
        grid = store.read_formal_publish_snapshot(stage_task_id)["grid"]
    return store, stage_task_id, grid


def _prepare_resume_options(
    prepared_run: PreparedRun,
    paths: PathService | None,
    stage: str,
    *,
    cable_loss_path: Path | None = None,
    session_ownership: Any = None,
) -> dict[str, Any]:
    resolved_paths = paths or DEFAULT_PATHS
    store, stage_task_id, grid = _ensure_resume_stage_task(
        prepared_run, resolved_paths, stage, cable_loss_path=cable_loss_path
    )
    run_repository = prepared_run.run_repository
    run_id = prepared_run.context.run_id
    stage_results = FileStageResultRepository(paths=resolved_paths)
    real_recorder = RunStageRecorder(
        run_repository, run_id, stage_results=stage_results
    )
    recorder_adapter = _ResumeStageRecorderAdapter(
        real_recorder, run_repository, run_id
    )
    ownership = session_ownership or create_resume_session_ownership(
        run_repository=run_repository
    )
    return {
        "store": store,
        "stage_task_id": stage_task_id,
        "grid": grid,
        "ownership": ownership,
        "run_repository": run_repository,
        "stage_results": stage_results,
        "stage_recorder": recorder_adapter,
        "archival_service": _resume_archival_service(
            run_repository, stage_results, real_recorder
        ),
    }


def _wrap_cable_loss_idempotent_refresh(use_case: Any) -> None:
    """S2.2-N2：幂等重复点提交后让服务可见路径视图立即回到库内首次确认值。

    不改动 ``CableLossService.commit_path_point`` 本体：仅在生产组合根开启续测存档
    时包装实例级 ``commit_path_point``，当 ``idempotent_duplicate=True`` 时调用既有
    ``_refresh_losses_from_committed`` 以持久点重建内存路径字典。
    """
    service = use_case._service
    original_commit = service.commit_path_point

    def commit_path_point(*args: Any, **kwargs: Any) -> Any:
        result = original_commit(*args, **kwargs)
        if result is not None and bool(getattr(result, "idempotent_duplicate", False)):
            service._refresh_losses_from_committed()
        return result

    service.commit_path_point = commit_path_point


def _mock_cable_loss_alignment_rejection(
    message: str, stage_task_id: str | None
) -> ResumeSafetyGateError:
    return ResumeSafetyGateError(
        message,
        stage_task_id=stage_task_id,
        reason_code="simulation_frozen_readings_invalid",
        blocking_reasons=("simulation_frozen_readings_invalid",),
    )


def _align_mock_cable_loss_port_under_lease(
    use_case: Any,
    *,
    prepared_run: Any,
    paths: Any,
    store: Any,
    stage_task_id: str,
    grid: Any,
    lease: Any,
) -> None:
    """Mock 线损开测前在同一租约内重读核对冻结事实并对齐仿真游标。

    仅在调用方（Mock 线损工厂）显式传入受控持久根上下文时执行。重连本身不猜测
    位置；安全门或同一尝试已对齐/消费到相同位置的端口不得二次重置，路径 2 是否
    确认仍由用例预检决定，本入口绝不注入确认值。
    """
    from instrument.simulation_port import SimulationRunPort

    if not bool(getattr(lease, "held", False)):
        raise _mock_cable_loss_alignment_rejection(
            "Mock 线损开测前租约未持有，拒绝核对冻结事实并对齐端口",
            stage_task_id,
        )
    run_id = str(getattr(use_case, "run_id", "") or "")
    prepared_run_id = str(
        getattr(getattr(prepared_run, "context", None), "run_id", "")
        or getattr(prepared_run, "run_id", "")
    )
    try:
        parsed_run_id, parsed_stage = parse_stage_task_id(stage_task_id)
    except (ResumeContractError, ValueError, TypeError) as error:
        raise _mock_cable_loss_alignment_rejection(
            f"Mock 线损阶段任务标识非法: {stage_task_id!r}",
            stage_task_id,
        ) from error
    if (
        not run_id
        or run_id != prepared_run_id
        or parsed_run_id != run_id
        or parsed_stage != "cable_loss"
        or stage_task_id != f"{run_id}:cable_loss"
    ):
        raise _mock_cable_loss_alignment_rejection(
            "Mock 线损阶段任务身份与当前仿真运行不一致，拒绝开测",
            stage_task_id,
        )
    repository = getattr(prepared_run, "run_repository", None)
    if repository is None:
        raise _mock_cable_loss_alignment_rejection(
            "Mock 线损缺少运行仓储，无法核对冻结读数",
            stage_task_id,
        )
    try:
        scope = _controlled_mock_scope_for_run(prepared_run, paths)
    except (
        ConfigurationError,
        OSError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as error:
        raise _mock_cable_loss_alignment_rejection(
            f"Mock 线损受控根/标记核对失败，拒绝开测: {error}",
            stage_task_id,
        ) from error
    if scope is None:
        raise _mock_cable_loss_alignment_rejection(
            "Mock 线损必须绑定受控持久根与已登记仿真标记，拒绝开测",
            stage_task_id,
        )
    try:
        layout = repository.layout(run_id)
        store_path = getattr(store, "path", None)
        if store_path is not None and not same_absolute_path(
            Path(store_path), Path(layout.resume_store_path)
        ):
            raise ValueError("续测库路径与当前运行容器不一致")
        _ensure_run_snapshots_are_intact(prepared_run)
        verify_stage_task_config_snapshot(repository, store, stage_task_id)
        presence = store.read_stage_task_presence(stage_task_id)
        if not presence.get("exists") or presence.get("retired"):
            raise ValueError("阶段任务不存在或已受墓碑保护")
        detail = store.load_task(stage_task_id)
        summary = detail.summary
        if (
            summary.identity.run_id != run_id
            or summary.identity.stage != "cable_loss"
            or summary.identity.stage_task_id != stage_task_id
            or summary.progress.stage_task_id != stage_task_id
        ):
            raise ValueError("阶段任务身份与当前运行/阶段不一致")
        if not isinstance(grid, PlannedMeasurementGrid):
            raise ValueError("缺少有效的阶段任务计划网格")
        expected_frequencies = tuple(
            float(value) for value in prepared_run.configuration.test_plan.frequencies
        )
        if (
            grid.stage_task_id != stage_task_id
            or grid.stage != "cable_loss"
            or tuple(float(value) for value in grid.frequencies) != expected_frequencies
            or len(grid.paths) != 2
            or set(grid.paths) != {"path1", "path2"}
        ):
            raise ValueError("阶段任务计划网格与冻结配置不一致")
        if summary.progress.planned_points_total != grid.planned_points_total:
            raise ValueError("阶段任务计划点数与存档进度不一致")
        loaded = _load_mock_frozen_readings_for_run(
            repository,
            run_id,
            paths=scope,
            expected_frequencies_ghz=expected_frequencies,
        )
        loaded_cable = loaded.get(MeasurementType.CABLE_LOSS)
        if loaded_cable is None:
            raise ValueError("缺少冻结线损读数快照")
        port = use_case.inst_ctrl
        if not isinstance(port, SimulationRunPort):
            raise ValueError("Mock 线损端口不是仿真运行端口，拒绝对齐")
        if port.closed:
            raise ValueError("仿真端口已关闭，拒绝对齐")
        if port.readings.get(MeasurementType.CABLE_LOSS) != loaded_cable.readings:
            raise ValueError("仿真端口冻结读数与容器冻结快照不一致")
        markers = summary.progress.markers
        probe = SimulationRunPort({MeasurementType.CABLE_LOSS: loaded_cable.readings})
        probe.activate(MeasurementType.CABLE_LOSS)
        expected_next = probe.align_cable_loss(
            completed_path_frequencies=markers.completed_path_frequencies,
            completed_paths=markers.completed_paths,
        )
    except (
        ConfigurationError,
        ResumeStoreError,
        ResumeContractError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
    ) as error:
        raise _mock_cable_loss_alignment_rejection(
            f"Mock 线损冻结事实/任务进度核对失败，拒绝开测: {error}",
            stage_task_id,
        ) from error
    if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
        return
    if markers.is_grid_complete(grid):
        return
    if port.active_stage is None:
        try:
            port.activate(MeasurementType.CABLE_LOSS)
        except (ConfigurationError, OSError, ValueError, TypeError) as error:
            raise _mock_cable_loss_alignment_rejection(
                f"Mock 线损端口激活失败，拒绝开测: {error}",
                stage_task_id,
            ) from error
    if port.active_stage is not MeasurementType.CABLE_LOSS:
        raise _mock_cable_loss_alignment_rejection(
            f"仿真端口当前阶段为 {port.active_stage!r}，不能对齐线损游标",
            stage_task_id,
        )
    current_index = int(port.cable_index)
    if current_index == expected_next:
        return
    if current_index != 0:
        raise _mock_cable_loss_alignment_rejection(
            f"仿真线损端口游标 {current_index} 与已提交进度 {expected_next} 不一致，"
            "拒绝猜测或重置",
            stage_task_id,
        )
    if expected_next == 0:
        return
    try:
        port.align_cable_loss(
            completed_path_frequencies=markers.completed_path_frequencies,
            completed_paths=markers.completed_paths,
        )
    except (ConfigurationError, OSError, ValueError, TypeError) as error:
        raise _mock_cable_loss_alignment_rejection(
            f"Mock 线损续测游标无法按冻结序列对齐，拒绝开测: {error}",
            stage_task_id,
        ) from error


def _wrap_resume_method_with_lease(
    use_case: Any,
    method_name: str,
    *,
    ownership: Any,
    run_id: str,
    store: Any,
    stage_task_id: str,
    grid: Any = None,
    mock_prepared_run: Any = None,
    mock_paths: Any = None,
) -> None:
    """让续测用例的测量入口在持有 S1.4b 租约时执行（调用方已持租约则直接复用）。"""
    original = getattr(use_case, method_name)
    if not callable(original):
        return

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        external_lease = kwargs.pop("_resume_lease", None)
        if external_lease is not None and getattr(external_lease, "held", False):
            lease_cm: AbstractContextManager[Any] = _NullLeaseContext(external_lease)
        else:
            lease_cm = ownership.session(run_id, store)
        with lease_cm as lease:
            previous_lease = use_case._lease
            previous_coord_lease = use_case._interruptions.lease
            use_case._lease = lease
            use_case._interruptions.lease = lease
            clean = False
            try:
                if (
                    method_name == "measure_all_frequencies"
                    and mock_prepared_run is not None
                    and mock_paths is not None
                ):
                    _align_mock_cable_loss_port_under_lease(
                        use_case,
                        prepared_run=mock_prepared_run,
                        paths=mock_paths,
                        store=store,
                        stage_task_id=stage_task_id,
                        grid=grid,
                        lease=lease,
                    )
                result = original(*args, **kwargs)
                clean = True
                return result
            finally:
                use_case._lease = previous_lease
                use_case._interruptions.lease = previous_coord_lease
                open_map = getattr(lease, "_open_attempts", None) or {}
                if (
                    clean
                    and getattr(lease, "held", False)
                    and stage_task_id in open_map
                ):
                    try:
                        lease.close_attempt(
                            stage_task_id, kind=InterruptionKind.NORMAL_EXIT
                        )
                    except (ResumeStoreError, OSError, ValueError) as close_error:
                        logger.warning(
                            "正常等待边界关闭测量尝试失败 stage_task_id=%s: %s",
                            stage_task_id,
                            close_error,
                        )

    setattr(use_case, method_name, wrapped)


class _NullLeaseContext(AbstractContextManager[Any]):
    def __init__(self, lease: Any) -> None:
        self._lease = lease

    def __enter__(self) -> Any:
        return self._lease

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


def _simulation_roots_for_paths(paths: Any) -> tuple[Path, ...]:
    """按显式作用域推导受控仿真根（旧临时根 + 持久续测根，均不含 ``runs`` 层）。

    仿真 worker 注入的 ``paths`` 可能是 ``PathService.simulation_paths`` 或
    ``PathService.simulation_resume_paths``；正式路径服务则同时派生旧临时根与持久根。
    不再根据目录名推断作用域，正规数据根即使同名也保持正规根语义。
    """
    if isinstance(paths, PathService):
        if paths.scope is PathScope.SIMULATION:
            return (
                Path(paths.root).resolve(),
                Path(paths.simulation_resume_root).resolve(),
            )
        if paths.scope is PathScope.SIMULATION_RESUME:
            return (
                Path(paths.simulation_root).resolve(),
                Path(paths.root).resolve(),
            )
        return (
            Path(paths.simulation_root).resolve(),
            Path(paths.simulation_resume_root).resolve(),
        )
    if isinstance(paths, (tuple, list)):
        return tuple(Path(item).resolve() for item in paths)
    if paths is not None:
        return (Path(paths).resolve(),)
    return (
        Path(DEFAULT_PATHS.simulation_root).resolve(),
        Path(DEFAULT_PATHS.simulation_resume_root).resolve(),
    )


def _simulation_root_for_paths(paths: Any) -> Path:
    """兼容旧调用方：返回第一个受控仿真根。"""
    return _simulation_roots_for_paths(paths)[0]


def _is_simulated_prepared_run(prepared_run: Any, paths: Any = None) -> bool:
    """用权威 ``application.simulation_run.is_simulated_run`` 判定一次性仿真运行。

    与 ``load_prepared_run`` / ``connect_instruments`` 的仿真守卫同一判据：运行目录位于
    仿真根下或 manifest 已登记 ``inputs/simulation.json`` 标记；标记损坏时由上游失败关闭。
    """
    repository = getattr(prepared_run, "run_repository", None)
    run_id = (
        getattr(getattr(prepared_run, "context", None), "run_id", None)
        or getattr(prepared_run, "run_id", None)
    )
    run_dir = getattr(prepared_run, "run_directory", None)
    sim_roots = _simulation_roots_for_paths(paths)
    if run_dir is not None:
        resolved_run = Path(run_dir).resolve()
        for sim_root in sim_roots:
            try:
                if resolved_run.is_relative_to(sim_root.resolve()):
                    return True
            except (OSError, RuntimeError, ValueError):
                continue
    if repository is not None and callable(getattr(repository, "layout", None)):
        layout = repository.layout(run_id)
        if not Path(layout.manifest_path).is_file():
            # 纯内存/未落盘 run_id（无 manifest 文件）不可能有已登记仿真标记。
            return False
    return bool(
        is_simulated_run(
            repository,
            run_id,
            run_directory=run_dir,
            default_simulation_roots=sim_roots,
        )
    )


def _simulation_root_has_container(default_simulation_root: Path, run_id: str) -> bool:
    """判断受控仿真根 ``<root>/runs/<run_id>`` 是否存在真实仿真容器目录。"""
    if not run_id or Path(run_id).name != run_id or "/" in run_id or "\\" in run_id:
        return False
    root_resolved = Path(default_simulation_root).resolve()
    candidate = (root_resolved / "runs" / run_id).resolve()
    return candidate.is_dir() and candidate.is_relative_to(root_resolved)


def _simulation_roots_have_container(simulation_roots: tuple[Path, ...], run_id: str) -> bool:
    return any(_simulation_root_has_container(root, run_id) for root in simulation_roots)


def _simulation_resume_scope_for_paths(paths: Any) -> PathService:
    """返回并校验持久可续测 Mock 根作用域路径服务（受控根）。"""
    if isinstance(paths, PathService):
        return paths.require_isolated_simulation_resume()
    if paths is not None:
        return PathService(paths).require_isolated_simulation_resume()
    return DEFAULT_PATHS.require_isolated_simulation_resume()


def _controlled_mock_scope_for_run(
    prepared_run: Any, paths: Any = None
) -> PathService | None:
    """返回受控持久根作用域；非受控 Mock 返回 None，身份/混根错误失败关闭。"""
    from application.simulation_run import read_simulation_marker

    repository = getattr(prepared_run, "run_repository", None)
    run_id = (
        getattr(getattr(prepared_run, "context", None), "run_id", None)
        or getattr(prepared_run, "run_id", None)
    )
    run_dir_raw = getattr(prepared_run, "run_directory", None)
    if repository is None or not run_id or run_dir_raw is None or paths is None:
        return None
    scope = _simulation_resume_scope_for_paths(paths)
    expected_runs_root = scope.simulation_resume_runs_root
    repo_root = getattr(repository, "root", None)
    if repo_root is None or not same_absolute_path(repo_root, expected_runs_root):
        return None
    run_dir = Path(run_dir_raw)
    if is_link_or_junction(run_dir):
        raise RunNotResumable(
            f"Mock 运行目录不能是符号链接或目录联接: {run_dir}"
        )
    try:
        resolved_run = run_dir.resolve()
    except (OSError, RuntimeError) as error:
        raise RunNotResumable(f"无法解析 Mock 运行目录: {run_dir}") from error
    expected_resolved = expected_runs_root.resolve()
    inside_persistent = (
        same_absolute_path(run_dir.parent, expected_runs_root)
        and resolved_run.parent == expected_resolved
        and resolved_run.is_relative_to(expected_resolved)
    )
    manifest_path = Path(repository.layout(run_id).manifest_path)
    marker = None
    if manifest_path.is_file():
        marker = read_simulation_marker(repository, run_id)
    if marker is None:
        if inside_persistent:
            raise RunNotResumable(
                f"持久 Mock 根下的运行 {run_id} 缺少已登记的仿真标记，拒绝按正式或 Mock 续测处理"
            )
        return None
    if not inside_persistent:
        return None
    return scope


def _load_mock_frozen_readings_for_run(
    run_repository: Any,
    run_id: str,
    *,
    paths: Any,
    expected_frequencies_ghz: Any = None,
) -> dict[MeasurementType, Any]:
    """按显式受控持久根读取并核对 Mock 容器冻结读数，拒绝混根与越界。"""
    from app.simulation_runtime import load_frozen_simulation_readings

    scope = _simulation_resume_scope_for_paths(paths)
    repo_root = getattr(run_repository, "root", None)
    if repo_root is None:
        raise ConfigurationError(
            "Mock 续测必须绑定受控持久根运行仓储；拒绝从其它运行根读取冻结读数"
        )
    scope.require_controlled_simulation_resume_runs_root(repo_root)
    expected_runs_root = scope.simulation_resume_runs_root
    run_id = str(run_id or "")
    if not run_id or Path(run_id).name != run_id or "/" in run_id or "\\" in run_id:
        raise ConfigurationError(f"非法 Mock 运行标识: {run_id!r}")
    layout = run_repository.layout(run_id)
    run_directory = Path(layout.run_directory)
    if is_link_or_junction(run_directory):
        raise ConfigurationError(
            f"Mock 运行 {run_id} 容器不能是符号链接或目录联接，拒绝跨根命中"
        )
    try:
        resolved_run = run_directory.resolve()
    except (OSError, RuntimeError) as error:
        raise ConfigurationError(f"无法解析 Mock 运行容器: {run_directory}") from error
    expected_resolved = expected_runs_root.resolve()
    if (
        not same_absolute_path(run_directory.parent, expected_runs_root)
        or resolved_run.parent != expected_resolved
        or not resolved_run.is_relative_to(expected_resolved)
    ):
        raise ConfigurationError(
            f"Mock 运行 {run_id} 不在受控持久根容器内，拒绝跨根命中"
        )
    return load_frozen_simulation_readings(
        run_repository,
        run_id,
        expected_frequencies_ghz=expected_frequencies_ghz,
    )


def _is_simulated_container_repository(
    repository: Any, run_id: str, default_simulation_root: Path
) -> bool:
    """对已知 ``run_id`` 的运行容器做仿真判据核验（供生产续测三入口失败关闭使用）。

    容器 ``manifest`` 文件不存在（例如纯内存 store 或未落盘 ``run_id``）时返回 ``False``，
    交由既有 B6/库不存在分支报告原有错误；目录或已登记仿真标记判据完全复用权威
    ``is_simulated_run``（使用本容器自身 ``run_directory``）；manifest 存在但损坏、或
    已登记仿真标记校验失败时向上抛出异常，由调用方失败关闭。
    """
    if repository is None or not callable(getattr(repository, "load_manifest", None)):
        return False
    run_dir = None
    if callable(getattr(repository, "layout", None)):
        layout = repository.layout(run_id)
        run_dir = layout.run_directory
        if not Path(layout.manifest_path).is_file():
            return False
    return bool(
        is_simulated_run(
            repository,
            run_id,
            run_directory=run_dir,
            default_simulation_roots=(
                default_simulation_root
                if isinstance(default_simulation_root, (tuple, list))
                else (Path(default_simulation_root),)
            ),
        )
    )


def _bind_resume_use_case_lease_calls(
    use_case: Any,
    options: dict[str, Any],
    *,
    is_cable_loss: bool = False,
    mock_prepared_run: Any = None,
    mock_paths: Any = None,
) -> Any:
    if is_cable_loss:
        _wrap_cable_loss_idempotent_refresh(use_case)
    names = ["measure_all_frequencies"]
    if is_cable_loss:
        names.extend(["continue_to_step2", "finish_pending_stop"])
    for name in names:
        _wrap_resume_method_with_lease(
            use_case,
            name,
            ownership=options["ownership"],
            run_id=use_case.run_id,
            store=options["store"],
            stage_task_id=options["stage_task_id"],
            grid=options.get("grid"),
            mock_prepared_run=mock_prepared_run,
            mock_paths=mock_paths,
        )
    return use_case


def create_cable_loss_measurement(
    *,
    prepared_run: PreparedRun,
    enable_resume_archive: bool = False,
    **callbacks: Any,
) -> Any:
    """装配线损测量用例：运行契约是唯一权威。

    硬件配置一律来自 ``prepared_run`` 的冻结快照，没有第二个配置来源：本函数不解析、
    也不接收硬件配置路径，端口由 :func:`connect_instruments` 按运行快照装配（D12）。

    ``enable_resume_archive`` 由生产组合根显式注入为 ``True`` 时，对非仿真正式
    ``PreparedRun`` 按 ``{run_id}:cable_loss`` 创建/复用阶段任务存档并显式传入
    ``resume_store``、``stage_task_id``、``grid`` 与事件/停机依赖；默认 ``False`` 保持
    旧调用方行为不变。一次性仿真运行（``is_simulated_run``）复用同一工厂、用例、阶段
    记录与归档契约流程，但不建立真实设备续测 SQLite 租约存档，避免仿真回放时序失真
    或仿真结果成为真实设备续测依据。
    """
    prepared_run = require_run_contract(prepared_run)
    mock_scope = (
        _controlled_mock_scope_for_run(
            prepared_run, callbacks.get("paths")
        )
        if enable_resume_archive
        else None
    )
    if mock_scope is not None:
        # 受控持久 Mock 根启用线损断点存档：容器自包含冻结配置、校准与读数快照，
        # 重建测量前按受控根与运行标记核对三份冻结读数，只使用调用方注入的仿真端口，
        # 绝不打开任何真实仪器。
        _ensure_run_snapshots_are_intact(prepared_run)
        _load_mock_frozen_readings_for_run(
            prepared_run.run_repository,
            prepared_run.context.run_id,
            paths=mock_scope,
            expected_frequencies_ghz=tuple(
                float(value)
                for value in prepared_run.configuration.test_plan.frequencies
            ),
        )
        resume_options = _prepare_resume_options(
            prepared_run,
            mock_scope,
            "cable_loss",
            session_ownership=callbacks.get("session_ownership"),
        )
        callbacks["paths"] = mock_scope
        callbacks.update(
            run_id=prepared_run.context.run_id,
            run_directory=prepared_run.run_directory,
        )
        callbacks["owns_measurement_port"] = False
        callbacks.setdefault(
            "result_repository", FileMeasurementResultRepository(paths=mock_scope)
        )
        callbacks.setdefault("event_sink", _CallbackEventSink(callbacks))
        request_overrides = {
            "stage_recorder": resume_options["stage_recorder"],
            "archival_service": resume_options["archival_service"],
        }
        request = CableLossMeasurementRequest(
            **{
                **_request_kwargs(prepared_run, callbacks),
                **request_overrides,
            }
        )
        use_case = CableLossUseCase(
            request,
            sleep_fn=callbacks.get("sleep_fn"),
            resume_store=resume_options["store"],
            stage_task_id=resume_options["stage_task_id"],
            grid=resume_options["grid"],
            lease=callbacks.get("resume_lease"),
            session_ownership=resume_options["ownership"],
        )
        return _bind_resume_use_case_lease_calls(
            use_case,
            resume_options,
            is_cable_loss=True,
            mock_prepared_run=prepared_run,
            mock_paths=mock_scope,
        )
    callbacks.update(
        run_id=prepared_run.context.run_id,
        run_directory=prepared_run.run_directory,
        paths=callbacks.get("paths"),
    )
    owned_port = callbacks.get("measurement_port") is None
    try:
        # 运行固定使用运行目录内冻结的硬件配置；连接仪器前分别按领域和硬件两套
        # 职责校验冻结快照，避免用被篡改或损坏的快照打开仪器。
        _ensure_run_snapshots_are_intact(prepared_run)
        resume_options = None
        request_overrides: dict[str, Any] = {}
        if (
            enable_resume_archive
            and isinstance(prepared_run, PreparedRun)
            and not _is_simulated_prepared_run(prepared_run, callbacks.get("paths"))
        ):
            resume_options = _prepare_resume_options(
                prepared_run,
                callbacks.get("paths"),
                "cable_loss",
                session_ownership=callbacks.get("session_ownership"),
            )
            request_overrides["stage_recorder"] = resume_options["stage_recorder"]
            request_overrides["archival_service"] = resume_options["archival_service"]
        if owned_port:
            callbacks["measurement_port"] = connect_instruments(prepared_run)
        callbacks["owns_measurement_port"] = owned_port
        callbacks.setdefault("result_repository", FileMeasurementResultRepository(paths=callbacks.get("paths") or DEFAULT_PATHS))
        callbacks.setdefault("event_sink", _CallbackEventSink(callbacks))
        request = CableLossMeasurementRequest(
            **{**_request_kwargs(prepared_run, callbacks), **request_overrides}
        )
        if resume_options is not None:
            use_case = CableLossUseCase(
                request,
                sleep_fn=callbacks.get("sleep_fn"),
                resume_store=resume_options["store"],
                stage_task_id=resume_options["stage_task_id"],
                grid=resume_options["grid"],
                session_ownership=resume_options["ownership"],
            )
            return _bind_resume_use_case_lease_calls(use_case, resume_options, is_cable_loss=True)
        return CableLossUseCase(request, sleep_fn=callbacks.get("sleep_fn"))
    except Exception as error:
        if owned_port and callbacks.get("measurement_port") is not None:
            _close_owned_measurement_port(callbacks["measurement_port"], primary=error)
        raise


def create_driver_mapping_measurement(
    *,
    prepared_run: PreparedRun,
    cable_loss_path: Path | str | None = None,
    cable_loss_digest: StageResultDigest | None = None,
    enable_resume_archive: bool = False,
    **callbacks: Any,
) -> Any:
    """装配驱动映射测量用例：运行契约是唯一运行权威，线损可显式选择。

    与其它测量工厂一样，本函数不解析、也不接收硬件配置路径，端口由
    :func:`connect_instruments` 按运行快照装配（D12）。

    ``cable_loss_path`` 是页面选中的线损阶段结果文件，``cable_loss_digest`` 是选择
    那一刻的 SHA-256 与大小。路径与摘要都在连接仪器前校验：阶段目录边界、正式结果
    契约、以及“内容仍是用户选择的那一份”；校验通过后按同一次读取的文档构造输入。
    步骤 17 起省略路径不再回退到运行目录，而是在连接仪器前明确失败。
    """
    prepared_run = require_run_contract(prepared_run)
    # 显式输入来源先于任何快照校验/仪器连接确定：空路径、非法类型或缺失路径的摘要
    # 都不会付出连接代价。
    cable_loss_path = coerce_input_path(cable_loss_path, "cable_loss_path")
    cable_loss_digest = coerce_stage_digest(
        cable_loss_digest,
        cable_loss_path,
        field_name="cable_loss_digest",
        path_name="cable_loss_path",
    )
    callbacks.update(
        run_id=prepared_run.context.run_id,
        run_directory=prepared_run.run_directory,
        paths=callbacks.get("paths"),
    )
    owned_port = callbacks.get("measurement_port") is None
    try:
        paths = callbacks.get("paths") or DEFAULT_PATHS
        repository = callbacks.get("result_repository") or FileMeasurementResultRepository(
            paths=paths
        )
        input_reader = callbacks.get("input_reader") or _input_reader_for(repository)
        # 连接仪器前确定本次实际消费的线损：显式路径按阶段结果仓库校验并核对选择时
        # 摘要，缺失/损坏/被替换的输入不会付出连接代价；省略路径时直接失败。
        loss_data = _preflight_driver_mapping_inputs(
            prepared_run,
            input_reader,
            paths,
            cable_loss_path=cable_loss_path,
            cable_loss_digest=cable_loss_digest,
            before_adoption=lambda: _ensure_run_snapshots_are_intact(prepared_run),
        )
        resume_options = None
        request_overrides: dict[str, Any] = {}
        if (
            enable_resume_archive
            and isinstance(prepared_run, PreparedRun)
            and not _is_simulated_prepared_run(prepared_run, paths)
        ):
            resume_options = _prepare_resume_options(
                prepared_run,
                paths,
                "driver_mapping",
                cable_loss_path=cable_loss_path,
                session_ownership=callbacks.get("session_ownership"),
            )
            request_overrides["stage_recorder"] = resume_options["stage_recorder"]
            request_overrides["archival_service"] = resume_options["archival_service"]
        if owned_port:
            callbacks["measurement_port"] = connect_instruments(prepared_run)
        callbacks["owns_measurement_port"] = owned_port
        callbacks["result_repository"] = repository
        callbacks["input_reader"] = input_reader
        callbacks.setdefault("event_sink", _CallbackEventSink(callbacks))
        base_kwargs = {
            **_request_kwargs(
                prepared_run,
                callbacks,
                cable_loss_path=cable_loss_path,
                cable_loss_digest=cable_loss_digest,
            ),
            **request_overrides,
        }
        request = DriverPowerMappingRequest(
            **base_kwargs,
            # 预检读取并校验过的同一份线损文档：用例直接复用，不再二次读取。
            loss_data=loss_data,
        )
        if resume_options is not None:
            use_case = DriverPowerMappingUseCase(
                request,
                sleep_fn=callbacks.get("sleep_fn"),
                resume_store=resume_options["store"],
                stage_task_id=resume_options["stage_task_id"],
                grid=resume_options["grid"],
                session_ownership=resume_options["ownership"],
            )
            return _bind_resume_use_case_lease_calls(use_case, resume_options)
        return DriverPowerMappingUseCase(request, sleep_fn=callbacks.get("sleep_fn"))
    except Exception as error:
        if owned_port:
            port = callbacks.get("measurement_port")
            if port is not None:
                _close_owned_measurement_port(port, primary=error)
        raise


def create_amplifier_measurement(
    *,
    prepared_run: PreparedRun,
    cable_loss_path: Path | str | None = None,
    driver_mapping_path: Path | str | None = None,
    cable_loss_digest: StageResultDigest | None = None,
    driver_mapping_digest: StageResultDigest | None = None,
    enable_resume_archive: bool = False,
    **callbacks: Any,
) -> Any:
    """装配主功放测量用例：运行契约是唯一运行权威，校准输入可显式选择。

    与其它测量工厂一样，本函数不解析、也不接收硬件配置路径，端口由
    :func:`connect_instruments` 按运行快照装配（D12）。

    ``cable_loss_path`` / ``driver_mapping_path`` 是页面选中的阶段结果文件，两个
    ``*_digest`` 是选择那一刻的 SHA-256 与大小。路径、阶段契约与摘要都在连接仪器前
    校验，并用同一次读取的结果完成线损/驱动映射的结构校验；省略线损路径（或驱动
    模式下省略映射路径）时在连接仪器前明确失败，不再读取运行目录的固定校准输入。
    """
    prepared_run = require_run_contract(prepared_run)
    # 显式校准输入来源先于任何快照校验/仪器连接确定：空路径、非法类型或缺失路径的
    # 摘要都不会付出连接代价。
    cable_loss_path = coerce_input_path(cable_loss_path, "cable_loss_path")
    driver_mapping_path = coerce_input_path(
        driver_mapping_path, "driver_mapping_path"
    )
    cable_loss_digest = coerce_stage_digest(
        cable_loss_digest,
        cable_loss_path,
        field_name="cable_loss_digest",
        path_name="cable_loss_path",
    )
    driver_mapping_digest = coerce_stage_digest(
        driver_mapping_digest,
        driver_mapping_path,
        field_name="driver_mapping_digest",
        path_name="driver_mapping_path",
    )
    callbacks.update(
        run_id=prepared_run.context.run_id,
        run_directory=prepared_run.run_directory,
        paths=callbacks.get("paths"),
    )
    owned_port = callbacks.get("measurement_port") is None
    try:
        mock_scope = (
            _controlled_mock_scope_for_run(prepared_run, callbacks.get("paths"))
            if enable_resume_archive
            else None
        )
        paths = mock_scope or callbacks.get("paths") or DEFAULT_PATHS
        repository = callbacks.get("result_repository") or FileMeasurementResultRepository(paths=paths)
        input_reader = callbacks.get("input_reader") or _input_reader_for(repository)
        if mock_scope is not None:
            _ensure_run_snapshots_are_intact(prepared_run)
            _load_mock_frozen_readings_for_run(
                prepared_run.run_repository,
                prepared_run.context.run_id,
                paths=mock_scope,
                expected_frequencies_ghz=tuple(
                    float(value)
                    for value in prepared_run.configuration.test_plan.frequencies
                ),
            )
        # 在连接仪器前校验本次运行实际需要的校准输入：主功放始终需要线损，仅在
        # 驱动模式启用时才需要驱动映射。显式路径按阶段结果仓库校验并核对选择时摘要；
        # 省略必需路径时直接失败。结构无效或配置漂移都在打开仪器或执行任何 RF
        # 动作前失败。随后按领域/硬件两套职责分别校验冻结快照。
        calibration_inputs = _preflight_amplifier_inputs(
            prepared_run,
            input_reader,
            paths,
            cable_loss_path=cable_loss_path,
            driver_mapping_path=driver_mapping_path,
            cable_loss_digest=cable_loss_digest,
            driver_mapping_digest=driver_mapping_digest,
            amplifier_inputs=None,
            before_adoption=lambda: _ensure_run_snapshots_are_intact(prepared_run),
        )
        # 预检已按相同冻结配置验证目标网格，现构造正式 DTO 供测量用例消费。
        inputs = AmplifierMeasurementInputs.from_run_configuration(
            prepared_run.configuration
        )
        resume_options = None
        request_overrides: dict[str, Any] = {}
        if mock_scope is not None:
            # 受控持久 Mock 根启用主功放断点存档：与线损同一受控根/冻结读数校验，
            # 只使用调用方注入的仿真端口，绝不打开真实仪器或正式结果目录。
            resume_options = _prepare_resume_options(
                prepared_run,
                mock_scope,
                "amplifier",
                cable_loss_path=cable_loss_path,
                session_ownership=callbacks.get("session_ownership"),
            )
            callbacks["paths"] = mock_scope
            callbacks.update(
                run_id=prepared_run.context.run_id,
                run_directory=prepared_run.run_directory,
            )
            callbacks["owns_measurement_port"] = False
            callbacks.setdefault(
                "result_repository", FileMeasurementResultRepository(paths=mock_scope)
            )
            callbacks.setdefault("event_sink", _CallbackEventSink(callbacks))
            request_overrides["stage_recorder"] = resume_options["stage_recorder"]
            request_overrides["archival_service"] = resume_options["archival_service"]
        elif (
            enable_resume_archive
            and isinstance(prepared_run, PreparedRun)
            and not _is_simulated_prepared_run(prepared_run, paths)
        ):
            resume_options = _prepare_resume_options(
                prepared_run,
                paths,
                "amplifier",
                cable_loss_path=cable_loss_path,
                session_ownership=callbacks.get("session_ownership"),
            )
            request_overrides["stage_recorder"] = resume_options["stage_recorder"]
            request_overrides["archival_service"] = resume_options["archival_service"]
        if owned_port:
            callbacks["measurement_port"] = connect_instruments(prepared_run)
        if mock_scope is None:
            callbacks["owns_measurement_port"] = owned_port
        callbacks["result_repository"] = repository
        callbacks["input_reader"] = input_reader
        callbacks.setdefault("event_sink", _CallbackEventSink(callbacks))
        base_kwargs = {
            **_request_kwargs(
                prepared_run,
                callbacks,
                cable_loss_path=cable_loss_path,
                driver_mapping_path=driver_mapping_path,
                cable_loss_digest=cable_loss_digest,
                driver_mapping_digest=driver_mapping_digest,
            ),
            **request_overrides,
        }
        request = AmplifierMeasurementRequest(
            **base_kwargs,
            inputs=inputs,
            # 预检已经读取并校验过同一份校准输入；用例直接复用，不再二次读取。
            calibration_inputs=calibration_inputs,
        )
        if resume_options is not None:
            use_case = AmplifierMeasurementUseCase(
                request,
                sleep_fn=callbacks.get("sleep_fn"),
                resume_store=resume_options["store"],
                stage_task_id=resume_options["stage_task_id"],
                grid=resume_options["grid"],
                session_ownership=resume_options["ownership"],
            )
            return _bind_resume_use_case_lease_calls(use_case, resume_options)
        return AmplifierMeasurementUseCase(request, sleep_fn=callbacks.get("sleep_fn"))
    except Exception as error:
        if owned_port and callbacks.get("measurement_port") is not None:
            _close_owned_measurement_port(callbacks["measurement_port"], primary=error)
        raise


# ---------------------------------------------------------------------------
# S3.2 显式继续安全门组合根：只负责装配，不预连仪器、不在加载时自动续测。
# 所有仪器连接、重连、上电与测量循环都由 ``ResumeSafetyGate`` 在持有同一
# ``ResumeSessionLease`` 且安全门通过之后才触发。
# ---------------------------------------------------------------------------


def create_resume_session_ownership(
    *,
    run_repository: Any,
    default_timeout: float = 0.0,
    clock: Callable[[], str] | None = None,
) -> ResumeSessionOwnership:
    """按 ``RunRepository`` 的运行根构造会话所有权（保证锁身份完全一致）。"""
    root = getattr(run_repository, "root", None)
    if root is None:
        raise ValueError("run_repository 必须暴露 root 以定位会话排他锁")
    return ResumeSessionOwnership(root, default_timeout=default_timeout, clock=clock)


def open_resume_store(
    run_repository: Any,
    run_id: str,
    *,
    read_only: bool = False,
    create_schema: bool = False,
) -> SqliteResumeStore:
    """按运行仓储布局打开目标容器的共置续测库（默认不写建表 DDL）。"""
    layout = run_repository.layout(run_id)
    path = Path(layout.resume_store_path)
    if not read_only and not path.is_file():
        raise FileNotFoundError(f"目标运行容器尚无续测存档库: {path}")
    return SqliteResumeStore.for_production(
        path,
        read_only=read_only,
        create_schema=create_schema,
    )


def _default_resume_store_factory(path: Path) -> SqliteResumeStore:
    return SqliteResumeStore.for_production(Path(path), create_schema=False)


def _default_restart_store_factory(path: Path) -> SqliteResumeStore:
    return SqliteResumeStore.for_production(Path(path), create_schema=True)


class _RoutedDefaultManagementStore:
    """跨容器管理服务默认句柄占位：仅满足端口形状，实际路由经 ``resume_store_factory``。

    ``ResumeManagementService`` 在注入 ``run_repository`` 与 ``resume_store_factory``
    后，所有读写都经 ``self._store(run_id)`` 按目标容器布局定位库；本对象绝不承担
    整运行删除职责，也不暴露 ``delete_run`` 等整运行旁路。
    """

    def __init__(self, run_repository: Any) -> None:
        self._run_repository = run_repository

    def _target(self, stage_task_id: str) -> SqliteResumeStore:
        run_id, _stage = parse_stage_task_id(stage_task_id)
        return open_resume_store(self._run_repository, run_id, create_schema=False)

    def save_attempt(self, stage_task_id: str, *args: Any, **kwargs: Any) -> Any:
        return self._target(stage_task_id).save_attempt(stage_task_id, *args, **kwargs)

    def retire_unfinished_task(self, stage_task_id: str, *args: Any, **kwargs: Any) -> Any:
        return self._target(stage_task_id).retire_unfinished_task(
            stage_task_id, *args, **kwargs
        )

    def create_task(self, request: CreateResumeTaskRequest) -> Any:
        stage_task_id = request.identity.stage_task_id
        return self._target(stage_task_id).create_task(request)

    def update_display_name(self, stage_task_id: str, *args: Any, **kwargs: Any) -> Any:
        return self._target(stage_task_id).update_display_name(
            stage_task_id, *args, **kwargs
        )


def _is_publish_recovery_window_status(
    status_value: Any, *, intent_pending: bool = False
) -> bool:
    """只读预筛：仅发布/对账窗口允许非显式继续入口触发 S4.1（普通 MEASURING 绝不由管理/启动写入）。

    包含：``PENDING_PUBLISH``/``PENDING_DELIVERY``/``DELIVERY_FAILED``/``REPAIRING``、
    带未完成 publish intent 的任务，或 manifest 已登记但交付态未收敛的 DELIVERED 对账窗口。
    普通测量中 ``MEASURING``（无 pending intent）与非矛盾 ``DELIVERED`` 一律返回 False。
    """
    raw = getattr(status_value, "value", status_value)
    if raw is None:
        return False
    text = str(raw)
    if text in (
        TaskDeliveryStatus.PENDING_PUBLISH.value,
        TaskDeliveryStatus.PENDING_DELIVERY.value,
        TaskDeliveryStatus.DELIVERY_FAILED.value,
        TaskDeliveryStatus.REPAIRING.value,
    ):
        return True
    return bool(intent_pending and text != TaskDeliveryStatus.MEASURING.value)


class _ManagedWriteResumeManagementService(ResumeManagementService):
    """生产 ``ResumeManagementPort``：在「重新开始」这一管理写入动作后驱动原目标管理恢复。

    - 只挂 ``restart_task``（不挂 ``rename_task``/``delete_task``，不改冻结端口签名）：
      重启动作针对明确的 ``original_stage_task_id`` 管理写入，且重启本身只读原库（在新容器
      写快照），返回后原容器无本流程持锁；
    - 具体是否触发、如何只在已持有效 ``ResumeSessionLease`` 内执行 S4.1 R1–R5/W1–W7，
      全部委托组合根 ``ProductionResumeServices.run_management_recovery_for_target``，
      本类不复制任何 S4.1 规则。
    """

    _post_restart_recovery_hook: Callable[[str], Any] | None = None

    def restart_task(self, request: Any) -> Any:
        detail = super().restart_task(request)
        hook = self._post_restart_recovery_hook
        if callable(hook) and isinstance(request, RestartResumeTaskRequest):
            hook(request.original_stage_task_id)
        return detail


class _MockResumeManagementService(_ManagedWriteResumeManagementService):
    """Mock 模式管理写入：只允许受控持久根合法容器，重启后保留 Mock 身份与冻结读数。

    管理动作与正式模式共享同一 ``ResumeManagementService`` 规则，但 Mock 模式必须额外
    核对目标容器具备受控根、已登记仿真标记与可核对冻结读数；``restart_task`` 在通用
    新容器创建成功后再冻结同一份标记/读数快照并登记 manifest，避免在持久根里留下
    没有仿真身份、无法续测也无法由正式入口接收的半成品容器。任何材料化失败都撤销
    本次新建且尚未开始的容器。
    """

    _mock_scope: PathService | None = None

    def _require_mock_management_target(self, stage_task_id: Any) -> str:
        from application.resume.management_service import ResumeManagementError

        try:
            run_id, _stage = parse_stage_task_id(stage_task_id)
        except (ResumeContractError, TypeError, ValueError) as error:
            raise ResumeManagementError(
                f"Mock 管理目标阶段任务标识非法: {stage_task_id!r}",
                reason_code="mock_run_not_in_controlled_root",
            ) from error
        try:
            _load_mock_frozen_readings_for_run(
                self.run_repository,
                run_id,
                paths=self._mock_scope,
            )
        except RunNotResumable as error:
            raise ResumeManagementError(
                str(error), reason_code="simulation_marker_unverifiable"
            ) from error
        except SimulationReadingsError as error:
            raise ResumeManagementError(
                str(error), reason_code="simulation_frozen_readings_invalid"
            ) from error
        except _RECOVERY_BOUNDARY_ERRORS as error:
            raise ResumeManagementError(
                str(error), reason_code="mock_run_not_in_controlled_root"
            ) from error
        return run_id

    def rename_task(self, request: Any) -> Any:
        if isinstance(request, RenameResumeTaskRequest):
            self._require_mock_management_target(request.stage_task_id)
        return super().rename_task(request)

    def delete_task(self, request: Any) -> None:
        if isinstance(request, DeleteResumeTaskRequest):
            self._require_mock_management_target(request.stage_task_id)
        return super().delete_task(request)

    def _capture_mock_material(self, run_id: str) -> tuple[Any, tuple[tuple[Any, bytes], ...]]:
        from application.simulation_run import (
            frozen_simulation_readings_path,
            read_simulation_marker,
        )
        from infrastructure.persistence.resume_files import read_verified_bytes_snapshot

        marker = read_simulation_marker(self.run_repository, run_id)
        if marker is None:
            raise RunNotResumable(f"运行 {run_id} 缺少已登记的仿真运行标记")
        layout = self.run_repository.layout(run_id)
        run_directory = Path(layout.run_directory).resolve()
        snapshots: list[tuple[Any, bytes]] = []
        for digest in marker.readings:
            relative = frozen_simulation_readings_path(digest.measurement_type)
            target = run_directory / Path(*relative.split("/"))
            raw = read_verified_bytes_snapshot(
                target,
                expected_sha256=digest.readings_sha256,
                expected_size_bytes=digest.readings_size_bytes,
                allowed_root=run_directory,
            )
            snapshots.append((digest, raw))
        return marker, tuple(snapshots)

    def _freeze_mock_material(
        self,
        new_run_id: str,
        marker: Any,
        snapshots: tuple[tuple[Any, bytes], ...],
    ) -> None:
        from application.simulation_run import (
            SIMULATION_MARKER_PATH,
            SimulationMarker,
            frozen_simulation_readings_path,
        )
        from infrastructure.persistence.resume_files import write_frozen_bytes_snapshot

        if self._mock_scope is None:
            raise ResumeManagementError(
                f"Mock 重启目标 {new_run_id} 缺少受控持久根作用域",
                reason_code="mock_run_not_in_controlled_root",
            )
        scope = self._mock_scope.require_isolated_simulation_resume()
        expected_runs_root = scope.simulation_resume_runs_root
        scope.require_controlled_simulation_resume_runs_root(
            getattr(self.run_repository, "root", None)
        )
        layout = self.run_repository.layout(new_run_id)
        new_directory = Path(layout.run_directory).resolve()
        if (
            is_link_or_junction(layout.run_directory)
            or not same_absolute_path(layout.run_directory.parent, expected_runs_root)
            or new_directory.parent != expected_runs_root.resolve()
            or not new_directory.is_relative_to(expected_runs_root.resolve())
        ):
            raise ResumeManagementError(
                f"Mock 重启目标 {new_run_id} 不在受控持久根内",
                reason_code="mock_run_not_in_controlled_root",
            )
        for digest, raw in snapshots:
            relative = frozen_simulation_readings_path(digest.measurement_type)
            target = new_directory / Path(*relative.split("/"))
            write_frozen_bytes_snapshot(
                target, raw, allowed_root=new_directory, overwrite=False
            )
            self.run_repository.register_file(
                new_run_id,
                relative,
                description="冻结仿真读数快照",
            )
        new_marker = SimulationMarker(
            schema_version=marker.schema_version,
            run_id=new_run_id,
            created_at=utc_now_iso(),
            time_scale=marker.time_scale,
            snapshot_name=marker.snapshot_name,
            readings=marker.readings,
        )
        relative = self.run_repository.write_run_json(
            new_run_id, SIMULATION_MARKER_PATH, new_marker.to_document()
        )
        self.run_repository.register_file(
            new_run_id, relative, description="仿真运行标记"
        )

    def restart_task(self, request: Any) -> Any:
        from application.resume.management_service import ResumeManagementError
        from application.run_service import discard_unstarted_run

        if isinstance(request, RestartResumeTaskRequest):
            original_run_id = self._require_mock_management_target(
                request.original_stage_task_id
            )
            marker, snapshots = self._capture_mock_material(original_run_id)
            detail = super().restart_task(request)
            new_run_id = detail.summary.identity.run_id
            try:
                self._freeze_mock_material(new_run_id, marker, snapshots)
            except builtins.Exception as error:
                try:
                    discard_unstarted_run(self.run_repository, new_run_id)
                except builtins.Exception as cleanup_error:
                    error.add_note(
                        f"Mock 重启材料化失败后撤销新容器也失败: {cleanup_error}"
                    )
                if isinstance(error, ResumeManagementError):
                    raise
                raise ResumeManagementError(
                    f"Mock 重新开始容器无法冻结仿真标记/读数，已撤销: {error}",
                    reason_code="mock_restart_materialization_failed",
                ) from error
            return detail
        return super().restart_task(request)


def create_resume_management_service(
    *,
    store: Any = None,
    run_repository: Any,
    ownership: Any = None,
    storage_locks: Any = None,
    clock: Callable[[], str] | None = None,
    mock_scope: PathService | None = None,
) -> ResumeManagementService:
    """装配 S1.4b/e 管理写入服务（只含 S1.1 端口方法，无端口外继续旁路）。

    生产组合根必须显式注入 ``run_repository``；``resume_store_factory`` 固定
    ``create_schema=False``、``restart_store_factory`` 固定 ``create_schema=True``
    （仅供重启全新容器建库），绝不注入整运行删除端口或 ``store_for_run``。
    """
    resolved_ownership = ownership or create_resume_session_ownership(
        run_repository=run_repository
    )
    if mock_scope is not None:
        mock_scope = mock_scope.require_isolated_simulation_resume()
    default_store = (
        store if store is not None else _RoutedDefaultManagementStore(run_repository)
    )
    service_type = (
        _MockResumeManagementService
        if mock_scope is not None
        else _ManagedWriteResumeManagementService
    )
    service = service_type(
        default_store,
        ownership=resolved_ownership,
        storage_locks=storage_locks if storage_locks is not None else run_repository,
        clock=clock,
        run_repository=run_repository,
        resume_store_factory=lambda db_path: SqliteResumeStore.for_production(
            Path(db_path), create_schema=False
        ),
        restart_store_factory=lambda db_path: SqliteResumeStore.for_production(
            Path(db_path), create_schema=True
        ),
    )
    if isinstance(service, _MockResumeManagementService):
        service._mock_scope = mock_scope
    return service


def build_frozen_prepared_run(
    *,
    run_repository: Any,
    run_id: str,
    run_config_payload: Mapping[str, Any],
    hardware_config: Mapping[str, Any],
) -> PreparedRun:
    """从阶段任务冻结配置正文（任务副本）构造 ``PreparedRun``，不读全局可变配置。"""
    payload = dict(run_config_payload)
    loaded = load_run_configuration(run_repository, run_id, payload=payload)
    if not loaded.valid:
        raise ValueError(f"任务副本冻结配置校验失败，拒绝装配续测: {run_id}")
    configuration: RunConfiguration = loaded.configuration
    context = RunContext.from_resource_mapping(
        configuration.run_mapping.to_dict(),
        run_id=run_id,
        software_version=environment_version(),
    )
    layout = run_repository.layout(run_id)
    run_directory = Path(layout.run_directory)
    hardware_config_path = run_directory / "inputs" / "hardware_config.json"
    return PreparedRun(
        configuration,
        context,
        run_directory,
        None,
        run_repository,
        hardware_config_path,
        dict(hardware_config),
    )


def _unconfirmed_path2_default(_path: str) -> bool:
    """默认路径 2 确认回调：绝不代替操作者自动确认（恒返回 False）。

    保留可调用形态是为了与 S3.2 ``path2_confirm_fn`` 契约兼容；只有操作者显式勾选
    ``path2_confirmed=True`` 或调用方显式注入确认回调时，续测才会进入路径 2。
    """
    return False


def create_resume_safety_gate(
    *,
    run_repository: Any,
    grid: Any = None,
    store: Any = None,
    ownership: Any = None,
    management_service: Any = None,
    safety_port: Any = None,
    instrument_port_factory: Callable[[ResumeSessionRequest], Any] | None = None,
    session_factory: Callable[[ResumeSessionRequest], Any] | None = None,
    measure: Callable[[ResumeStartupContext], Any] | None = None,
    path2_confirm_fn: Callable[[str], bool | None] | None = None,
    clock: Callable[[], str] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    safe_start_power_dbm: float = -40.0,
    paths: PathService | None = None,
    event_sink: Any = None,
    stage_probe: Callable[[str, Any], None] | None = None,
    mode: str = "hardware",
    simulation_readings: Any = None,
    store_for_run: Callable[[str], Any] | None = None,
    enable_delivery_archive: bool = False,
    real_device_resume_enabled: bool = False,
) -> ResumeSafetyGate:
    """装配 S3.2 ``ResumeSafetyGate``（Widgets/Quick/仿真共用同一应用端口契约）。

    - ``run_repository`` 用于按 ``run_id`` 打开各容器共置续测库（``store_for_run``），
      并保证 ``ownership.session`` 与管理写入服务共用同一非重入会话锁身份；
    - ``instrument_port_factory`` / ``session_factory`` 只在安全门与租约内重检通过
      之后、持有同一租约时由门调用；本函数本身绝不连接仪器或上电；
    - 未注入 ``measure`` 时使用默认装配：先在同一租约内于**上电前**完成冻结配置与
      校准输入校验（``prepare_measure``），再由门执行单次安全启动与上电等待，随后在
      同一租约/同一尝试内驱动对应正式 UseCase；UseCase 不再重复开机或重复上电等待
      （仅作用于本续测路径的端口/时钟门面，不修改各服务，非续测行为完全不变）；
    - ``mode="simulation"`` 且提供 ``simulation_readings`` 时，默认端口工厂构造离线
      仿真端口（不打开任何 VISA 资源）；硬件模式从任务副本冻结硬件快照装配，且仍受
      ``connect_instruments`` 的运行快照校验与仿真标记拒绝约束。
    """
    if mode not in ("hardware", "simulation", "mock"):
        raise ValueError(f"未知续测模式: {mode!r}")
    resolved_ownership = ownership or create_resume_session_ownership(
        run_repository=run_repository
    )
    resolved_paths = paths or DEFAULT_PATHS
    if mode == "mock":
        resolved_paths = _simulation_resume_scope_for_paths(resolved_paths)

    def _store_for_run_resolver(run_id: str) -> Any:
        if store_for_run is not None:
            return store_for_run(run_id)
        if store is not None:
            return store
        return open_resume_store(run_repository, run_id, create_schema=False)

    resolved_management = management_service or create_resume_management_service(
        store=store,
        run_repository=run_repository,
        ownership=resolved_ownership,
        clock=clock,
    )

    def _connect_port(request: ResumeSessionRequest) -> Any:
        if instrument_port_factory is not None:
            return instrument_port_factory(request)
        if mode == "mock":
            grid = None
            try:
                snapshot = request.store.read_formal_publish_snapshot(request.stage_task_id)
                candidate_grid = snapshot.get("grid") if isinstance(snapshot, Mapping) else None
                if isinstance(candidate_grid, PlannedMeasurementGrid):
                    grid = candidate_grid
            except (OSError, ValueError, KeyError, TypeError):
                grid = None
            expected_frequencies = (
                tuple(grid.frequencies) if grid is not None else None
            )
            try:
                readings = _load_mock_frozen_readings_for_run(
                    run_repository,
                    request.run_id,
                    paths=resolved_paths,
                    expected_frequencies_ghz=expected_frequencies,
                )
            except (ConfigurationError, OSError, ValueError, TypeError) as error:
                raise ResumeSafetyGateError(
                    f"Mock 续测冻结输入不可核对，拒绝连接/重建端口: {error}",
                    stage_task_id=request.stage_task_id,
                    reason_code="simulation_frozen_readings_invalid",
                    blocking_reasons=("simulation_frozen_readings_invalid",),
                ) from error
            from instrument.simulation_port import SimulationRunPort

            sim_port = SimulationRunPort(
                {
                    stage: item.readings
                    for stage, item in readings.items()
                }
            )
            sim_stage_types = {
                "cable_loss": MeasurementType.CABLE_LOSS,
                "driver_mapping": MeasurementType.DRIVER_POWER_MAPPING,
                "amplifier": MeasurementType.AMPLIFIER,
            }
            try:
                sim_port.activate(
                    sim_stage_types.get(request.stage, MeasurementType.CABLE_LOSS)
                )
            except builtins.Exception as activate_error:
                close_error = _close_failed_mock_port(sim_port)
                if close_error is not None:
                    attach_secondary_error(
                        activate_error,
                        "cleanup_error",
                        "Mock 续测端口激活失败后的安全关闭未确认",
                        close_error,
                    )
                    activate_error.unreleased_port = sim_port
                raise
            if request.stage == "cable_loss":
                try:
                    progress = request.store.read_progress(request.stage_task_id)
                    markers = progress.markers
                    sim_port.align_cable_loss(
                        completed_path_frequencies=markers.completed_path_frequencies,
                        completed_paths=markers.completed_paths,
                    )
                except (OSError, ValueError, TypeError, RuntimeError) as error:
                    close_error = _close_failed_mock_port(sim_port)
                    if close_error is not None:
                        attach_secondary_error(
                            error,
                            "cleanup_error",
                            "Mock 线损续测游标对齐失败后的安全关闭未确认",
                            close_error,
                        )
                        error.unreleased_port = sim_port
                    gate_error = ResumeSafetyGateError(
                        f"Mock 线损续测游标无法按冻结序列对齐，拒绝开测: {error}",
                        stage_task_id=request.stage_task_id,
                        reason_code="simulation_frozen_readings_invalid",
                        blocking_reasons=("simulation_frozen_readings_invalid",),
                    )
                    if close_error is not None:
                        gate_error.unreleased_port = sim_port
                    raise gate_error from error
            return sim_port
        if mode == "simulation":
            if simulation_readings is not None:
                from instrument.simulation_port import SimulationRunPort

                sim_port = SimulationRunPort(simulation_readings)
                sim_stage_types = {
                    "cable_loss": MeasurementType.CABLE_LOSS,
                    "driver_mapping": MeasurementType.DRIVER_POWER_MAPPING,
                    "amplifier": MeasurementType.AMPLIFIER,
                }
                sim_port.activate(sim_stage_types.get(request.stage, MeasurementType.CABLE_LOSS))
                return sim_port
            return create_measurement_port(None, mode="simulation")
        # 真实设备端口装配授权门（计划红线：未获另行授权不启用真实设备主动续测）。
        # 未注入仿真/模型 instrument_port_factory 且非 mode="simulation" 时，默认一律拒绝
        # 进入任何真实硬件连接函数（connect_instruments / mode="hardware" create_measurement_port），
        # 即使调用方绕过安全门直接触发会话工厂 _connect_port 也保持失败关闭。
        if not real_device_resume_enabled:
            sid_text = getattr(request, "stage_task_id", None) or (
                f"{getattr(request, 'run_id', '')}:{getattr(request, 'stage', '')}"
            )
            raise ResumeSafetyGateError(
                "未获另行授权，生产默认安全门拒绝连接真实设备进行主动续测"
                "（real_device_resume_not_authorized）",
                stage_task_id=sid_text or None,
                reason_code="real_device_resume_not_authorized",
                blocking_reasons=("real_device_resume_not_authorized",),
            )
        # 硬件模式：任务副本冻结配置/硬件快照构造 PreparedRun；若容器硬件快照与任务副本
        # 一致则走完整 manifest 校验的 connect_instruments，否则按任务副本硬件快照装配。
        prepared = build_frozen_prepared_run(
            run_repository=run_repository,
            run_id=request.run_id,
            run_config_payload=dict(request.run_config),
            hardware_config=dict(request.hardware_config),
        )
        current_hw = load_hardware_config(run_repository, request.run_id)
        if current_hw == dict(request.hardware_config):
            return connect_instruments(prepared)
        reject_simulated_prepared_run(
            prepared,
            default_simulation_roots=_simulation_roots_for_paths(resolved_paths),
        )
        return create_measurement_port(
            dict(request.hardware_config),
            mode="hardware",
            recorder=None,
            recovery_scanner_factory=create_recovery_scanner,
        )

    def _default_session_factory(request: ResumeSessionRequest) -> Any:
        port = _connect_port(request)
        try:
            return ReconnectableMeasurementSessionBinding(
                port,
                SafetyCleanupAdapter(port),
                cleanup_factory=SafetyCleanupAdapter,
            )
        except builtins.Exception as error:
            _close_owned_measurement_port(port, primary=error)
            raise

    resolved_session_factory = session_factory or _default_session_factory

    def _bind_attempt_observer(
        use_case: Any, observer: Callable[[int], None] | None
    ) -> None:
        """把用例内真正绑定/复用的尝试编号实时回报给调用级观察者。"""
        if not callable(observer):
            return
        setter = getattr(use_case, "set_attempt_observer", None)
        if not callable(setter):
            return

        def _notify() -> None:
            attempt_id = getattr(use_case, "attempt_id", None)
            if isinstance(attempt_id, int) and not isinstance(attempt_id, bool):
                observer(attempt_id)

        setter(_notify)
        _notify()

    owned_port_refs: list[Any] = []
    if session_factory is None:
        base_session_factory = _default_session_factory

        def _tracking_session_factory(request: ResumeSessionRequest) -> Any:
            session_obj = base_session_factory(request)
            owned_port_refs.append(getattr(session_obj, "instrument", None))
            return session_obj

        resolved_session_factory = _tracking_session_factory

    def _prepare_default_measure(
        pre: ResumePrepareContext,
    ) -> Callable[[ResumeStartupContext], Any]:
        """上电前离线预检：只读冻结配置与任务副本校准正文，零仪器调用。"""
        prepared = build_frozen_prepared_run(
            run_repository=run_repository,
            run_id=pre.run_id,
            run_config_payload=dict(pre.run_config),
            hardware_config=dict(pre.hardware_config),
        )
        configuration = prepared.configuration
        loss_data: Mapping[str, Any] | None = None
        driver_mapping_input: DriverMappingInput | None = None
        configured_freqs = tuple(float(v) for v in configuration.test_plan.frequencies)
        if pre.grid is not None and pre.stage != "cable_loss":
            # 网格频率与冻结配置不一致同样属于上电前必须拒绝的输入错误。
            if tuple(float(v) for v in pre.grid.frequencies) != configured_freqs:
                raise ValueError("冻结网格频率与任务副本冻结配置 test_frequencies 不一致")
        if pre.stage != "cable_loss":
            loss_data, driver_mapping_input = _decode_resume_calibration_inputs(
                pre, target_frequencies=configured_freqs, run_repository=run_repository
            )
            assert loss_data is not None
            loss_table = CableLossTable.from_mapping(loss_data["cable_losses"], source="线损输入")
            if pre.stage == "driver_mapping":
                _validate_loss_for_frequencies(loss_data, configured_freqs, consumer="driver_mapping")
            elif pre.stage == "amplifier":
                inputs_amp = AmplifierMeasurementInputs.from_run_configuration(configuration)
                amp_freqs = tuple(item.ghz for item in inputs_amp.frequencies)
                validate_amplifier_calibration_inputs(
                    loss_data,
                    driver_mapping_input,
                    frequencies=amp_freqs,
                    driver_enabled=inputs_amp.driver_enabled,
                )
                _validate_loss_for_frequencies(
                    loss_data, amp_freqs, consumer="amplifier", driver_enabled=inputs_amp.driver_enabled
                )
                driver_targets = require_driver_target_grid(inputs_amp, driver_mapping_input)
                plan_amplifier_run_points(
                    inputs_amp, loss_table=loss_table, driver_targets=driver_targets
                )

        def _run(context: ResumeStartupContext) -> Any:
            port = context.instrument
            token = pre.cancellation_token or CancellationToken()
            facade = _ResumeStartupPortFacade(
                port,
                context.mark_measurement_started,
                check_before_rf=token.raise_if_cancelled,
                deduplicate_driver_mapping_startup=context.stage == "driver_mapping",
            )
            if context.power_ready_handoff is not None:
                # 测量用例消费的是同一端口的启动门面；交接身份随绑定对象一次性转移，
                # 不允许后续换端口或绕过阶段/计划校验。
                context.power_ready_handoff.session_identity = facade
            run_sleep = _ResumeStartupSleep(sleep_fn)
            recorder = _ResumeStageRecorderAdapter(
                _stage_recorder(prepared, resolved_paths), run_repository, context.run_id
            )
            # 用例内部清理以当前真实扫描端口（含门后重连端口）为准；释放外部会话端口资源由
            # 门持有同一 session 收尾，owns_measurement_port=False 保证用例不误关共享会话。
            cleanup_port = SafetyCleanupAdapter(port)
            result_repo = FileMeasurementResultRepository(paths=resolved_paths)
            stage_repo = FileStageResultRepository(paths=resolved_paths)
            delivery_archival = (
                _resume_archival_service(
                    run_repository,
                    stage_repo,
                    _stage_recorder(prepared, resolved_paths),
                )
                if enable_delivery_archive
                else None
            )
            # 续测权威生命周期在阶段任务库内；不把当前阶段未完成阶段误归档到旧 manifest。
            base_kwargs = dict(
                configuration=configuration,
                context=prepared.context,
                run_directory=Path(prepared.run_directory),
                measurement_port=facade,
                stage_recorder=recorder,
                safety_cleanup=cleanup_port,
                event_sink=event_sink,
                cancellation_token=token,
                input_reader=LoadedResultInputReader(),
                cleanup_events=FileCleanupEvents(Path(prepared.run_directory).parent),
                result_repository=result_repo,
                stage_result_repository=stage_repo,
                stage_artifact_repository=None,
                archival_service=delivery_archival,
                safety_options={
                    # 默认会话工厂（含注入 instrument_port_factory）为本次继续新建的端口：
                    # 由用例在正常/异常收尾时释放 RF、电源与 VISA 连接，避免 keep-open 或
                    # 租约退出仅关库内尝试而造成端口会话泄漏；调用方自有的外部会话端口不越权关闭。
                    "owns_measurement_port": any(port is item for item in owned_port_refs),
                    "close_rf_on_cleanup": True,
                    "power_cleanup_required": True,
                    "power_ready_handoff": context.power_ready_handoff,
                },
            )
            context.calibration_inputs = (loss_data, driver_mapping_input)
            if callable(pre.port_observer):
                pre.port_observer(port)
            if context.stage == "cable_loss":
                req = CableLossMeasurementRequest(**base_kwargs)
                uc = CableLossUseCase(
                    req,
                    sleep_fn=run_sleep,
                    resume_store=context.store,
                    stage_task_id=context.stage_task_id,
                    grid=context.grid,
                    lease=context.lease,
                )
                if callable(pre.use_case_observer):
                    pre.use_case_observer(uc)
                _bind_attempt_observer(uc, pre.attempt_observer)
                if enable_delivery_archive:
                    _wrap_cable_loss_idempotent_refresh(uc)
                return run_cable_loss_resume(uc, context)

            if context.stage == "driver_mapping":
                req = DriverPowerMappingRequest(loss_data=loss_data, **base_kwargs)
                uc = DriverPowerMappingUseCase(
                    req,
                    sleep_fn=run_sleep,
                    resume_store=context.store,
                    stage_task_id=context.stage_task_id,
                    grid=context.grid,
                    lease=context.lease,
                )
                if callable(pre.use_case_observer):
                    pre.use_case_observer(uc)
                _bind_attempt_observer(uc, pre.attempt_observer)
                return uc.measure_all_frequencies()

            inputs = AmplifierMeasurementInputs.from_run_configuration(configuration)
            req = AmplifierMeasurementRequest(
                inputs=inputs,
                calibration_inputs=AmplifierCalibrationInputs(
                    loss_data=loss_data, driver_mapping=driver_mapping_input
                ),
                **base_kwargs,
            )
            uc = AmplifierMeasurementUseCase(
                req,
                sleep_fn=run_sleep,
                resume_store=context.store,
                stage_task_id=context.stage_task_id,
                grid=context.grid,
                lease=context.lease,
                resume_safety_check_passed=True,
                resume_explicit_continue=True,
            )
            if callable(pre.use_case_observer):
                pre.use_case_observer(uc)
            _bind_attempt_observer(uc, pre.attempt_observer)
            return uc.measure_all_frequencies()

        return _run

    gate = _ProductionResumeSafetyGate(
        store=store,
        store_for_run=_store_for_run_resolver,
        ownership=resolved_ownership,
        safety_port=safety_port,
        run_repository=run_repository,
        management_service=resolved_management,
        session_factory=resolved_session_factory,
        grid=grid,
        measure=measure,
        prepare_measure=_prepare_default_measure if measure is None else None,
        path2_confirm_fn=path2_confirm_fn,
        clock=clock,
        sleep_fn=sleep_fn,
        safe_start_power_dbm=safe_start_power_dbm,
        stage_probe=stage_probe,
        owns_created_session_port=session_factory is None,
    )
    gate.paths = resolved_paths
    gate._real_device_resume_enabled = bool(real_device_resume_enabled)
    gate._mock_mode = mode == "mock"
    gate._simulation_or_injected_ports = bool(
        mode in ("simulation", "mock")
        or instrument_port_factory is not None
        or session_factory is not None
    )
    return gate


class _ProductionResumeSafetyGate(ResumeSafetyGate):
    """生产组合根 S3.2 安全门：网格解析 + 显式继续门内单租约接入 S4.1 R1–R5/W1–W7。

    - 未绑定 ``_recovery_owner``（如直接调用 ``create_resume_safety_gate`` 默认构造）时
      行为与 S3.2 原门完全一致；
    - 绑定后 ``explicit_continue``（UI 点击真实入口）与 ``continue_with_lease`` 汇聚到
      ``_continue_held``：门自己获取唯一一次 ``ResumeSessionLease``（调用方已传 ``lease``
      时不重复进入）；普通 ``MEASURING`` 且无 pending intent 的任务完全走原 S3.2 七类矩阵
      测量路径（绝不提前做发布恢复写）；发布/对账窗口在同一 ``lease.store`` 上先核对
      S3.2 操作者确认矩阵（``check``）与冻结配置/校准正文 SHA-256，通过后再在同一 ``lease``
      内委托 ``ProductionResumeServices._run_s41_under_lease``（零仪器、不开测量尝试）；
    - B6 物理完整性/非法交付状态在取租约前经只读 store 前置拒绝，库字节与锁均零变化。
    """

    _recovery_owner: Any = None
    _recovery_call_options: Mapping[str, Any] | None = None
    _real_device_resume_enabled: bool = False
    _simulation_or_injected_ports: bool = False
    _mock_mode: bool = False

    def _real_device_resume_refusal(self, sid: str) -> ResumeSafetyGateError:
        return ResumeSafetyGateError(
            "未获另行授权，生产默认安全门未启用真实设备主动续测（real_device_resume_not_authorized），"
            "已拒绝进入会话租约与仪器连接；请使用仿真/注入仿真端口或先取得实机授权",
            stage_task_id=sid,
            reason_code="real_device_resume_not_authorized",
            blocking_reasons=("real_device_resume_not_authorized",),
        )

    def _assert_real_device_resume_allowed(self, sid: str) -> None:
        if not self._real_device_resume_enabled and not self._simulation_or_injected_ports:
            raise self._real_device_resume_refusal(sid)

    def _resolve_grid(
        self, stage_task_id: str, grid: PlannedMeasurementGrid | None
    ) -> PlannedMeasurementGrid | None:
        resolved = super()._resolve_grid(stage_task_id, grid)
        if resolved is not None:
            return resolved
        run_id, _stage = parse_stage_task_id(stage_task_id)
        target_store = self._store_for_run(run_id)
        snapshot = target_store.read_formal_publish_snapshot(stage_task_id)
        loaded = snapshot.get("grid") if isinstance(snapshot, Mapping) else None
        return loaded if isinstance(loaded, PlannedMeasurementGrid) else None

    def _b6_safety_report(self, sid: str, reason: str) -> Any:
        """构造不通过的合规七类报告（全部确认默认 False，矩阵自身必不通过，不伪造通过）。"""
        opts_probe = ExplicitContinueRequest(stage_task_id=sid)
        cfg_doc = FrozenDocument(
            stage_task_id=sid,
            kind=FrozenDocumentKind.CONFIG,
            schema_version="stage-config/1.0",
            body=b"{}",
        )
        base_report = self.evaluate_matrix(opts_probe, summary=None, config_document=cfg_doc)
        return replace(
            base_report,
            checked_at=self._clock(),
            safety_check_id=self._new_safety_check_id(sid, self._clock()),
            blocking_reasons=(reason,),
        )

    def _b6_error(self, sid: str, reason: str) -> ResumeSafetyGateError:
        return ResumeSafetyGateError(
            f"续测物理完整性预检拒绝（已零写保留现场）: {reason}",
            stage_task_id=sid,
            reason_code=reason or "publish_recovery_refused",
            blocking_reasons=(reason or "publish_recovery_refused",),
            report=self._b6_safety_report(sid, reason),
        )

    def _assert_cleanup_confirmed(self, run_id: str, sid: str) -> None:
        """上次停机清理未确认（未知/失败）时拒绝续测，保留存档与零仪器动作。

        清理生命周期由 ``FileCleanupEvents`` 在运行锁内持久化；只有最近一次针对该
        run/stage 的清理结果明确 ``succeeded`` 才允许继续。没有清理事件的旧档/直接
        门测试保持兼容，不推断出失败；事件损坏或读取失败一律 fail-closed。
        """
        repository = self.run_repository
        root = getattr(repository, "root", None)
        if root is None:
            return
        try:
            lifecycles = FileCleanupEvents(Path(root)).list_cleanup(
                run_id=run_id, stage=parse_stage_task_id(sid)[1]
            )
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ResumeSafetyGateError(
                f"清理状态事实不可核对，拒绝续测并保留存档: {error}",
                stage_task_id=sid,
                reason_code="cleanup_state_unreadable",
                blocking_reasons=("cleanup_state_unreadable",),
            ) from error
        if not lifecycles:
            return
        latest = max(
            lifecycles,
            key=lambda item: (
                item.events[-1].created_at,
                item.events[0].created_at,
                item.operation_id,
            ),
        )
        if latest.cleanup.state is not CleanupState.SUCCEEDED:
            state_value = getattr(latest.cleanup.state, "value", latest.cleanup.state)
            raise ResumeSafetyGateError(
                "上次停机清理尚未确认完成（"
                f"{state_value}），拒绝续测并保留存档；请先完成清理并确认资源释放",
                stage_task_id=sid,
                reason_code="cleanup_incomplete",
                blocking_reasons=("cleanup_incomplete",),
            )

    def _require_mock_stage_task(self, run_id: str, sid: str) -> None:
        """Mock 模式显式继续前核对受控根、身份、冻结读数与阶段范围（零租约零写）。"""
        _run_id, stage = parse_stage_task_id(sid)
        if stage not in ("cable_loss", "amplifier"):
            raise ResumeSafetyGateError(
                f"Mock 模式当前只交付线损与主功放续测，拒绝阶段 {stage!r} 的续测请求",
                stage_task_id=sid,
                reason_code="mock_stage_not_resumable",
                blocking_reasons=("mock_stage_not_resumable",),
            )
        try:
            _load_mock_frozen_readings_for_run(
                self.run_repository,
                run_id,
                paths=getattr(self, "paths", None),
            )
        except RunNotResumable as error:
            raise ResumeSafetyGateError(
                f"无法证明运行 {run_id} 的 Mock 身份或标记完整，拒绝续测: {error}",
                stage_task_id=sid,
                reason_code="simulation_marker_unverifiable",
                blocking_reasons=("simulation_marker_unverifiable",),
            ) from error
        except SimulationReadingsError as error:
            raise ResumeSafetyGateError(
                f"运行 {run_id} 的冻结 Mock 读数快照不可核对，拒绝续测: {error}",
                stage_task_id=sid,
                reason_code="simulation_frozen_readings_invalid",
                blocking_reasons=("simulation_frozen_readings_invalid",),
            ) from error
        except (ConfigurationError, OSError, ValueError, TypeError) as error:
            raise ResumeSafetyGateError(
                f"运行 {run_id} 不在受控 Mock 持久根或身份不明，拒绝续测: {error}",
                stage_task_id=sid,
                reason_code="mock_run_not_in_controlled_root",
                blocking_reasons=("mock_run_not_in_controlled_root",),
            ) from error

    def _reject_simulated_stage_task(self, run_id: str, sid: str) -> None:
        """仿真运行（或仿真标记不可核验）绝不作为真实设备续测依据（失败关闭，零租约零写）。"""
        if self._mock_mode:
            self._require_mock_stage_task(run_id, sid)
            return
        sim_roots = _simulation_roots_for_paths(getattr(self, "paths", None))
        if _simulation_roots_have_container(sim_roots, run_id):
            raise ResumeSafetyGateError(
                f"运行 {run_id} 是仿真根下的一次性仿真运行：仿真结果不得作为真实设备续测依据",
                stage_task_id=sid,
                reason_code="simulation_run_not_resume_basis",
                blocking_reasons=("simulation_run_not_resume_basis",),
            )
        try:
            is_sim = _is_simulated_container_repository(
                self.run_repository, run_id, sim_roots
            )
        except _RECOVERY_BOUNDARY_ERRORS as error:
            raise ResumeSafetyGateError(
                f"无法证明运行 {run_id} 非仿真运行，拒绝作为真实设备续测依据: {error}",
                stage_task_id=sid,
                reason_code="simulation_marker_unverifiable",
                blocking_reasons=("simulation_marker_unverifiable",),
            ) from error
        if is_sim:
            raise ResumeSafetyGateError(
                f"运行 {run_id} 是一次性仿真运行：仿真结果不得作为真实设备续测依据",
                stage_task_id=sid,
                reason_code="simulation_run_not_resume_basis",
                blocking_reasons=("simulation_run_not_resume_basis",),
            )

    def _mock_mode_check(self, run_id: str, sid: str) -> None:
        """Mock 安全门的零租约、零写前置核对；非法身份/冻结输入直接拒绝。"""
        self._require_mock_stage_task(run_id, sid)

    def explicit_continue(self, request: Any, **kwargs: Any) -> Any:
        owner = self._recovery_owner
        if self._mock_mode:
            # 显式继续（含发布恢复窗口）在进入租约前先核对模式、阶段与冻结输入；
            # 拒绝分支保持零租约、零库写、零仪器调用。
            opts = self._coerce_options(
                request,
                **{
                    k: kwargs[k]
                    for k in (
                        "dut_confirmed",
                        "original_data_applicable",
                        "config_action",
                        "config_mismatch_observed",
                        "calibration_source_changed",
                        "restart_request",
                    )
                    if k in kwargs
                },
            )
            if opts.config_action != "new_task":
                sid = opts.stage_task_id
                run_id, _stage = parse_stage_task_id(sid)
                self._mock_mode_check(run_id, sid)
                self._assert_cleanup_confirmed(run_id, sid)
        if owner is not None and kwargs.get("lease") is None:
            opts = self._coerce_options(
                request,
                **{
                    k: kwargs[k]
                    for k in (
                        "dut_confirmed",
                        "original_data_applicable",
                        "config_action",
                        "config_mismatch_observed",
                        "calibration_source_changed",
                        "restart_request",
                    )
                    if k in kwargs
                },
            )
            if opts.config_action != "new_task":
                sid = opts.stage_task_id
                run_id, _stage = parse_stage_task_id(sid)
                self._reject_simulated_stage_task(run_id, sid)
                self._assert_cleanup_confirmed(run_id, sid)
                ro_store = open_resume_store(
                    self.run_repository, run_id, read_only=True, create_schema=False
                )
                preflight = formal_publish_intent._preflight_integrity_guard(ro_store, sid)
                if preflight is not None:
                    raise self._b6_error(sid, str(preflight[0]))
                # 实机主动续测授权边界（阻断 4）：对于将走真实测量循环（连接/上电/开测）的目标，
                # 未授权生产默认门在进入 ownership.session 租约（会重整 ACTIVE 写库）之前即拒绝，
                # 保持零租约、零仪器、.db/-wal/-shm 零字节变化。
                # 发布/交付对账窗口本身零仪器、不开测，仍进入 S3.2 门内完整七类矩阵把关与恢复。
                if not self._real_device_resume_enabled and not self._simulation_or_injected_ports:
                    summary = ro_store.read_summary(sid)
                    status_val = getattr(summary.delivery_status, "value", summary.delivery_status)
                    needs_recovery = bool(owner._needs_recovery_window(ro_store, sid))
                    if status_val == TaskDeliveryStatus.MEASURING.value and not needs_recovery:
                        # 先只读核对完整七类矩阵（不写库、不取租约）：未勾全确认项时给出矩阵具体阻断原因；
                        # 确认齐全仍属未授权实机主动续测时给出 real_device_resume_not_authorized。
                        # 两条分支都在 ownership.session 之前抛出，.db/-wal/-shm 与锁均零变化。
                        detail = ro_store.load_task(sid)
                        cfg_doc = ro_store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
                        cal_ref = next(
                            (r for r in detail.frozen_documents if r.kind is FrozenDocumentKind.CALIBRATION),
                            None,
                        )
                        cal_doc = (
                            ro_store.read_frozen_document(sid, FrozenDocumentKind.CALIBRATION)
                            if (cal_ref is not None or summary.frozen_calibration_sha256 is not None)
                            else None
                        )
                        container_mismatch, _mm_reason = self._check_container_config_snapshot(run_id, cfg_doc)
                        pre_matrix = self.evaluate_matrix(
                            opts,
                            summary=summary,
                            config_document=cfg_doc,
                            calibration_document=cal_doc,
                            calibration_ref_sha256=cal_ref.sha256 if cal_ref is not None else None,
                            calibration_ref_size=cal_ref.byte_size if cal_ref is not None else None,
                            container_mismatch=container_mismatch,
                        )
                        if not pre_matrix.passed:
                            raise ResumeSafetyGateError(
                                f"续测前 S3.2 安全矩阵检查未通过，未进入租约且仪器未连接: {', '.join(pre_matrix.blocking_reasons)}",
                                stage_task_id=sid,
                                reason_code="safety_check_failed",
                                blocking_reasons=pre_matrix.blocking_reasons,
                                report=pre_matrix,
                                check_result=pre_matrix.base_result,
                            )
                        raise self._real_device_resume_refusal(sid)
        return super().explicit_continue(request, **kwargs)

    def _continue_held(self, lease: Any, opts: Any, **kwargs: Any) -> Any:
        cancel_token = kwargs.get("cancellation_token")
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        sid = opts.stage_task_id
        run_id, _stage = parse_stage_task_id(sid)
        if getattr(opts, "config_action", None) != "new_task":
            self._assert_cleanup_confirmed(run_id, sid)
        if self._mock_mode:
            self._reject_simulated_stage_task(run_id, sid)
        owner = self._recovery_owner
        config_action = getattr(opts, "config_action", None)
        if owner is None or config_action == "new_task":
            return super()._continue_held(lease, opts, **kwargs)

        self._reject_simulated_stage_task(run_id, sid)
        self._require_live_lease(lease, run_id)
        target_store = lease.store

        preflight = formal_publish_intent._preflight_integrity_guard(target_store, sid)
        if preflight is not None:
            raise self._b6_error(sid, str(preflight[0]))

        needs_recovery, status_raw = owner._classify_lease_recovery_target(target_store, sid)
        status_val = getattr(status_raw, "value", status_raw)
        # 仅真正未完成测量（MEASURING 且无发布/对账窗口）走原 S3.2 测量路径；
        # MEASURING 但有 pending intent（崩溃在测量完成/发布切换边界）与所有非 MEASURING
        # （PENDING_PUBLISH / PENDING_DELIVERY / DELIVERY_FAILED / REPAIRING / DELIVERED 对账）
        # 都在本方法同一租约内先过安全门再做 S4.1/S4.2 幂等恢复与交付收敛。
        if not needs_recovery and status_val == TaskDeliveryStatus.MEASURING.value:
            # 防御直接经 continue_with_lease / 传入 lease 绕过 explicit_continue 租约前预检的调用。
            self._assert_real_device_resume_allowed(sid)
            return super()._continue_held(lease, opts, **kwargs)

        # 发布/对账恢复窗口（同一持有租约内、恢复写之前先做 S3.2 完整七类安全矩阵判定；零仪器、不开测量尝试）：
        # 完整矩阵（与 S3.2 原 _continue_held 同一参数口径）为唯一判据：操作者确认项、DUT/接线/原数据适用性、
        # 配置变化分支选择、保护清除、冻结配置/校准正文与引用 SHA-256 及容器配置快照核对全部通过才放行。
        self._emit_probe("safety_check_begin", lease, sid)
        summary = target_store.read_summary(sid)
        detail = target_store.load_task(sid)
        config_doc = target_store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
        cal_ref = next(
            (ref for ref in detail.frozen_documents if ref.kind is FrozenDocumentKind.CALIBRATION),
            None,
        )
        summary_cal_sha = summary.frozen_calibration_sha256
        cal_doc: FrozenDocument | None = None
        if cal_ref is not None or summary_cal_sha is not None:
            cal_doc = target_store.read_frozen_document(sid, FrozenDocumentKind.CALIBRATION)
        container_mismatch, _mismatch_reason = self._check_container_config_snapshot(
            run_id, config_doc
        )
        self._require_lease_still_held(lease)
        full_report = self.evaluate_matrix(
            opts,
            summary=summary,
            config_document=config_doc,
            calibration_document=cal_doc,
            calibration_ref_sha256=cal_ref.sha256 if cal_ref is not None else None,
            calibration_ref_size=cal_ref.byte_size if cal_ref is not None else None,
            container_mismatch=container_mismatch,
        )
        self._emit_probe("safety_check", lease, sid, {"passed": full_report.passed, "report": full_report})
        if not full_report.passed:
            raise ResumeSafetyGateError(
                f"续测前 S3.2 安全矩阵检查未通过，未执行发布恢复且仪器未连接: {', '.join(full_report.blocking_reasons)}",
                stage_task_id=sid,
                reason_code="safety_check_failed",
                blocking_reasons=full_report.blocking_reasons,
                report=full_report,
                check_result=full_report.base_result,
            )
        self._require_lease_still_held(lease)

        cfg_ok = hashlib.sha256(config_doc.body).hexdigest() == summary.frozen_config_sha256
        cal_ok = True
        if summary_cal_sha is not None:
            cal_ok = cal_doc is not None and (
                hashlib.sha256(cal_doc.body).hexdigest() == summary_cal_sha
            )
        if not (cfg_ok and cal_ok):
            reasons = []
            if not cfg_ok:
                reasons.append("frozen_config_mismatch")
            if not cal_ok:
                reasons.append("frozen_calibration_digest_mismatch")
            raise ResumeSafetyGateError(
                f"续测前冻结副本核对未通过: {', '.join(reasons)}",
                stage_task_id=sid,
                reason_code="safety_check_failed",
                blocking_reasons=tuple(reasons),
                report=full_report,
                check_result=full_report.base_result,
            )

        call_opts = self._recovery_call_options or {}
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        self._require_lease_still_held(lease)
        self._emit_probe("publish_recovery_begin", lease, sid, {"delivery_status": summary.delivery_status.value})
        rec_outcome = owner._run_s41_under_lease(
            entry="explicit_continue",
            stage_task_id=sid,
            store=target_store,
            ledger_sink_extra=call_opts.get("ledger_sink_extra") or owner._external_ledger_sink,
            hook=call_opts.get("hook"),
            safety_check_passed=True,
            retry_failed=bool(call_opts.get("retry_failed", False)),
            repair=bool(call_opts.get("repair", False)),
        )
        self._require_lease_still_held(lease)
        self._emit_probe("publish_recovery_done", lease, sid, {"window": rec_outcome.window, "success": rec_outcome.success})

        if not rec_outcome.success:
            err = ResumeSafetyGateError(
                f"发布/交付恢复未收敛到已交付（已保留现场，未启动测量）: {rec_outcome.reason or rec_outcome.delivery_status or rec_outcome.window}",
                stage_task_id=sid,
                reason_code=(
                    str(rec_outcome.intent.get("reason") or "publish_recovery_unresolved")
                    if rec_outcome.unresolved and isinstance(rec_outcome.intent, Mapping)
                    else "delivery_not_completed"
                ),
                blocking_reasons=(str(rec_outcome.reason or "publish_recovery_unresolved"),),
                report=full_report,
                check_result=full_report.base_result,
            )
            err.recovery_outcome = rec_outcome
            raise err

        return ExplicitContinueOutcome(
            stage_task_id=sid,
            action="publish_recovery",
            safety_check_id=full_report.safety_check_id,
            report=full_report,
            start_position=None,
            attempt_id=None,
            recovery=None,
            config_sha256=hashlib.sha256(config_doc.body).hexdigest(),
            config_body=config_doc.body,
            calibration_sha256=cal_doc.sha256 if cal_doc is not None else summary.frozen_calibration_sha256,
            calibration_body=cal_doc.body if cal_doc is not None else None,
            measurement_result=rec_outcome,
            measurement_started=False,
            measurement_completed=bool(
                rec_outcome.success and rec_outcome.delivery_status == TaskDeliveryStatus.DELIVERED.value
            ),
            delivery_status=(
                TaskDeliveryStatus.DELIVERED
                if rec_outcome.success
                and rec_outcome.delivery_status == TaskDeliveryStatus.DELIVERED.value
                else rec_outcome.delivery_status
            ),
            lease_used=lease,
        )


class _ResumeStartupPortFacade:
    """续测装配门面：映射阶段去重门内启动，并标记首次真实扫描动作。"""

    _DRIVER_MAPPING_STARTUP_METHODS = frozenset(
        {"setup_driver_amplifier_power", "power_on_driver"}
    )
    _LEAVES_STARTUP_METHODS = frozenset(
        {
            "set_power",
            "set_frequency",
            "set_center_frequency",
            "set_span",
            "rf_output_on",
            "rf_output_off",
            "measure_power_with_average",
            "read_voltage",
            "read_current",
            "power_off_driver",
            "power_off_sequence",
            "close_all",
        }
    )

    def __init__(
        self,
        target: Any,
        on_scan_start: Callable[[], None],
        *,
        check_before_rf: Callable[[], None] | None = None,
        deduplicate_driver_mapping_startup: bool = False,
    ) -> None:
        self._target = target
        self._on_scan_start = on_scan_start
        self._check_before_rf = check_before_rf
        self._driver_mapping_startup_open = deduplicate_driver_mapping_startup
        self._driver_mapping_startup_pending = set(
            self._DRIVER_MAPPING_STARTUP_METHODS
            if deduplicate_driver_mapping_startup
            else ()
        )

    def __getattr__(self, name: str) -> Any:
        target = object.__getattribute__(self, "_target")
        attr = getattr(target, name)
        if not callable(attr):
            return attr
        on_scan_start = object.__getattribute__(self, "_on_scan_start")
        check_before_rf = object.__getattribute__(self, "_check_before_rf")
        deduplicate_startup = name in self._DRIVER_MAPPING_STARTUP_METHODS
        leaves_startup = name in self._LEAVES_STARTUP_METHODS

        def _forward(*args: Any, **kwargs: Any) -> Any:
            if deduplicate_startup:
                pending = object.__getattribute__(self, "_driver_mapping_startup_pending")
                if (
                    object.__getattribute__(self, "_driver_mapping_startup_open")
                    and name in pending
                ):
                    pending.remove(name)
                    if not pending:
                        object.__setattr__(self, "_driver_mapping_startup_open", False)
                    return None
            if leaves_startup:
                object.__setattr__(self, "_driver_mapping_startup_open", False)
            if name in ("set_frequency", "rf_output_on", "measure_power_with_average"):
                on_scan_start()
            if name == "rf_output_on" and check_before_rf is not None:
                check_before_rf()
            return attr(*args, **kwargs)

        return _forward


class _ResumeStartupSleep:
    """续测稳定等待器：保留真实等待及取消令牌响应。"""

    def __init__(self, base: Callable[[float], None] | None) -> None:
        self._base = base

    def __call__(self, seconds: float) -> None:
        if self._base is not None:
            self._base(seconds)
        else:
            time.sleep(seconds)

    def wait_cancellable(self, seconds: float, token: CancellationToken) -> None:
        if self._base is not None and callable(getattr(self._base, "wait_cancellable", None)):
            self._base.wait_cancellable(seconds, token)
            return
        if self._base is not None and self._base is not time.sleep:
            self._base(seconds)
            return
        token.wait(seconds)


class _ResumeStageRecorderAdapter:
    """默认续测装配的阶段记录器适配器：以阶段任务存档为生命周期权威。

    续测任务的 ``resume_state`` / ``delivery_status`` 由 ``stage_task_id`` 在续测库内
    管理（S3.1 原则：不复制到旧 ``RunStatus``/``StageStatus`` 生命周期）。本适配器把
    非终态 manifest 更新委托给真实 ``RunStageRecorder``，但当旧 manifest 的阶段或
    整运行已处于终态（例如前置校准已导入 ``completed``）时，不让旧运行级记账阻断已
    写入正式结果库并迁入 ``PENDING_PUBLISH`` 的阶段任务。
    """

    def __init__(self, recorder: RunStageRecorder, run_repository: Any, run_id: str) -> None:
        self._recorder = recorder
        self._repo = run_repository
        self._run_id = run_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._recorder, name)

    def start(self, stage: str, **kwargs: Any) -> Any:
        manifest = self._repo.load_manifest(self._run_id)
        if stage_start_block_reason(manifest, stage) is None:
            return self._recorder.start(stage, **kwargs)
        return manifest

    def skip(self, stage: str, **kwargs: Any) -> Any:
        manifest = self._repo.load_manifest(self._run_id)
        if manifest.status in TERMINAL_RUN_STATUSES or manifest.stage(stage).status is not StageStatus.PENDING:
            return manifest
        return self._recorder.skip(stage, **kwargs)

    def fail(self, stage: str, error: str, **kwargs: Any) -> Any:
        # 续测生命周期不推进到旧 RunStatus/StageStatus 终态（与 record_resumable_interruption 一致）。
        manifest = self._repo.load_manifest(self._run_id)
        if hasattr(self._recorder, "record_resumable_interruption"):
            try:
                return self._recorder.record_resumable_interruption(stage, str(error), kind="abnormal_exit")
            except builtins.Exception:
                pass
        return manifest

    def cancel(self, stage: str, reason: str = "", **kwargs: Any) -> Any:
        manifest = self._repo.load_manifest(self._run_id)
        if hasattr(self._recorder, "record_resumable_interruption"):
            try:
                return self._recorder.record_resumable_interruption(stage, str(reason or "停止"), kind="manual_stop")
            except builtins.Exception:
                pass
        return manifest

    def complete_with_stage_result(self, stage: str, reference: Any, **kwargs: Any) -> Any:
        manifest = self._repo.load_manifest(self._run_id)
        record = manifest.stage(stage)
        if (
            manifest.status in TERMINAL_RUN_STATUSES
            or record.status in TERMINAL_STAGE_STATUSES
            or record.status not in (StageStatus.PENDING, StageStatus.RUNNING)
        ):
            return manifest
        return self._recorder.complete_with_stage_result(stage, reference, **kwargs)

    def complete_run(self, **kwargs: Any) -> Any:
        manifest = self._repo.load_manifest(self._run_id)
        if manifest.status is RunStatus.COMPLETED:
            return manifest
        unfinished = [
            name for name, record in manifest.stages.items()
            if record.status not in (StageStatus.COMPLETED, StageStatus.SKIPPED)
        ]
        if unfinished or manifest.status in TERMINAL_RUN_STATUSES:
            return manifest
        return self._recorder.complete_run(**kwargs)


def _decode_resume_calibration_inputs(
    context: Any,
    *,
    target_frequencies: tuple[float, ...] | None = None,
    run_repository: Any = None,
) -> tuple[Mapping[str, Any] | None, DriverMappingInput | None]:
    """从任务副本恢复并严格校验校准输入，返回 ``(loss_data, DriverMappingInput|None)``。

    存储契约中 `CALIBRATION` 按 ``(stage_task_id, kind)`` 唯一一行，其正文是单份校准
    文档（正式 `cable_loss` 结果 / 旧 `cable_losses` 映射 / 正式 v2.0 `driver_power_mapping`
    结果），不是 `loss_data`/`driver_mapping` 信封，也不接受只含路径的引用文档或外部
    ``source_path``。本行冻结正文必须是目标阶段所需校准类型之一：驱放映射恒为线损；
    主功放无驱动为线损、驱动模式为本行线损配同库已完成交付的兄弟驱放存档点（或本行
    驱放映射配同库已完成交付的兄弟线损存档点）。无法取得完整合法配对时抛 ``ValueError``，
    由调用方在上电前拒绝。
    """
    sid_parts = str(context.stage_task_id).split(":")
    stage = getattr(context, "stage", None) or sid_parts[1]
    run_id = getattr(context, "run_id", None) or sid_parts[0]
    body = getattr(context, "calibration_body", None)
    store = getattr(context, "store", None)
    run_config = getattr(context, "run_config", None) or {}
    driver_enabled = _run_config_driver_enabled(run_config, stage)

    own_kind: str | None = None
    loss_data: Mapping[str, Any] | None = None
    driver_mapping: DriverMappingInput | None = None
    if body is None:
        if stage != "cable_loss":
            raise ValueError("任务副本缺少冻结 CALIBRATION 正文，拒绝开测")
        return None, None
    own_kind, loss_data, driver_mapping = _parse_single_calibration_document(body)

    if stage == "cable_loss":
        return None, None

    freqs = tuple(target_frequencies or ())
    if stage == "driver_mapping":
        if own_kind != "cable_loss" or loss_data is None:
            raise ValueError("驱放映射阶段的 CALIBRATION 正文必须是线损（cable_loss）校准文档")
        _validate_loss_for_frequencies(loss_data, freqs)
        return loss_data, None

    if stage == "amplifier":
        if driver_enabled:
            if own_kind == "driver_power_mapping" and driver_mapping is not None:
                # 本行冻结驱放映射，线损取自同一库已完成交付的兄弟线损任务副本。
                loss_data = (
                    _sibling_cable_loss_inputs(
                        store,
                        run_id,
                        target_frequencies=freqs,
                        run_repository=run_repository,
                    )
                    if store is not None
                    else None
                )
            elif own_kind == "cable_loss" and loss_data is not None:
                # 本行冻结线损，驱放映射取自同一库已完成交付的兄弟驱放任务副本。
                driver_mapping = (
                    _sibling_driver_mapping_input(
                        store, run_id, run_repository, target_frequencies=freqs
                    )
                    if store is not None and run_repository is not None
                    else None
                )
            else:
                raise ValueError("驱动模式主功放的 CALIBRATION 正文类型无效")
            if loss_data is None:
                raise ValueError("驱动模式主功放缺少配对的线损校准任务副本，拒绝上电")
            if not isinstance(driver_mapping, DriverMappingInput):
                raise ValueError("驱动模式主功放缺少配对的有效驱动映射校准任务副本（DriverMappingInput），拒绝上电")
        else:
            if own_kind != "cable_loss" or loss_data is None:
                raise ValueError("未启用驱动模式的主功放 CALIBRATION 正文必须是线损校准文档")
        _validate_loss_for_frequencies(
            loss_data, freqs, consumer="amplifier", driver_enabled=driver_enabled
        )
        return loss_data, (driver_mapping if driver_enabled else None)

    raise ValueError(f"未知阶段 {stage}，无法解析校准输入")


def _parse_single_calibration_document(
    body: bytes | bytearray | str,
) -> tuple[str, Mapping[str, Any] | None, DriverMappingInput | None]:
    raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ValueError(f"冻结 CALIBRATION 正文不是合法 UTF-8 JSON: {error}") from error
    if not isinstance(doc, Mapping):
        raise ValueError("冻结 CALIBRATION 正文 JSON 根节点必须是对象")
    if read_stage_result_reference(doc) is not None or (
        "path" in doc and "sha256" in doc and "cable_losses" not in doc
    ):
        raise ValueError("冻结 CALIBRATION 正文是结果引用/指针文档而非校准正文，不能替代任务副本正文")
    if "measurement_type" not in doc and ("loss_data" in doc or "driver_mapping" in doc):
        raise ValueError("不支持假定 loss_data/driver_mapping 信封格式；CALIBRATION 正文须为单份校准文档")
    if "measurement_type" in doc:
        result = measurement_result_from_document(doc)
        if result.status is not MeasurementStatus.COMPLETED:
            raise ValueError(f"校准结果状态必须为 completed，收到 {result.status.value}")
        if result.measurement_type is MeasurementType.CABLE_LOSS:
            table = CableLossTable.from_mapping(doc["cable_losses"], source="线损输入")
            if not table.profiles:
                raise ValueError("线损校准 cable_losses 不能为空")
            normalized = dict(LoadedResultInputReader().read_cable_loss_result(result))
            return "cable_loss", normalized, None
        if result.measurement_type is MeasurementType.DRIVER_POWER_MAPPING:
            dm_input = LoadedResultInputReader().read_driver_mapping_result(result)
            if not isinstance(dm_input, DriverMappingInput):
                raise ValueError("驱动映射校准输入未解析为 DriverMappingInput")
            return "driver_power_mapping", None, dm_input
        raise ValueError(f"测量类型 {result.measurement_type.value} 不是线损或驱动映射校准结果")

    loss_input = LoadedResultInputReader._cable_loss_input(doc)
    table = CableLossTable.from_mapping(loss_input["cable_losses"], source="线损输入")
    if not table.profiles:
        raise ValueError("线损校准 cable_losses 不能为空")
    return "cable_loss", dict(loss_input), None


def _run_config_driver_enabled(run_config: Mapping[str, Any], stage: str) -> bool:
    if stage == "driver_mapping":
        return True
    if stage != "amplifier":
        return False
    mode = run_config.get("driver_mode")
    if mode is None and isinstance(run_config.get("test_plan"), Mapping):
        mode = run_config["test_plan"].get("driver_mode")
    if isinstance(mode, Mapping):
        return bool(mode.get("enabled", False))
    return bool(run_config.get("driver_enabled", False))


def _validate_loss_for_frequencies(
    loss_data: Mapping[str, Any],
    freqs: tuple[float, ...],
    *,
    consumer: str = "driver_mapping",
    driver_enabled: bool = True,
) -> None:
    _validate_imported_cable_loss(
        loss_data,
        frequencies=tuple(freqs),
        consumer=consumer,
        driver_enabled=driver_enabled,
    )


def _sibling_cable_loss_inputs(
    store: Any,
    run_id: str,
    *,
    target_frequencies: tuple[float, ...] = (),
    run_repository: Any = None,
) -> Mapping[str, Any] | None:
    """优先从同库已完成交付的线损兄弟任务重建；兄弟行缺失时回退容器 manifest 已登记线损。"""
    result = _sibling_cable_loss_inputs_from_store(
        store, run_id, target_frequencies=target_frequencies
    )
    if result is not None:
        return result
    return _manifest_cable_loss_inputs(
        run_repository,
        run_id,
        target_frequencies=target_frequencies,
        paths=getattr(store, "_run_paths", None),
    )


def _sibling_cable_loss_inputs_from_store(
    store: Any,
    run_id: str,
    *,
    target_frequencies: tuple[float, ...] = (),
) -> Mapping[str, Any] | None:
    """从同一续测库内已完成交付的线损兄弟任务正式轮次重建线损校准文档。"""
    sid = f"{run_id}:cable_loss"
    try:
        summary = store.read_summary(sid)
    except ResumeStoreError:
        return None
    if summary.delivery_status is TaskDeliveryStatus.MEASURING:
        return None
    protection = summary.protection
    if protection is not None and protection.blocks_resume:
        return None
    try:
        formal_round = store.read_formal_result_round(sid)
    except (ResumeStoreError, AttributeError):
        return None
    detail = store.load_task(sid)
    path1: dict[float, float] = {}
    path2: dict[float, float] = {}
    for item in detail.points:
        if item.point.scan_round != formal_round.scan_round or not item.is_valid_measured_point:
            continue
        path = item.point.path
        loss = item.values.get("loss_db")
        if path in ("path1", "path2") and isinstance(loss, (int, float)) and not isinstance(loss, bool):
            if path == "path1":
                path1[float(item.point.frequency_ghz)] = float(loss)
            else:
                path2[float(item.point.frequency_ghz)] = float(loss)
    freqs = sorted(set(path1) & set(path2))
    if not freqs or any(float(f) not in path1 or float(f) not in path2 for f in target_frequencies):
        return None
    driver_enabled = True
    try:
        cfg_doc = store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
        cfg_doc_data = json.loads(cfg_doc.body.decode("utf-8"))
        inner = cfg_doc_data.get("run_config") if isinstance(cfg_doc_data.get("run_config"), Mapping) else cfg_doc_data
        if isinstance(inner, Mapping):
            plan = inner.get("test_plan") if isinstance(inner.get("test_plan"), Mapping) else inner
            if isinstance(plan, Mapping) and isinstance(plan.get("driver_mode"), Mapping):
                driver_enabled = bool(plan["driver_mode"].get("enabled", False))
            else:
                driver_enabled = bool(plan.get("driver_enabled", True)) if isinstance(plan, Mapping) else True
    except (ResumeStoreError, ValueError, UnicodeDecodeError, TypeError):
        driver_enabled = True
    try:
        profiles = {
            Frequency.from_ghz(freq): calculate_cable_losses(
                Decibels(path1[freq]), Decibels(path2[freq]), driver_enabled=driver_enabled
            )
            for freq in freqs
        }
        table = CableLossTable(profiles)
        doc = {"cable_losses": table.to_document()}
        # 通过与外部线损输入一致的入口复核结构。
        LoadedResultInputReader._cable_loss_input(doc)
        return doc
    except (ValueError, TypeError, KeyError):
        return None


def _sibling_driver_mapping_input(
    store: Any,
    run_id: str,
    run_repository: Any,
    *,
    target_frequencies: tuple[float, ...] = (),
) -> DriverMappingInput | None:
    """从同一续测库内已完成交付的驱放兄弟任务重建 ``DriverMappingInput``。

    目标功率网格取自兄弟任务自身冻结配置；每个频点选取最新完整有效非保护且目标点
    齐、具有不同 raw probe 支撑的扫描轮次，再通过正式输入校验生成 ``DriverMappingInput``。
    """
    from_store = _sibling_driver_mapping_input_from_store(
        store,
        run_id,
        run_repository,
        target_frequencies=target_frequencies,
    )
    if from_store is not None:
        return from_store
    return _manifest_driver_mapping_input(
        run_repository,
        run_id,
        target_frequencies=target_frequencies,
        paths=getattr(store, "_run_paths", None),
    )


def _sibling_driver_mapping_input_from_store(
    store: Any,
    run_id: str,
    run_repository: Any,
    *,
    target_frequencies: tuple[float, ...] = (),
) -> DriverMappingInput | None:
    """从同一续测库内已完成交付的驱放兄弟任务重建 ``DriverMappingInput``（不含 manifest 回退）。"""
    sid = f"{run_id}:driver_mapping"
    try:
        summary = store.read_summary(sid)
    except ResumeStoreError:
        return None
    if summary.delivery_status is TaskDeliveryStatus.MEASURING:
        return None
    protection = summary.protection
    if protection is not None and protection.blocks_resume:
        return None
    try:
        cfg_doc = store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
        cfg_payload = json.loads(cfg_doc.body.decode("utf-8"))
        inner_run_config = cfg_payload.get("run_config") if isinstance(cfg_payload.get("run_config"), Mapping) else cfg_payload
        sib_loaded = load_run_configuration(
            run_repository, run_id, payload=dict(inner_run_config)
        )
        if not sib_loaded.valid:
            return None
        from application.measurements.driver_mapping import _service_config
        from application.measurements.driver_mapping_service import DriverPowerMappingService

        svc_cfg = _service_config(sib_loaded.configuration)
        ordered_targets = tuple(item.dbm for item in DriverPowerMappingService._target_powers(svc_cfg))
        configured_freqs = tuple(float(v) for v in sib_loaded.configuration.test_plan.frequencies)
    except (ResumeStoreError, ValueError, TypeError, KeyError, UnicodeDecodeError):
        return None

    detail = store.load_task(sid)
    frequencies = tuple(f for f in configured_freqs)
    try:
        sib_grid = PlannedMeasurementGrid(
            stage_task_id=sid,
            stage="driver_mapping",
            frequencies=tuple(frequencies),
            target_inputs_dbm=ordered_targets,
        )
        selected = select_driver_mapping_formal_rounds(
            detail.rounds, detail.points, sib_grid, require_all_frequencies=True
        )
    except (ResumeContractError, ValueError, TypeError):
        return None
    raw_by_round_freq: dict[tuple[int, float], dict[float, dict[str, float]]] = {}
    target_by_round_freq: dict[tuple[int, float], dict[float, dict[str, float]]] = {}
    for item in detail.points:
        if not item.is_valid_measured_point:
            continue
        point = item.point
        freq = float(point.frequency_ghz)
        rnd = int(point.scan_round)
        values = item.values
        src = values.get("source_power_dbm")
        out = values.get("driver_output_power_dbm")
        if src is None or out is None:
            continue
        src_f = float(src)
        out_f = float(out)
        if point.kind == POINT_KIND_DRIVER_RAW and point.source_power_dbm is not None:
            bucket = raw_by_round_freq.setdefault((rnd, freq), {})
            if src_f not in bucket:
                bucket[src_f] = {
                    "source_power_dbm": src_f,
                    "driver_output_power_dbm": out_f,
                    "gain_db": float(values.get("gain_db", out_f - src_f)),
                }
        elif point.kind == POINT_KIND_TARGET and point.target_input_dbm is not None:
            t_bucket = target_by_round_freq.setdefault((rnd, freq), {})
            tval = float(point.target_input_dbm)
            if tval not in t_bucket:
                t_bucket[tval] = {
                    "target_input_power_dbm": tval,
                    "source_power_dbm": src_f,
                    "driver_output_power_dbm": out_f,
                }

    raw_rows_doc: dict[str, list[dict[str, float]]] = {}
    target_doc: dict[str, list[dict[str, float]]] = {}
    target_set = {float(t) for t in ordered_targets}
    ordered_freqs = sorted(float(f) for f in selected)
    for freq in ordered_freqs:
        valid_completed_rounds = {int(r.scan_round) for r in detail.rounds if r.is_valid_completed}
        candidate_rounds = sorted(
            {
                rnd for (rnd, f) in target_by_round_freq
                if f == freq and rnd in valid_completed_rounds
            },
            reverse=True,
        )
        chosen_rnd: int | None = None
        for rnd in candidate_rounds:
            if set(target_by_round_freq.get((rnd, freq), {})) != target_set:
                continue
            if not driver_mapping_frequency_round_has_distinct_raw_support(
                detail.points,
                frequency_ghz=freq,
                scan_round=rnd,
                target_inputs_dbm=tuple(ordered_targets),
            ):
                continue
            chosen_rnd = rnd
            break
        if chosen_rnd is None:
            return None
        raw_bucket = raw_by_round_freq.get((chosen_rnd, freq), {})
        t_bucket = target_by_round_freq.get((chosen_rnd, freq), {})
        if not raw_bucket or len(t_bucket) != len(ordered_targets):
            return None
        key = Frequency.from_ghz(freq).key
        raw_rows_doc[key] = [raw_bucket[src] for src in sorted(raw_bucket)]
        target_doc[key] = [t_bucket[t] for t in sorted(t_bucket)]

    target_doc = {
        key: sorted(rows, key=lambda item: item["target_input_power_dbm"])
        for key, rows in target_doc.items()
    }
    driver_mapping_raw: list[DriverMappingRawPoint] = []
    driver_mapping_target: list[DriverMappingTargetPoint] = []
    for key, rows in raw_rows_doc.items():
        for row in rows:
            driver_mapping_raw.append(
                DriverMappingRawPoint(
                    frequency_ghz=key,
                    source_power_dbm=row["source_power_dbm"],
                    driver_output_power_dbm=row["driver_output_power_dbm"],
                    gain_db=row["gain_db"],
                )
            )
    for key, rows in target_doc.items():
        for row in rows:
            driver_mapping_target.append(
                DriverMappingTargetPoint(
                    frequency_ghz=key,
                    target_input_power_dbm=row["target_input_power_dbm"],
                    source_power_dbm=row["source_power_dbm"],
                    driver_output_power_dbm=row["driver_output_power_dbm"],
                )
            )
    try:
        dm_input = DriverMappingInput(
            raw_points=tuple(driver_mapping_raw),
            target_points=tuple(driver_mapping_target),
        )
        # 与正式驱动映射结果文档一致的双层契约字段再校验一次，避免只构造内存对象的旁路。
        from application.dto import DriverPowerMappingMeasurementResult

        formal = DriverPowerMappingMeasurementResult(
            run_id=run_id,
            status=MeasurementStatus.COMPLETED,
            raw_points=tuple(driver_mapping_raw),
            target_points=tuple(driver_mapping_target),
        )
        dm_input = DriverMappingInput.from_result(formal)
        if target_frequencies:
            covered = {Frequency.from_document_key(p.frequency_ghz) for p in dm_input.target_points}
            for freq in target_frequencies:
                if Frequency.from_ghz(float(freq)) not in covered:
                    return None
        return dm_input
    except (ValueError, TypeError, KeyError):
        return None


def _container_paths_for_repository(
    run_repository: Any, explicit: PathService | None = None
) -> PathService:
    if explicit is not None:
        return explicit
    root = Path(run_repository.root).expanduser().resolve()
    for parent in (root, *root.parents):
        if parent.name == "test_results":
            return PathService(parent.parent)
    return DEFAULT_PATHS


def _manifest_calibration_loaded(
    run_repository: Any,
    run_id: str,
    stage: str,
    *,
    paths: PathService | None = None,
) -> LoadedStageResult | None:
    """只加载同一容器 manifest 已登记的指定阶段正式结果（经引用与阶段仓储双重校验）。"""
    if run_repository is None:
        return None
    from application.run_stages import resolve_stage_result_reference

    try:
        manifest = run_repository.load_manifest(run_id)
        stage_record = manifest.stage(stage)
        rel_pointer = getattr(stage_record, "result", None)
        if not isinstance(rel_pointer, str) or not rel_pointer:
            return None
        pointer_doc = run_repository.read_run_json(run_id, rel_pointer)
        reference = read_stage_result_reference(pointer_doc)
        if reference is None:
            return None
        ref_path = Path(reference.path)
        resolved_paths = paths
        if resolved_paths is None:
            # 指针路径形如 <root>/test_results/<stage>/<file>：回推数据根以匹配阶段目录边界。
            for parent in (ref_path.parent, *ref_path.parent.parents):
                if parent.name == "test_results":
                    resolved_paths = PathService(parent.parent)
                    break
        resolved_paths = _container_paths_for_repository(run_repository, resolved_paths)
        stage_repo = FileStageResultRepository(paths=resolved_paths)
        return resolve_stage_result_reference(
            pointer_doc, stage_repo, stage=stage
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ResumeStoreError, StageInputUnavailable):
        return None


def _manifest_driver_mapping_input(
    run_repository: Any,
    run_id: str,
    *,
    target_frequencies: tuple[float, ...] = (),
    paths: PathService | None = None,
) -> DriverMappingInput | None:
    """回退只读取同一容器 manifest 已登记的驱放正式结果（绝不读外部可变路径）。"""
    loaded = _manifest_calibration_loaded(
        run_repository, run_id, "driver_mapping", paths=paths
    )
    if loaded is None:
        return None
    try:
        dm_input = LoadedResultInputReader().read_driver_mapping_result(loaded.result)
    except (ValueError, TypeError, KeyError, StageInputUnavailable):
        return None
    if not isinstance(dm_input, DriverMappingInput):
        return None
    if target_frequencies:
        covered = {
            Frequency.from_document_key(point.frequency_ghz)
            for point in dm_input.target_points
        }
        for freq in target_frequencies:
            if Frequency.from_ghz(float(freq)) not in covered:
                return None
    return dm_input


def _manifest_cable_loss_inputs(
    run_repository: Any,
    run_id: str,
    *,
    target_frequencies: tuple[float, ...] = (),
    paths: PathService | None = None,
) -> Mapping[str, Any] | None:
    """回退只读取同一容器 manifest 已登记的线损正式结果（绝不读外部可变路径）。"""
    loaded = _manifest_calibration_loaded(
        run_repository, run_id, "cable_loss", paths=paths
    )
    if loaded is None:
        return None
    try:
        loss_doc = dict(LoadedResultInputReader().read_cable_loss_result(loaded.result))
        table = CableLossTable.from_mapping(loss_doc["cable_losses"], source="线损输入")
        if not table.profiles:
            return None
        _validate_loss_for_frequencies(
            loss_doc, target_frequencies, consumer="driver_mapping"
        )
    except (ValueError, TypeError, KeyError, StageInputUnavailable):
        return None
    return loss_doc


# ---------------------------------------------------------------------------
# S5.1 生产组合根续测收口：只读发现、管理写入、安全门与三入口 S4.1 唯一恢复委托。
# 本段只做组合与委托：R1–R5 唯一分类/执行引用 ``formal_publish_intent``，W1–W7
# 唯一分类/对账引用 ``formal_publish_intent``，正式正文构造引用同一
# ``application.resume.formal_result_builder``（经 S4.1 内部调用）；不写第二套规则。
# ---------------------------------------------------------------------------


class _ReadOnlyContainerStoreRouter:
    """按 ``stage_task_id`` 把只读调用路由到目标容器 ``read_only=True`` store。

    每次底层句柄都以 ``SqliteResumeStore.for_production(path, read_only=True,
    create_schema=False)`` 构造，``SqliteResumeStore`` 每次查询自行以 ``mode=ro`` +
    ``PRAGMA query_only=ON`` 短连接读取并在返回前关闭；本路由不缓存任何 SQLite 连接、
    不建库、不建 schema、不打开写连接、不取会话锁、不做 WAL checkpoint。
    """

    read_only = True

    def __init__(
        self, roots: tuple[Path, ...], *, layout_repository: Any = None
    ) -> None:
        self._roots = tuple(Path(root) for root in roots if root is not None)
        self._layout_repository = layout_repository

    def _db_path_for(self, root: Path, run_id: str) -> Path:
        if self._layout_repository is not None and Path(self._layout_repository.root) == Path(root):
            return Path(self._layout_repository.layout(run_id).resume_store_path)
        return Path(root) / run_id / "resume.sqlite3"

    def _controlled_db_path(self, root: Path, run_id: str) -> Path | None:
        """返回受控根内且不经过链接/联接的库路径；越界、别名或非候选返回 None。"""
        if is_link_or_junction(root) or not root.is_dir():
            return None
        db_path = self._db_path_for(root, run_id)
        run_directory = db_path.parent
        if is_link_or_junction(run_directory) or is_link_or_junction(db_path):
            return None
        try:
            resolved_root = root.resolve()
            resolved_run = run_directory.resolve()
            resolved_db = db_path.resolve()
        except (OSError, RuntimeError):
            return None
        if (
            not same_absolute_path(run_directory.parent, root)
            or resolved_run.parent != resolved_root
            or not resolved_run.is_relative_to(resolved_root)
            or not same_absolute_path(db_path.parent, run_directory)
            or resolved_db.parent != resolved_run
            or not resolved_db.is_relative_to(resolved_run)
        ):
            return None
        try:
            info = os.stat(db_path, follow_symlinks=False)
        except FileNotFoundError:
            info = None
        except OSError:
            return None
        if info is not None and info.st_nlink > 1:
            return None
        return db_path

    def _existing_db_paths(self) -> tuple[Path, ...]:
        seen: set[str] = set()
        paths: list[Path] = []
        for root in self._roots:
            if is_link_or_junction(root) or not root.is_dir():
                continue
            for child in sorted(root.iterdir(), key=lambda item: item.name):
                if not child.is_dir() or is_link_or_junction(child):
                    continue
                db_path = self._controlled_db_path(root, child.name)
                if db_path is None or not db_path.is_file():
                    continue
                key = os.path.normcase(os.path.abspath(str(db_path.resolve())))
                if key not in seen:
                    seen.add(key)
                    paths.append(db_path)
        return tuple(paths)

    def _store_for_db(self, db_path: Path) -> SqliteResumeStore:
        return SqliteResumeStore.for_production(
            db_path, read_only=True, create_schema=False
        )

    def _store_for_sid(self, stage_task_id: str) -> SqliteResumeStore:
        run_id, _stage = parse_stage_task_id(stage_task_id)
        for root in self._roots:
            db_path = self._controlled_db_path(root, run_id)
            if db_path is not None and db_path.is_file():
                return self._store_for_db(db_path)
        raise ResumeStoreError(
            f"续测 SQLite 库不存在: {run_id}",
            stage_task_id=stage_task_id,
            operation="read_only_discovery",
            reason_code="store_not_found",
        )

    def list_tasks(self) -> tuple[Any, ...]:
        summaries: list[Any] = []
        for db_path in self._existing_db_paths():
            summaries.extend(self._store_for_db(db_path).list_tasks())
        return tuple(summaries)

    def load_task(self, stage_task_id: str) -> Any:
        return self._store_for_sid(stage_task_id).load_task(stage_task_id)

    def read_summary(self, stage_task_id: str) -> Any:
        return self._store_for_sid(stage_task_id).read_summary(stage_task_id)

    def read_progress(self, stage_task_id: str) -> Any:
        return self._store_for_sid(stage_task_id).read_progress(stage_task_id)

    def read_frozen_document(self, stage_task_id: str, kind: FrozenDocumentKind) -> Any:
        return self._store_for_sid(stage_task_id).read_frozen_document(stage_task_id, kind)


@dataclass(frozen=True)
class ResumeRecoveryOutcome:
    """S5.1 三个生产恢复入口的统一结构化返回（内部完全委托 S4.1）。"""

    entry: str
    stage_task_id: str
    success: bool
    window: str
    windows: tuple[str, ...] = ()
    rule: str | None = None
    delivery_status: Any = None
    intent: Mapping[str, Any] | None = None
    reference: Any = None
    measurement_id: str | None = None
    removed_staging: tuple[str, ...] = ()
    retained_staging: tuple[str, ...] = ()
    manifest_initialized: bool = False
    manifest_registered_now: bool = False
    reason: str | None = None
    ledger_entries: tuple[Mapping[str, Any], ...] = ()
    safety_check_passed: bool | None = None
    continue_outcome: Any = None
    s41_outcome: Any = None
    s42_outcome: Any = None
    reason_code: str | None = None

    @property
    def unresolved(self) -> bool:
        return bool(
            isinstance(self.intent, Mapping)
            and self.intent.get("status") == "unresolved"
        )


@dataclass(frozen=True)
class StartupCoordinationReport:
    """一次生产启动协调恢复钩子的结构化报告（只读预筛 + 租约内逐目标恢复）。"""

    targets: tuple[str, ...] = ()
    outcomes: tuple[ResumeRecoveryOutcome, ...] = ()
    skipped_non_windows: tuple[str, ...] = ()

    @property
    def all_success(self) -> bool:
        return all(out.success for out in self.outcomes)


class ProductionResumeServices:
    """生产组合根注入到 coordinator 的续测端口集合与三入口恢复门面。

    三个恢复入口（``startup_recover`` / ``explicit_continue_recover`` /
    ``management_recover``）均在自身内部通过同一 ``ResumeSessionOwnership``
    取得 S1.4b ``ResumeSessionLease``（进入时自动重整遗留 ACTIVE 尝试），
    随后只对目标 ``stage_task_id`` 调用 S4.1 分类与执行实现：

    - 启动协调 / 管理写入恢复：零仪器连接、零校准输入重读外部路径；
    - ``MEASURING`` 且无发布/对账窗口时委托 S3.2 原测量循环（在同一租约内先检查后连接/上电/开测）；
      发布/对账窗口先在同一租约内执行 S3.2 确认矩阵与冻结副本 SHA-256 核对，通过后再委托 S4.1 恢复。
    """

    def __init__(
        self,
        *,
        runs_root: Path,
        run_repository: Any,
        ownership: Any = None,
        discovery_roots: tuple[Path, ...] | None = None,
        paths: PathService | None = None,
        simulation_paths: PathService | None = None,
        simulation_resume_paths: PathService | None = None,
        safety_gate_factory: Callable[..., Any] | None = None,
        ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
        real_device_resume_enabled: bool = False,
        mode: str = "formal",
    ) -> None:
        if mode not in ("formal", "hardware", "mock", "simulation_mock"):
            raise ValueError(f"未知续测服务模式: {mode!r}")
        self.mode = "mock" if mode in ("mock", "simulation_mock") else "formal"
        self.runs_root = Path(runs_root)
        self.run_repository = run_repository
        self.paths = paths
        self.simulation_paths = simulation_paths
        self.simulation_resume_paths = simulation_resume_paths
        if self.mode == "mock":
            candidate = (
                simulation_resume_paths
                if simulation_resume_paths is not None
                else paths if paths is not None else DEFAULT_PATHS
            )
            self._mock_scope = _simulation_resume_scope_for_paths(candidate)
        else:
            self._mock_scope = None
        self.real_device_resume_enabled = bool(real_device_resume_enabled)
        self.ownership = (
            ownership
            if ownership is not None
            else create_resume_session_ownership(run_repository=run_repository)
        )
        self._external_ledger_sink = ledger_sink
        self.ledger_entries: list[dict[str, Any]] = []
        self._safety_gate_factory = safety_gate_factory
        if self.mode == "mock" and self._mock_scope is not None:
            expected_discovery_root = self._mock_scope.simulation_resume_runs_root
            if discovery_roots is not None and any(
                not same_absolute_path(root, expected_discovery_root)
                for root in discovery_roots
            ):
                raise ConfigurationError(
                    "Mock 续测发现根必须绑定显式持久根运行目录"
                )
            roots = (Path(expected_discovery_root),)
        else:
            roots = (
                tuple(discovery_roots)
                if discovery_roots is not None
                else (self.runs_root,)
            )
        self.discovery_store = _ReadOnlyContainerStoreRouter(
            roots, layout_repository=run_repository
        )
        self.discovery = ResumeDiscoveryService(store=self.discovery_store)
        self.management = create_resume_management_service(
            run_repository=run_repository,
            ownership=self.ownership,
            storage_locks=run_repository,
            mock_scope=self._mock_scope if self.mode == "mock" else None,
        )
        self._startup_hook_lock = threading.Lock()
        self._startup_hook_completed = False
        self.last_startup_report: StartupCoordinationReport | None = None
        self.last_management_recovery_outcomes: list[ResumeRecoveryOutcome] = []
        self._management_recovery_hook_enabled = True
        # 管理写入入口恢复挂接在 ResumeManagementService 的「重新开始」动作（真实 ResumeManagementPort
        # 调用链：UI restart_loaded_resume_task / ResumeSession.restartTask / VM.restart_task →
        # management.restart_task）。本类只做锁外预检与调度，恢复写本身只在持有有效租约内执行。
        post_restart_hook = getattr(self, "_on_management_restart_completed", None)
        if callable(getattr(self.management, "restart_task", None)) and isinstance(
            self.management, _ManagedWriteResumeManagementService
        ):
            self.management._post_restart_recovery_hook = post_restart_hook
        self.safety_gate = self.create_safety_gate(
            enable_delivery_archive=True
        )

    def install_on_coordinator(self, coordinator: Any) -> "ProductionResumeServices":
        """把生产续测端口注入协调器（重复传入同一实例时幂等返回），并挂启动协调钩子。

        - 端口引用照常幂等赋值；``resume_startup_recovery`` / ``resume_explicit_continue_recovery`` /
          ``resume_management_recovery`` 也直接指向三入口方法（保持既有检视契约）；
        - 同时在生产协调器挂载 ``resume_startup_coordination_hook``（启动协调恢复入口），供
          启动收尾回调（如 QML ``add_finalization_settled_observer`` / ``add_instrument_recovery_settled_observer``）
          调用；首次安装到生产协调器时触发一次幂等启动协调恢复（失败只记日志不阻断启动）。
        """
        if coordinator is None:
            return self
        first_install = getattr(coordinator, "resume_services", None) is not self
        coordinator.resume_services = self
        coordinator.resume_discovery = self.discovery
        coordinator.resume_management = self.management
        coordinator.resume_safety_gate = self.safety_gate
        coordinator.resume_session_ownership = self.ownership
        coordinator.resume_recovery = self
        coordinator.resume_startup_recovery = self.startup_recover
        coordinator.resume_explicit_continue_recovery = self.explicit_continue_recover
        coordinator.resume_management_recovery = self.management_recover
        coordinator.resume_startup_coordination_hook = self.startup_coordination_hook
        # 保证 QML/控制器里若已提前构造过 ResumeManagementViewModel，其安全门引用同步为最新实例
        coordinator.resume_startup_coordinator = self
        if first_install:
            self.run_startup_coordination_safely()
        return self

    # -- ResumeManagementPort 形状便利方法（委托自身 management） --------------
    def _guard_management_target(self, stage_task_id: Any) -> None:
        """管理入口按显式模式拒绝跨模式/越界目标，校验失败保持零写入。"""
        from application.resume.management_service import ResumeManagementError

        try:
            run_id, _stage = parse_stage_task_id(stage_task_id)
        except (ResumeContractError, TypeError, ValueError) as error:
            raise ResumeManagementError(
                f"管理目标阶段任务标识非法: {stage_task_id!r}",
                reason_code="stage_task_identity_invalid",
            ) from error
        reason = self._target_refusal_reason(run_id)
        if reason is not None:
            raise ResumeManagementError(
                f"管理目标 {stage_task_id} 不属于当前显式模式受控根: {reason}",
                reason_code=reason,
                blocking_reasons=(reason,),
            )

    def rename_task(self, request: RenameResumeTaskRequest) -> Any:
        if isinstance(request, RenameResumeTaskRequest):
            self._guard_management_target(request.stage_task_id)
        return self.management.rename_task(request)

    def delete_task(self, request: DeleteResumeTaskRequest) -> None:
        if isinstance(request, DeleteResumeTaskRequest):
            self._guard_management_target(request.stage_task_id)
        return self.management.delete_task(request)

    def restart_task(self, request: RestartResumeTaskRequest) -> Any:
        if isinstance(request, RestartResumeTaskRequest):
            self._guard_management_target(request.original_stage_task_id)
        return self.management.restart_task(request)

    def create_safety_gate(self, **overrides: Any) -> ResumeSafetyGate:
        # 默认参数遵循计划红线与 S3.2 契约：
        # - sleep_fn 默认 None → ResumeSafetyGate._sleep_fn = time.sleep，_ResumeStartupSleep 经 token.wait 可取消等待；
        # - path2_confirm_fn 默认 _unconfirmed_path2_default（恒 False）→ 未显式确认 path2_confirmed 时
        #   停在 waiting，绝不自动续跑路径 2；显式传入 path2_confirm_fn=None 同样不自动确认；
        # - real_device_resume_enabled 默认 False（除非组合根本身已获另行授权 true）；
        # - 调用方显式 override（如 sleep_fn=... 供离线测试加速）原样透传。
        kwargs: dict[str, Any] = dict(
            run_repository=self.run_repository,
            ownership=self.ownership,
            management_service=self.management,
            store=None,
            enable_delivery_archive=True,
            real_device_resume_enabled=self.real_device_resume_enabled,
            path2_confirm_fn=_unconfirmed_path2_default,
        )
        if self.mode == "mock":
            kwargs["mode"] = "mock"
            kwargs["paths"] = self._mock_scope
        elif self.paths is not None:
            kwargs["paths"] = self.paths
        kwargs.update(overrides)
        if self._safety_gate_factory is not None:
            gate = self._safety_gate_factory(**kwargs)
        else:
            gate = create_resume_safety_gate(**kwargs)
        if isinstance(gate, _ProductionResumeSafetyGate):
            gate._recovery_owner = self
        return gate

    # -- 生产启动协调与管理写入恢复钩子（真实调用链入口，S4.1 委托不复制规则） --------

    def _recovery_window_classification(
        self, store: Any, stage_task_id: str
    ) -> tuple[str, Any]:
        """只读复用 S4.1 ``classify_reconciliation_window`` 分类当前窗口（绝不写库）。

        返回 ``(window, delivery_status_enum_or_raw)``；若读预检抛可预期读取异常则向上抛给调用方边界处理。
        """
        run_id, stage = parse_stage_task_id(stage_task_id)
        _run_paths, stage_results, recorder = self._recovery_ports_for(run_id, stage)
        intents = tuple(store.read_publish_intents(stage_task_id))
        active = [
            row for row in intents if row.get("status") in ("pending", "registered")
        ]
        chosen: Mapping[str, Any] | None = (
            active[0] if len(active) == 1 else (active[-1] if active else (intents[-1] if intents else None))
        )
        facts = formal_publish_intent._collect_reconciliation_facts(
            store,
            stage_results,
            recorder,
            MeasurementStage(stage),
            stage_task_id,
            chosen,
        )
        decision = formal_publish_intent.classify_reconciliation_window(facts)
        return decision.window, facts.delivery_status

    def _needs_recovery_window(self, store: Any, stage_task_id: str) -> bool:
        window, status = self._recovery_window_classification(store, stage_task_id)
        return self._is_window_requiring_s41(window, status)

    @staticmethod
    def _is_window_requiring_s41(window: str, status: Any) -> bool:
        """只读分类结果到「需要进入租约委托 S4.1」的布尔映射。

        - ``CONTINUE_R`` / ``W1``–``W7``：必须进入租约委托 S4.1（R 续发或 W 对账/unresolved）；
        - ``NOT_PUBLISHING`` / ``CONSISTENT``：S4.1 自身为零写，无需进入租约写事务；
          若 ``DELIVERED`` 出现在非 ``CONSISTENT`` 的窗口，分类结果本身已是 W7（上方已覆盖）。
        """
        if window in ("CONTINUE_R", "W1", "W2", "W3", "W4", "W5", "W6", "W7"):
            return True
        if window in ("CONSISTENT", "NOT_PUBLISHING"):
            return False
        # 未知窗口保守交由 S4.1 分类器自身裁定（其 preflight/守卫会拒绝非法输入）。
        return _is_publish_recovery_window_status(status)

    def _classify_lease_recovery_target(
        self, store: Any, stage_task_id: str
    ) -> tuple[bool, Any]:
        window, status = self._recovery_window_classification(store, stage_task_id)
        return self._is_window_requiring_s41(window, status), status

    def _read_only_candidates_from_router(self) -> tuple[str, ...]:
        """仅通过 ``read_only=True`` 的存储路由枚举非终态摘要（纯只读，不取会话锁）。"""
        seen: list[str] = []
        sids: set[str] = set()
        for summary in self.discovery_store.list_tasks():
            sid = getattr(getattr(summary, "identity", None), "stage_task_id", None)
            if not sid or sid in sids:
                continue
            sids.add(sid)
            status = getattr(summary, "delivery_status", None)
            status_val = getattr(status, "value", status)
            if status_val != TaskDeliveryStatus.DELIVERED.value:
                seen.append(str(sid))
        return tuple(seen)

    def _default_simulation_root(self) -> Path:
        return _simulation_root_for_paths(self.paths)

    def _simulation_refusal_reason(self, run_id: str) -> str | None:
        """返回正式模式对仿真目标的拒续原因；非仿真目标返回 ``None``。"""
        sim_roots = _simulation_roots_for_paths(self.paths)
        if _simulation_roots_have_container(sim_roots, run_id):
            return "simulation_run_not_resume_basis"
        try:
            if _is_simulated_container_repository(
                self.run_repository, run_id, sim_roots
            ):
                return "simulation_run_not_resume_basis"
            return None
        except _RECOVERY_BOUNDARY_ERRORS:
            return "simulation_marker_unverifiable"

    def _mock_refusal_reason(self, run_id: str) -> str | None:
        """返回 Mock 模式对目标身份/冻结输入的拒续原因；合法受控容器返回 None。"""
        try:
            _load_mock_frozen_readings_for_run(
                self.run_repository,
                run_id,
                paths=self._mock_scope,
            )
        except RunNotResumable:
            return "simulation_marker_unverifiable"
        except SimulationReadingsError:
            return "simulation_frozen_readings_invalid"
        except _RECOVERY_BOUNDARY_ERRORS:
            return "mock_run_not_in_controlled_root"
        return None

    def _target_refusal_reason(self, run_id: str) -> str | None:
        if self.mode == "mock":
            return self._mock_refusal_reason(run_id)
        return self._simulation_refusal_reason(run_id)

    def _is_simulation_target(self, run_id: str) -> bool:
        """目标是否需要拒绝进入本服务的恢复调度（含身份不可核验失败关闭）。"""
        return self._target_refusal_reason(run_id) is not None

    @staticmethod
    def _simulation_refused_outcome(
        entry: str,
        stage_task_id: str,
        reason: str = "simulation_run_not_resume_basis",
    ) -> "ResumeRecoveryOutcome":
        return ResumeRecoveryOutcome(
            entry=entry,
            stage_task_id=stage_task_id,
            success=False,
            window="SIMULATION_REFUSED",
            windows=(),
            rule=None,
            reason=reason,
        )

    def startup_coordination_hook(
        self, *, force: bool = False
    ) -> StartupCoordinationReport:
        """生产启动协调恢复钩子：只读预筛后，在各自容器的有效会话租约内委托 S4.1。

        - 只处理处于 S4.1 恢复/对账窗口（R/W 窗口）的 ``stage_task_id``；普通 ``MEASURING``
          未完成任务和 ``CONSISTENT``/``NOT_PUBLISHING`` 只读掠过，绝不在启动时改写它们的状态、
          尝试或结果；
        - 活跃会话持锁/其它入口已处理过的目标：非重入租约立即失败并记录为跳过，不阻塞其余容器；
        - 每个目标独立调用 ``startup_recover(sid)``（内部自行取得一次 ``ownership.session`` 租约）。
        """
        with self._startup_hook_lock:
            if self._startup_hook_completed and not force:
                report = self.last_startup_report or StartupCoordinationReport()
                return report
            outcomes: list[ResumeRecoveryOutcome] = []
            targets: list[str] = []
            skipped: list[str] = []
            for sid in self._read_only_candidates_from_router():
                run_id, _stage = parse_stage_task_id(sid)
                if self._is_simulation_target(run_id):
                    skipped.append(sid)
                    continue
                try:
                    ro_store = open_resume_store(
                        self.run_repository, run_id, read_only=True, create_schema=False
                    )
                    if formal_publish_intent._preflight_integrity_guard(ro_store, sid) is not None:
                        # 物理完整性/非法状态异常属于恢复窗口：交给 startup_recover 的 B6 只读拒写出口记录台账
                        outcomes.append(self.startup_recover(sid))
                        targets.append(sid)
                        continue
                    if not self._needs_recovery_window(ro_store, sid):
                        skipped.append(sid)
                        continue
                    out = self.startup_recover(sid)
                    outcomes.append(out)
                    targets.append(sid)
                except _RECOVERY_BOUNDARY_ERRORS as error:
                    logger.warning(
                        "启动协调恢复跳过目标 stage_task_id=%s（会话忙或读取拒绝）: %s",
                        sid, error,
                    )
                    skipped.append(sid)
            report = StartupCoordinationReport(
                targets=tuple(targets),
                outcomes=tuple(outcomes),
                skipped_non_windows=tuple(skipped),
            )
            self.last_startup_report = report
            self._startup_hook_completed = True
            return report

    def run_startup_coordination_safely(self) -> StartupCoordinationReport:
        """启动收尾安全边界：恢复/读取失败记日志并保留现场，不阻断生产 UI 启动。"""

        try:
            return self.startup_coordination_hook()
        except _RECOVERY_BOUNDARY_ERRORS as error:
            logger.warning("启动协调恢复未完成（保留现场供显式恢复重试）: %s", error)
            return self.last_startup_report or StartupCoordinationReport()

    def run_management_recovery_for_target(self, original_stage_task_id: str) -> None:
        """管理写入动作（``restart_task`` 原目标任务）后的管理恢复调度边界。

        只在以下条件全部满足时进入管理恢复：
        1. 管理钩子启用且原任务确属当前组合根管理的容器（布局与库文件存在）；
        2. 原任务当前**不在**活跃测量会话中（无他人在测量；本方法自身也尚未持非重入租约）；
        3. 只读分类确认原目标确在发布/对账恢复窗口（避免普通 MEASURING 原任务被写库或改 WAL）；
        4. 原目标 manifest 阶段尚未完成登记（``restart_task`` 后若原任务已正式登记，由只读一致性保证，
           不对已完结行做多余写事务）。

        满足后经 ``management_recover(sid)`` 自行取得一次有效 ``ResumeSessionLease`` 并在租约内
        执行 S4.1；任何并发抢占/忙锁只记录日志，不使已完成的 ``restart_task`` 失败或返回错误结果。
        """
        if not self._management_recovery_hook_enabled:
            return
        sid = str(original_stage_task_id or "")
        try:
            run_id, _stage = parse_stage_task_id(sid)
        except _RECOVERY_BOUNDARY_ERRORS:
            return
        if self._is_simulation_target(run_id):
            return
        try:
            layout = self.run_repository.layout(run_id)
            db_path = Path(layout.resume_store_path)
            if not db_path.is_file():
                return
            if self.ownership.is_session_active(run_id):
                # 有其它活跃测量会话占用：非重入守卫/租约本也会拒绝，这里直接跳过零写入。
                return
            ro_store = open_resume_store(
                self.run_repository, run_id, read_only=True, create_schema=False
            )
            if formal_publish_intent._preflight_integrity_guard(ro_store, sid) is not None:
                out = self.management_recover(sid)
                self.last_management_recovery_outcomes.append(out)
                return
            if not self._needs_recovery_window(ro_store, sid):
                return
            out = self.management_recover(sid)
            self.last_management_recovery_outcomes.append(out)
        except _RECOVERY_BOUNDARY_ERRORS as error:
            logger.warning(
                "管理写入后的原目标恢复未执行或跳过 stage_task_id=%s: %s", sid, error
            )

    def _on_management_restart_completed(self, original_stage_task_id: str) -> None:
        self.run_management_recovery_for_target(original_stage_task_id)

    def gate_for(self, overrides: Mapping[str, Any] | None = None) -> Any:
        if overrides:
            return self.create_safety_gate(**dict(overrides))
        return self.safety_gate

    # -- S4.1 唯一恢复委托 -----------------------------------------------------

    def _ledger_bridge(self, extra: list[Mapping[str, Any]]) -> Callable[[Mapping[str, Any]], Any]:
        def _sink(entry: Mapping[str, Any]) -> None:
            row = dict(entry)
            extra.append(row)
            self.ledger_entries.append(row)
            if self._external_ledger_sink is not None:
                self._external_ledger_sink(row)

        return _sink

    def _paths_for_run(self, run_id: str) -> PathService:
        if self.mode == "mock" and self._mock_scope is not None:
            return self._mock_scope
        run_dir = (Path(self.run_repository.root) / run_id).resolve()
        for candidate in (self.simulation_resume_paths, self.simulation_paths):
            if candidate is None:
                continue
            sim_root = candidate.root.resolve()
            if sim_root == run_dir or sim_root in run_dir.parents:
                return candidate
        if self.mode == "mock" and self._mock_scope is not None:
            return self._mock_scope
        if self.paths is not None:
            return self.paths
        root = Path(self.run_repository.root).resolve()
        for parent in (root, *root.parents):
            if parent.name == "test_results":
                return PathService(parent.parent)
        return DEFAULT_PATHS

    def _recovery_ports_for(self, run_id: str, stage: str) -> tuple[PathService, Any, Any]:
        run_paths = self._paths_for_run(run_id)
        stage_results = FileStageResultRepository(paths=run_paths)
        real_recorder = RunStageRecorder(
            self.run_repository, run_id, stage_results=stage_results
        )
        recorder = _ResumeStageRecorderAdapter(
            real_recorder, self.run_repository, run_id
        )
        return run_paths, stage_results, recorder

    def _raw_delivery_status(self, store: Any, stage_task_id: str) -> str:
        try:
            summary = store.read_summary(stage_task_id)
            return summary.delivery_status.value
        except (ResumeStoreError, ValueError):
            presence = store.read_stage_task_presence(stage_task_id)
            raw = presence.get("delivery_status")
            return "UNKNOWN" if raw is None else str(raw)

    def _persisted_intent_for(
        self, store: Any, stage_task_id: str, fallback: Mapping[str, Any] | None
    ) -> Mapping[str, Any] | None:
        try:
            intents = tuple(store.read_publish_intents(stage_task_id))
        except ResumeStoreError:
            return fallback
        if not intents:
            return fallback
        if isinstance(fallback, Mapping) and fallback.get("operation_id"):
            op = str(fallback["operation_id"])
            for row in reversed(intents):
                if str(row.get("operation_id")) == op:
                    return row
        return intents[-1]

    def _s42_service_for_store(
        self,
        *,
        store: Any,
        stage_results: Any,
        recorder: Any,
        ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
    ) -> Any:
        """构造绑定当前已持有 ``store``（同一 ``lease.store``）的 S4.2 组合发布服务。

        直接复用 S4.2 ``StageFormalPublishService`` + ``ResultArchivalService`` +
        ``ArchiveArtifactGenerator`` 权威实现（不重定义规则、不手写 completed 产物），
        并显式把 ``store`` 传给归档服务，保证内部 ``_store_for_run`` 使用同一租约连接。
        """
        from application.resume.formal_publish import StageFormalPublishService

        archival = ResultArchivalService(
            runs=self.run_repository,
            generator=ArchiveArtifactGenerator(self.run_repository),
            store=store,
            stage_results=stage_results,
            stage_recorder=recorder,
        )
        return StageFormalPublishService(
            runs=self.run_repository,
            archival=archival,
            stage_results=stage_results,
            store=store,
            stage_recorder=recorder,
            ledger_sink=ledger_sink,
        )

    def _continue_s42_delivery_under_lease(
        self,
        s41_result: ResumeRecoveryOutcome,
        *,
        store: Any,
        stage_results: Any,
        recorder: Any,
        sink: Callable[[Mapping[str, Any]], Any],
        ledger_collected: list[Mapping[str, Any]],
        retry_failed: bool,
        repair: bool = False,
    ) -> ResumeRecoveryOutcome:
        """在 S4.1 对账/续发之后、同一租约同一 ``store`` 上接续 S4.2 交付/修复链。

        - R5/W7、持久 ``unresolved`` intent、``MEASURING``/``PENDING_PUBLISH`` 一律不调用 S4.2，
          完整保留 S4.1 非成功与现场零改动结果；
        - 对 ``PENDING_DELIVERY`` / ``DELIVERY_FAILED`` / ``REPAIRING`` / ``DELIVERED`` 调用 S4.2
          ``publish_and_archive(retry_failed=...)``：默认 ``retry_failed=False`` 不自动重试
          ``DELIVERY_FAILED``，``REPAIRING`` 经 S4.2 repair 按真实文件校验收敛，``PENDING_DELIVERY``
          经 S4.2 归档真实生成 CSV/报告并登记 manifest 后推进 ``DELIVERED``；
        - 返回值的 ``window`` / ``windows`` / ``rule`` / ``s41_outcome`` 保留 S4.1 窗口事实，
          ``delivery_status`` / ``success`` 如实反映 S4.2 之后的库内真实交付状态（绝不把
          非 ``DELIVERED`` 状态报告为成功）。
        """
        final_status_before = self._raw_delivery_status(store, s41_result.stage_task_id)
        intents_now = tuple(store.read_publish_intents(s41_result.stage_task_id))
        has_unresolved = any(str(r.get("status")) == "unresolved" for r in intents_now)
        skip_s42 = (
            s41_result.window in ("W7", "R5", "SIMULATION_REFUSED")
            or s41_result.rule == "R5"
            or has_unresolved
            or final_status_before
            in (TaskDeliveryStatus.MEASURING.value, TaskDeliveryStatus.PENDING_PUBLISH.value)
        )
        if skip_s42:
            return replace(
                s41_result,
                ledger_entries=tuple(ledger_collected) if ledger_collected else s41_result.ledger_entries,
            )

        s42_service = self._s42_service_for_store(
            store=store,
            stage_results=stage_results,
            recorder=recorder,
            ledger_sink=sink,
        )
        if repair and final_status_before in (
            TaskDeliveryStatus.REPAIRING.value,
            TaskDeliveryStatus.DELIVERED.value,
        ):
            s42_out = s42_service.repair(
                s41_result.stage_task_id,
                retry_failed=bool(retry_failed),
                ledger_sink=sink,
            )
        else:
            s42_out = s42_service.publish_and_archive(
                s41_result.stage_task_id,
                retry_failed=bool(retry_failed),
                result_path=None,
            )
        merged_ledger: list[Mapping[str, Any]] = list(ledger_collected)
        for item in s42_out.ledger_entries or ():
            if dict(item) not in [dict(x) for x in merged_ledger]:
                merged_ledger.append(dict(item))

        final_delivery = self._raw_delivery_status(store, s41_result.stage_task_id)
        final_success = bool(
            s42_out.success and final_delivery == TaskDeliveryStatus.DELIVERED.value
        )
        reason: str | None = None
        if not final_success:
            reason = (
                s42_out.reason
                or s41_result.reason
                or f"S4.2 交付未收敛到 DELIVERED（当前 {final_delivery}）"
            )
        ref = s41_result.reference or s42_out.reference
        measurement_id = s41_result.measurement_id
        if measurement_id is None and ref is not None:
            measurement_id = getattr(ref, "measurement_id", None)
        if measurement_id is None and s42_out.plan is not None:
            measurement_id = s42_out.plan.measurement_id
        intent_row = self._persisted_intent_for(store, s41_result.stage_task_id, s41_result.intent)
        return replace(
            s41_result,
            success=final_success,
            delivery_status=final_delivery,
            intent=intent_row,
            reference=ref,
            measurement_id=measurement_id,
            reason=reason,
            reason_code=None if final_success else (s42_out.reason_code or "delivery_not_completed"),
            ledger_entries=tuple(merged_ledger),
            s42_outcome=s42_out,
        )

    def _run_s41_under_lease(
        self,
        *,
        entry: str,
        stage_task_id: str,
        store: Any,
        ledger_sink_extra: Callable[[Mapping[str, Any]], Any] | None = None,
        hook: Callable[..., Any] | None = None,
        safety_check_passed: bool | None = None,
        retry_failed: bool = False,
        repair: bool = False,
    ) -> ResumeRecoveryOutcome:
        """在已持有租约的上下文内先委托 S4.1 续发/对账，再在同一 ``store`` 接续 S4.2 交付。"""
        run_id, stage = parse_stage_task_id(stage_task_id)
        _run_paths, stage_results, recorder = self._recovery_ports_for(run_id, stage)
        stage_value = MeasurementStage(stage)
        result_path = _stage_source_reference_path(stage)
        ledger_collected: list[Mapping[str, Any]] = []

        def sink(entry_row: Mapping[str, Any]) -> None:
            self._ledger_bridge(ledger_collected)(entry_row)
            if ledger_sink_extra is not None:
                ledger_sink_extra(entry_row)

        intents_before = tuple(store.read_publish_intents(stage_task_id))
        active = [
            row for row in intents_before if row.get("status") in ("pending", "registered")
        ]
        chosen: Mapping[str, Any] | None = (
            active[0]
            if len(active) == 1
            else (active[-1] if active else (intents_before[-1] if intents_before else None))
        )

        s4_decision = None
        try:
            facts = formal_publish_intent._collect_reconciliation_facts(
                store, stage_results, recorder, stage_value, stage_task_id, chosen
            )
            s4_decision = formal_publish_intent.classify_reconciliation_window(facts)
        except (
            formal_publish_intent.FormalPublishError,
            ResumeStoreError,
            ValueError,
            KeyError,
            TypeError,
        ):
            # 仅分类预读失败时交回 S4.1 公开执行器自身的前置守卫与分类，本层不写分支规则。
            s4_decision = None

        rule: str | None = None
        removed: tuple[str, ...] = ()
        retained: tuple[str, ...] = ()
        manifest_initialized = False
        manifest_registered_now = False
        reason: str | None = None
        reference: Any = None
        s41_outcome: Any = None

        if s4_decision is not None and s4_decision.window == "CONTINUE_R":
            window = "CONTINUE_R"
            windows = ("CONTINUE_R",)
            target_intent = chosen
            precompute_error: str | None = None
            precompute_failed = False
            if target_intent is None:
                try:
                    target_intent, created_plan = formal_publish_intent.prepare_publish_intent(
                        store, stage_task_id, None, ledger_sink=sink
                    )
                    if target_intent.get("status") != "pending" or created_plan is None:
                        precompute_failed = True
                except formal_publish_intent.FormalPublishError as error:
                    precompute_failed = True
                    precompute_error = str(
                        getattr(error, "reason_code", None) or "formal_publish_rejected"
                    )
                    target_intent = self._persisted_intent_for(
                        store, stage_task_id, None
                    )
            if precompute_failed:
                persisted_reason = (
                    str(target_intent.get("reason"))
                    if isinstance(target_intent, Mapping) and target_intent.get("reason")
                    else None
                )
                reason = precompute_error or persisted_reason or "publish_intent_missing"
                if not ledger_collected:
                    sink(
                        formal_publish_intent._make_ledger_entry(
                            stage_task_id,
                            reason,
                            handling_step="S4.1",
                            detail=f"S5.1 {entry} 入口发布预计算未完成: {reason}",
                        )
                    )
                success = False
                rule = "R5"
                intent_row = target_intent
                delivery_status = self._raw_delivery_status(store, stage_task_id)
            else:
                r_out = formal_publish_intent.recover_publish_intent(
                    store, stage_results, recorder, stage_value, stage_task_id,
                    target_intent, result_path=result_path, ledger_sink=sink, hook=hook,
                )
                s41_outcome = r_out
                success = r_out.success
                rule = r_out.rule
                intent_row = self._persisted_intent_for(store, stage_task_id, r_out.intent)
                reference = r_out.reference
                removed = tuple(r_out.removed_staging)
                retained = tuple(r_out.retained_staging)
                manifest_registered_now = r_out.manifest_registered_now
                reason = r_out.reason
                delivery_status = self._raw_delivery_status(store, stage_task_id)
            measurement_id = None
            if reference is not None:
                measurement_id = getattr(reference, "measurement_id", None)
            if measurement_id is None and isinstance(intent_row, Mapping):
                measurement_id = intent_row.get("measurement_id")
            s41_result = ResumeRecoveryOutcome(
                entry=entry,
                stage_task_id=stage_task_id,
                success=success,
                window=window,
                windows=tuple(windows),
                rule=rule,
                delivery_status=delivery_status,
                intent=intent_row,
                reference=reference,
                measurement_id=measurement_id,
                removed_staging=removed,
                retained_staging=retained,
                manifest_initialized=manifest_initialized,
                manifest_registered_now=manifest_registered_now,
                reason=reason,
                ledger_entries=tuple(ledger_collected),
                safety_check_passed=safety_check_passed,
                s41_outcome=s41_outcome,
            )
            return self._continue_s42_delivery_under_lease(
                s41_result,
                store=store,
                stage_results=stage_results,
                recorder=recorder,
                sink=sink,
                ledger_collected=ledger_collected,
                retry_failed=retry_failed,
                repair=repair,
            )

        w_result = self._delegate_w_outcome(
            entry=entry,
            store=store,
            stage_results=stage_results,
            recorder=recorder,
            stage_value=stage_value,
            stage_task_id=stage_task_id,
            chosen=chosen,
            result_path=result_path,
            sink=sink,
            hook=hook,
            safety_check_passed=safety_check_passed,
        )
        merged_w_ledger: list[Mapping[str, Any]] = list(ledger_collected)
        for item in w_result.ledger_entries or ():
            if dict(item) not in merged_w_ledger:
                merged_w_ledger.append(dict(item))
        return self._continue_s42_delivery_under_lease(
            w_result,
            store=store,
            stage_results=stage_results,
            recorder=recorder,
            sink=sink,
            ledger_collected=merged_w_ledger,
            retry_failed=retry_failed,
            repair=repair,
        )

    def _delegate_w_outcome(
        self,
        *,
        entry: str,
        store: Any,
        stage_results: Any,
        recorder: Any,
        stage_value: MeasurementStage,
        stage_task_id: str,
        chosen: Mapping[str, Any] | None,
        result_path: str,
        sink: Callable[[Mapping[str, Any]], Any],
        hook: Callable[..., Any] | None,
        safety_check_passed: bool | None,
    ) -> ResumeRecoveryOutcome:
        collected: list[Mapping[str, Any]] = []

        def _collecting_sink(entry_row: Mapping[str, Any]) -> None:
            collected.append(dict(entry_row))
            sink(entry_row)

        w_out = formal_publish_intent.reconcile_publish_windows(
            store, stage_results, recorder, stage_value, stage_task_id, chosen,
            result_path=result_path, ledger_sink=_collecting_sink, hook=hook,
        )
        intent_row = self._persisted_intent_for(store, stage_task_id, w_out.intent)
        merged_ledger: list[Mapping[str, Any]] = list(collected)
        for item in w_out.ledger_entries or ():
            if dict(item) not in merged_ledger:
                merged_ledger.append(dict(item))
        return ResumeRecoveryOutcome(
            entry=entry,
            stage_task_id=stage_task_id,
            success=w_out.success,
            window=w_out.window,
            windows=w_out.windows,
            rule="R5" if w_out.window == "R5" else None,
            delivery_status=w_out.delivery_status,
            intent=intent_row,
            measurement_id=(
                intent_row.get("measurement_id")
                if isinstance(intent_row, Mapping)
                else None
            ),
            manifest_initialized=w_out.manifest_initialized,
            reason=w_out.reason,
            ledger_entries=tuple(merged_ledger),
            safety_check_passed=safety_check_passed,
            s41_outcome=w_out,
        )

    def _b6_readonly_refusal(
        self,
        *,
        entry: str,
        store: Any,
        stage_task_id: str,
        ledger_sink_extra: Callable[[Mapping[str, Any]], Any] | None = None,
        hook: Callable[..., Any] | None = None,
        safety_check_passed: bool | None = None,
    ) -> ResumeRecoveryOutcome:
        """物理完整性/非法交付状态只读拒写：纯委托 S4.1 最前预检守卫，store 零字节写。"""
        run_id, stage = parse_stage_task_id(stage_task_id)
        _run_paths, stage_results, recorder = self._recovery_ports_for(run_id, stage)
        ledger_collected: list[Mapping[str, Any]] = []

        def sink(entry_row: Mapping[str, Any]) -> None:
            self._ledger_bridge(ledger_collected)(entry_row)
            if ledger_sink_extra is not None:
                ledger_sink_extra(entry_row)

        w_out = formal_publish_intent.reconcile_publish_windows(
            store,
            stage_results,
            recorder,
            MeasurementStage(stage),
            stage_task_id,
            None,
            result_path=_stage_source_reference_path(stage),
            ledger_sink=sink,
            hook=hook,
        )
        merged: list[Mapping[str, Any]] = list(ledger_collected)
        for item in w_out.ledger_entries or ():
            if dict(item) not in merged:
                merged.append(dict(item))
        return ResumeRecoveryOutcome(
            entry=entry,
            stage_task_id=stage_task_id,
            success=False,
            window=w_out.window,
            windows=w_out.windows,
            rule=None,
            delivery_status=w_out.delivery_status,
            intent=w_out.intent,
            measurement_id=(
                w_out.intent.get("measurement_id")
                if isinstance(w_out.intent, Mapping)
                else None
            ),
            reason=w_out.reason,
            ledger_entries=tuple(merged),
            safety_check_passed=safety_check_passed,
            s41_outcome=w_out,
        )

    @staticmethod
    def _manifest_stage_has_result(
        run_id: str, stage: str, recorder: Any
    ) -> bool:
        try:
            manifest = recorder.manifest()
            record = manifest.stage(stage)
        except (OSError, ValueError, KeyError, AttributeError):
            return False
        return getattr(record, "result", None) is not None

    def startup_recover(
        self,
        stage_task_id: str,
        *,
        hook: Callable[..., Any] | None = None,
        ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
        gate_options: Mapping[str, Any] | None = None,
        retry_failed: bool = False,
        repair: bool = False,
    ) -> ResumeRecoveryOutcome:
        """启动协调恢复入口：自行取得 S1.4b 租约后委托 S4.1 → S4.2，零仪器调用。"""
        del gate_options
        return self._recover_publish_entry(
            entry="startup",
            stage_task_id=stage_task_id,
            hook=hook,
            ledger_sink=ledger_sink,
            retry_failed=retry_failed,
            repair=repair,
        )

    def management_recover(
        self,
        stage_task_id: str,
        *,
        hook: Callable[..., Any] | None = None,
        ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
        gate_options: Mapping[str, Any] | None = None,
        retry_failed: bool = False,
        repair: bool = False,
    ) -> ResumeRecoveryOutcome:
        """管理写入恢复入口：自行取得 S1.4b 租约后委托 S4.1 → S4.2，零仪器调用。"""
        del gate_options
        return self._recover_publish_entry(
            entry="management",
            stage_task_id=stage_task_id,
            hook=hook,
            ledger_sink=ledger_sink,
            retry_failed=retry_failed,
            repair=repair,
        )

    def _recover_publish_entry(
        self,
        *,
        entry: str,
        stage_task_id: str,
        hook: Callable[..., Any] | None = None,
        ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
        safety_check: Callable[[], bool | None] | None = None,
        retry_failed: bool = False,
        repair: bool = False,
    ) -> ResumeRecoveryOutcome:
        run_id, stage = parse_stage_task_id(stage_task_id)
        if self.mode == "mock" and stage not in ("cable_loss", "amplifier"):
            return self._simulation_refused_outcome(
                entry, stage_task_id, "mock_stage_not_resumable"
            )
        sim_reason = self._target_refusal_reason(run_id)
        if sim_reason is not None:
            return self._simulation_refused_outcome(entry, stage_task_id, sim_reason)
        ro_store = open_resume_store(
            self.run_repository, run_id, read_only=True, create_schema=False
        )
        # S4.1 RB-B6 物理完整性前置守卫：先于任何 mode=rw 打开、租约写/尝试重整与 S3.2 库读取。
        # 只读句柄不打开 mode=rw 连接，因此原库 .db/-wal/-shm 字节 100% 不变。
        preflight = formal_publish_intent._preflight_integrity_guard(ro_store, stage_task_id)
        if preflight is not None:
            return self._b6_readonly_refusal(
                entry=entry,
                store=ro_store,
                stage_task_id=stage_task_id,
                ledger_sink_extra=ledger_sink,
                hook=hook,
            )
        store = open_resume_store(self.run_repository, run_id, create_schema=False)
        with self.ownership.session(run_id, store) as lease:
            safety_passed = safety_check() if safety_check is not None else None
            try:
                return self._run_s41_under_lease(
                    entry=entry,
                    stage_task_id=stage_task_id,
                    store=lease.store,
                    ledger_sink_extra=ledger_sink,
                    hook=hook,
                    safety_check_passed=safety_passed,
                    retry_failed=retry_failed,
                    repair=repair,
                )
            except formal_publish_intent.FormalPublishError as error:
                extra: list[Mapping[str, Any]] = []
                bridge = self._ledger_bridge(extra)
                reason = str(getattr(error, "reason_code", None) or "formal_publish_rejected")
                bridge(
                    formal_publish_intent._make_ledger_entry(
                        stage_task_id,
                        reason,
                        handling_step="S4.1",
                        detail=f"S5.1 {entry} 入口发布恢复拒绝: {error}",
                    )
                )
                return ResumeRecoveryOutcome(
                    entry=entry,
                    stage_task_id=stage_task_id,
                    success=False,
                    window="W7",
                    windows=("W7",),
                    rule=None,
                    delivery_status=self._raw_delivery_status(lease.store, stage_task_id),
                    intent=self._persisted_intent_for(lease.store, stage_task_id, None),
                    reason=str(error),
                    reason_code=str(reason),
                    ledger_entries=tuple(extra),
                    safety_check_passed=safety_passed,
                )

    def explicit_continue_recover(
        self,
        request: ExplicitContinueRequest | str,
        *,
        confirmations: Mapping[str, Any] | None = None,
        measure: Callable[[ResumeStartupContext], Any] | None = None,
        instrument_port_factory: Callable[[ResumeSessionRequest], Any] | None = None,
        gate: Any = None,
        path2_confirmed: bool | None = None,
        retry_failed: bool = False,
        repair: bool = False,
        hook: Callable[..., Any] | None = None,
        ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
        **gate_overrides: Any,
    ) -> ResumeRecoveryOutcome:
        """显式继续恢复入口：统一委托生产 S3.2 ``gate.explicit_continue``。

        - 安全门（``_ProductionResumeSafetyGate``）自行取得**唯一一个**会话租约并在同一租约内
          执行 S3.2 七类安全矩阵 → 发布/对账窗口在同一 ``lease`` 内接续 S4.1 → S4.2（零仪器、不开新尝试）；
          ``MEASURING`` 且无 pending intent 的目标在同一租约内执行原 S3.2 测量循环（实机主动续测
          未获另行授权时在进入租约前失败关闭）；
        - 字符串 ``request`` 绝不替操作者默认填 True：仅构造 ``explicit_user_continue=True``，
          所有确认项必须来自显式传入的 ``confirmations``（未提供时安全门矩阵 fail-closed）；
        - 安全门拒绝（矩阵/授权/保护未通过）向外抛 ``ResumeSafetyGateError`` 供上层捕获显示原因；
          恢复/交付未收敛（如 W7 unresolved 或非 retry 下 DELIVERY_FAILED）返回非成功 ``ResumeRecoveryOutcome``。
        """
        allowed_fields = set(ExplicitContinueRequest.__dataclass_fields__)
        clean_confirmations = (
            {k: v for k, v in dict(confirmations).items() if k in allowed_fields and k != "stage_task_id"}
            if confirmations
            else {}
        )
        if isinstance(request, ExplicitContinueRequest):
            opts = request
        elif isinstance(request, str):
            values: dict[str, Any] = {
                "stage_task_id": request,
                "explicit_user_continue": True,
            }
            values.update(clean_confirmations)
            opts = ExplicitContinueRequest(**values)
        else:
            raise TypeError("request 必须是 ExplicitContinueRequest 或 stage_task_id 字符串")
        if clean_confirmations and isinstance(request, ExplicitContinueRequest):
            opts = replace(opts, **clean_confirmations)
        if path2_confirmed is not None:
            opts = replace(opts, path2_confirmed=bool(path2_confirmed))
        sid = opts.stage_task_id
        run_id, stage = parse_stage_task_id(sid)
        if self.mode == "mock" and stage not in ("cable_loss", "amplifier"):
            return self._simulation_refused_outcome(
                "explicit_continue", sid, "mock_stage_not_resumable"
            )
        sim_reason = self._target_refusal_reason(run_id)
        if sim_reason is not None:
            return self._simulation_refused_outcome("explicit_continue", sid, sim_reason)

        overrides = dict(gate_overrides)
        if instrument_port_factory is not None:
            overrides["instrument_port_factory"] = instrument_port_factory

        # B6 物理完整性前置只读拒写：不进入会话租约（租约 __enter__ 会重整 ACTIVE 写库），
        # 保持 ``.db/-wal/-shm`` 逐字节 100% 不变并返回非成功 ResumeRecoveryOutcome。
        ro_store = open_resume_store(
            self.run_repository, run_id, read_only=True, create_schema=False
        )
        preflight = formal_publish_intent._preflight_integrity_guard(ro_store, sid)
        if preflight is not None:
            out_b6 = self._b6_readonly_refusal(
                entry="explicit_continue",
                store=ro_store,
                stage_task_id=sid,
                ledger_sink_extra=ledger_sink,
                hook=hook,
            )
            return out_b6

        active_gate = gate if gate is not None else self.gate_for(overrides)
        call_hook = {
            "hook": hook,
            "ledger_sink_extra": ledger_sink or self._external_ledger_sink,
            "retry_failed": bool(retry_failed),
            "repair": bool(repair),
        }
        previous_call_opts = getattr(active_gate, "_recovery_call_options", None)
        owns_recovery_seam = isinstance(active_gate, _ProductionResumeSafetyGate)
        if owns_recovery_seam:
            if active_gate._recovery_owner is None:
                active_gate._recovery_owner = self
            active_gate._recovery_call_options = call_hook
        try:
            cont = active_gate.explicit_continue(opts, measure=measure)
        except ResumeSafetyGateError as error:
            rec_out = getattr(error, "recovery_outcome", None)
            if isinstance(rec_out, ResumeRecoveryOutcome):
                return rec_out
            raise
        finally:
            if owns_recovery_seam:
                active_gate._recovery_call_options = previous_call_opts

        after_delivery = self._raw_delivery_status_safe(ro_store, sid)
        if isinstance(getattr(cont, "measurement_result", None), ResumeRecoveryOutcome):
            rec = cont.measurement_result
            return replace(rec, continue_outcome=cont)
        return ResumeRecoveryOutcome(
            entry="explicit_continue",
            stage_task_id=sid,
            success=bool(cont.measurement_completed),
            window="MEASUREMENT",
            windows=("MEASUREMENT",),
            delivery_status=after_delivery,
            measurement_id=(
                getattr(cont.measurement_result, "measurement_id", None)
                if cont.measurement_result is not None
                else None
            ),
            safety_check_passed=True,
            continue_outcome=cont,
        )

    @staticmethod
    def _raw_delivery_status_safe(store: Any, stage_task_id: str) -> str:
        try:
            return store.read_summary(stage_task_id).delivery_status.value
        except _RECOVERY_BOUNDARY_ERRORS:
            return "UNKNOWN"


__all__ = [
    "ProductionResumeServices",
    "ResumeRecoveryOutcome",
    "create_resume_management_service",
    "create_resume_safety_gate",
    "create_resume_session_ownership",
]
