"""Application-level operations used by the Qt presentation adapters."""

from __future__ import annotations

import builtins
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

from application.configuration_service import load_for_run
from application.archival_service import ResultArchivalService
from application.errors import ConfigurationError, FailureRecord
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
from application.simulation_run import reject_simulated_prepared_run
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
from application.dto.resume import FrozenDocumentKind
from application.dto.measurement_requests import (
    StageResultDigest,
    coerce_input_path,
    coerce_stage_digest,
)
from application.ports.cancellation import CancellationToken
from application.resume.management_service import ResumeManagementService
from application.resume.safety_gate import (
    ResumePrepareContext,
    ResumeSafetyGate,
    ResumeSessionRequest,
    ResumeStartupContext,
    run_cable_loss_resume,
)
from application.run_service import load_run_configuration
from application.ports.resume_store import ResumeStoreError
from domain.configuration.document import RunConfiguration
from domain.measurement.calculations import calculate_cable_losses
from domain.measurement.values import Decibels, Frequency
from domain.models import RunContext
from domain.resume.models import (
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    PlannedMeasurementGrid,
    ResumeContractError,
    TaskDeliveryStatus,
    driver_mapping_frequency_round_has_distinct_raw_support,
    select_driver_mapping_formal_rounds,
)
from domain.run.models import (
    RunStatus,
    StageStatus,
    TERMINAL_RUN_STATUSES,
    TERMINAL_STAGE_STATUSES,
)
from infrastructure.filesystem.paths import DEFAULT_PATHS, PathService
from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore


logger = get_logger(__name__)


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
        prepared_run, default_simulation_root=DEFAULT_PATHS.simulation_root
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


def create_cable_loss_measurement(*, prepared_run: PreparedRun, **callbacks: Any) -> Any:
    """装配线损测量用例：运行契约是唯一权威。

    硬件配置一律来自 ``prepared_run`` 的冻结快照，没有第二个配置来源：本函数不解析、
    也不接收硬件配置路径，端口由 :func:`connect_instruments` 按运行快照装配（D12）。
    """
    prepared_run = require_run_contract(prepared_run)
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
        if owned_port:
            callbacks["measurement_port"] = connect_instruments(prepared_run)
        callbacks["owns_measurement_port"] = owned_port
        callbacks.setdefault("result_repository", FileMeasurementResultRepository(paths=callbacks.get("paths") or DEFAULT_PATHS))
        callbacks.setdefault("event_sink", _CallbackEventSink(callbacks))
        request = CableLossMeasurementRequest(**_request_kwargs(prepared_run, callbacks))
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
        if owned_port:
            callbacks["measurement_port"] = connect_instruments(prepared_run)
        callbacks["owns_measurement_port"] = owned_port
        callbacks["result_repository"] = repository
        callbacks["input_reader"] = input_reader
        callbacks.setdefault("event_sink", _CallbackEventSink(callbacks))
        request = DriverPowerMappingRequest(
            **_request_kwargs(
                prepared_run,
                callbacks,
                cable_loss_path=cable_loss_path,
                cable_loss_digest=cable_loss_digest,
            ),
            # 预检读取并校验过的同一份线损文档：用例直接复用，不再二次读取。
            loss_data=loss_data,
        )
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
        paths = callbacks.get("paths") or DEFAULT_PATHS
        repository = callbacks.get("result_repository") or FileMeasurementResultRepository(paths=paths)
        input_reader = callbacks.get("input_reader") or _input_reader_for(repository)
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
        if owned_port:
            callbacks["measurement_port"] = connect_instruments(prepared_run)
        callbacks["owns_measurement_port"] = owned_port
        callbacks["result_repository"] = repository
        callbacks["input_reader"] = input_reader
        callbacks.setdefault("event_sink", _CallbackEventSink(callbacks))
        request = AmplifierMeasurementRequest(
            **_request_kwargs(
                prepared_run,
                callbacks,
                cable_loss_path=cable_loss_path,
                driver_mapping_path=driver_mapping_path,
                cable_loss_digest=cable_loss_digest,
                driver_mapping_digest=driver_mapping_digest,
            ),
            inputs=inputs,
            # 预检已经读取并校验过同一份校准输入；用例直接复用，不再二次读取。
            calibration_inputs=calibration_inputs,
        )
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


def create_resume_management_service(
    *,
    store: Any,
    run_repository: Any,
    ownership: Any = None,
    storage_locks: Any = None,
    clock: Callable[[], str] | None = None,
) -> ResumeManagementService:
    """装配 S1.4b/e 管理写入服务（只含 S1.1 端口方法，无端口外继续旁路）。"""
    resolved_ownership = ownership or create_resume_session_ownership(
        run_repository=run_repository
    )
    return ResumeManagementService(
        store,
        ownership=resolved_ownership,
        storage_locks=storage_locks if storage_locks is not None else run_repository,
        clock=clock,
        run_repository=run_repository,
        resume_store_factory=_default_resume_store_factory,
        restart_store_factory=_default_restart_store_factory,
    )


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
    resolved_ownership = ownership or create_resume_session_ownership(
        run_repository=run_repository
    )

    def store_for_run(run_id: str) -> Any:
        if store is not None:
            return store
        return open_resume_store(run_repository, run_id)

    if store is None:
        raise ValueError("create_resume_safety_gate 需要显式传入目标容器的 store（用于管理写入服务默认句柄）")
    resolved_management = management_service or create_resume_management_service(
        store=store,
        run_repository=run_repository,
        ownership=resolved_ownership,
        clock=clock,
    )

    def _connect_port(request: ResumeSessionRequest) -> Any:
        if instrument_port_factory is not None:
            return instrument_port_factory(request)
        if mode == "simulation":
            if simulation_readings is not None:
                from instrument.simulation_port import SimulationRunPort

                return SimulationRunPort(simulation_readings)
            return create_measurement_port(None, mode="simulation")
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
        reject_simulated_prepared_run(prepared, default_simulation_root=DEFAULT_PATHS.simulation_root)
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
    resolved_paths = paths or DEFAULT_PATHS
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
            facade = _ResumeStartupPortFacade(port, context.mark_measurement_started)
            run_sleep = _ResumeStartupSleep(sleep_fn, facade)
            token = CancellationToken()
            recorder = _ResumeStageRecorderAdapter(
                _stage_recorder(prepared, resolved_paths), run_repository, context.run_id
            )
            # 用例内部清理以当前真实扫描端口（含门后重连端口）为准；释放外部会话端口资源由
            # 门持有同一 session 收尾，owns_measurement_port=False 保证用例不误关共享会话。
            cleanup_port = SafetyCleanupAdapter(port)
            result_repo = FileMeasurementResultRepository(paths=resolved_paths)
            stage_repo = FileStageResultRepository(paths=resolved_paths)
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
                archival_service=None,
                safety_options={
                    # 默认会话工厂（含注入 instrument_port_factory）为本次继续新建的端口：
                    # 由用例在正常/异常收尾时释放 RF、电源与 VISA 连接，避免 keep-open 或
                    # 租约退出仅关库内尝试而造成端口会话泄漏；调用方自有的外部会话端口不越权关闭。
                    "owns_measurement_port": any(port is item for item in owned_port_refs),
                    "close_rf_on_cleanup": True,
                    "power_cleanup_required": True,
                },
            )
            context.calibration_inputs = (loss_data, driver_mapping_input)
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
            return uc.measure_all_frequencies()

        return _run

    return ResumeSafetyGate(
        store=store,
        store_for_run=store_for_run,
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
    )


class _ResumeStartupPortFacade:
    """续测默认装配门面：去重门已完成的开机 setup/power-on 及其紧接的稳定等待。

    仅在进入扫描/RF 动作之前吞掉服务 `_run_resumable` 开头的重复上电段；一旦进入
    扫描循环（``set_power``/``set_frequency``/``rf_output_on``/采样等），后续任何调用
    （含恢复流程的电源动作）原样透传。``power_off_*`` 与 ``rf_output_off`` 永不吞掉。
    """

    _POWER_DEDUP_METHODS = frozenset(
        {
            "setup_driver_amplifier_power",
            "power_on_driver",
            "setup_dut_power",
            "power_on_sequence",
        }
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

    def __init__(self, target: Any, on_scan_start: Callable[[], None]) -> None:
        self._target = target
        self._on_scan_start = on_scan_start
        self._startup_open = True
        self._startup_wait_pending = False

    def __getattr__(self, name: str) -> Any:
        target = object.__getattribute__(self, "_target")
        if name in self._POWER_DEDUP_METHODS:
            def _dedup_power(*args: Any, **kwargs: Any) -> Any:
                if object.__getattribute__(self, "_startup_open"):
                    if name == "power_on_sequence":
                        object.__setattr__(self, "_startup_wait_pending", True)
                    return None
                return getattr(target, name)(*args, **kwargs)

            return _dedup_power

        attr = getattr(target, name)
        if not callable(attr):
            return attr
        on_scan_start = object.__getattribute__(self, "_on_scan_start")

        def _forward(*args: Any, **kwargs: Any) -> Any:
            if name in self._LEAVES_STARTUP_METHODS:
                object.__setattr__(self, "_startup_open", False)
                object.__setattr__(self, "_startup_wait_pending", False)
            if name in ("set_frequency", "rf_output_on", "measure_power_with_average"):
                on_scan_start()
            return attr(*args, **kwargs)

        return _forward

    def consume_startup_wait(self) -> bool:
        if self._startup_open and self._startup_wait_pending:
            self._startup_wait_pending = False
            return True
        return False


class _ResumeStartupSleep:
    """与 `_ResumeStartupPortFacade` 配对的续测等待器：跳过服务重复的首次上电稳定等待。"""

    def __init__(self, base: Callable[[float], None] | None, facade: _ResumeStartupPortFacade) -> None:
        self._base = base
        self._facade = facade

    def __call__(self, seconds: float) -> None:
        if self._facade.consume_startup_wait():
            return
        if self._base is not None:
            self._base(seconds)
        else:
            time.sleep(seconds)

    def wait_cancellable(self, seconds: float, token: CancellationToken) -> None:
        if self._facade.consume_startup_wait():
            token.raise_if_cancelled()
            return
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
                    _sibling_cable_loss_inputs(store, run_id, target_frequencies=freqs)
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
