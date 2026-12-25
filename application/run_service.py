"""应用层运行创建服务：把已校验配置冻结为运行快照。

本模块实现“创建运行”操作：

- 创建快照前执行**完整运行配置校验**，阶段专用校验通过但完整校验失败的配置
  不会产生可运行的运行目录。
- 通过 :class:`RunRepositoryPort` 在运行目录写入不可变的 ``config.json`` 和初始 manifest。
- 返回 :class:`RunSnapshot`，后续阶段据此携带的运行目录读取配置和写入结果。
- 提供 :func:`load_run_configuration`，使快照可以脱离 GUI 单独加载并重新校验。
- 提供 :func:`discard_unstarted_run`，只允许撤销“已创建但从未开始”的运行；
  已开始或已完成的运行绝不被补偿/放弃流程删除。

本模块只依赖领域模型与端口，不导入基础设施或 Qt。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from application.dto.resume import FrozenDocument, FrozenDocumentKind
from application.errors import ConfigurationError
from application.ports.config_repository import ConfigurationLoadResult
from application.ports.resume_store import ResumeReadOnlyStorePort, ResumeStoreError
from application.ports.run_repository import RunRepositoryPort
from domain.configuration.document import RunConfiguration
from domain.configuration.mapping import RunResourceMapping
from domain.configuration.plan import TestPlan
from domain.configuration.types import ConfigValidationResult
from domain.configuration.validation_document import (
    require_current_schema_version,
    validate_run_configuration,
)
from domain.resume.models import StageTaskIdentity
from domain.run.models import (
    HARDWARE_CONFIG_INPUT_PATH,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
    FileReference,
    StageStatus,
    TERMINAL_RUN_STATUSES,
    RunManifest,
    RunStatus,
    utc_now_iso,
)


RUN_CONFIG_SNAPSHOT_SCHEMA_VERSION = 1
STAGE_CONFIG_DOCUMENT_RUN_CONFIG_KEY = "run_config"
STAGE_CONFIG_DOCUMENT_HARDWARE_KEY = "hardware_config"
STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION = "stage-config/1.0"

# 挂到项目专用 ``pa_auto_test`` logger 树下（与 infrastructure.logging.get_logger
# 的命名规则一致），清理失败的 ERROR 日志才能进入 ``setup_logging`` 的日志文件；
# 不直接导入 infrastructure，保持应用层依赖边界。
logger = logging.getLogger("pa_auto_test." + __name__)


class RunNotResumable(ConfigurationError):
    """运行不可继续测量（终态、缺硬件配置快照或快照校验失败）。

    调用方应据此提示用户创建新运行，而不是回退到全局配置或其它运行目录。
    """


class RunIntegrityError(RunNotResumable):
    """运行目录文件缺失、被替换或未通过快照校验。"""


class RunNotDiscardable(ConfigurationError):
    """运行已开始或已结束，不能按“未开始运行”放弃。

    放弃/失败补偿只能撤销从未开始的运行目录；已经进入测量阶段或已有终态的阶段
    记录说明这份运行代表真实测量历史，删除它会丢失可追溯结果，因此必须拒绝。
    """


@dataclass(frozen=True)
class FileCheck:
    """一个 manifest 文件引用的离线校验结果。"""

    path: str
    valid: bool
    error: str | None = None


@dataclass(frozen=True)
class RunInspection:
    """运行目录的只读诊断结果。"""

    manifest: RunManifest
    files: tuple[FileCheck, ...]
    resumable: bool
    reason: str | None = None
    failure_kind: str | None = None


def inspect_run(
    run_repository: RunRepositoryPort,
    run_id: str,
    *,
    verify_files: bool = False,
) -> RunInspection:
    """只读检查运行状态、配置和可恢复性，不修改 manifest 或连接硬件。"""
    manifest = run_repository.load_manifest(run_id)
    checks: list[FileCheck] = []
    references: list[FileReference] = []
    if manifest.config is not None:
        references.append(manifest.config)
    references.extend(manifest.inputs)
    if verify_files:
        references.extend(manifest.outputs)
    for reference in references:
        try:
            run_repository.verify_file(run_id, reference)
        except (OSError, ValueError) as error:
            checks.append(FileCheck(reference.path, False, str(error)))
        else:
            checks.append(FileCheck(reference.path, True))

    if any(not item.valid for item in checks):
        return RunInspection(
            manifest, tuple(checks), False, "运行目录存在文件完整性错误", "integrity"
        )

    if manifest.status is RunStatus.RUNNING:
        return RunInspection(
            manifest, tuple(checks), False,
            "运行仍处于 running，必须确认原进程已退出后再显式处理",
            "not_resumable",
        )
    if manifest.status in TERMINAL_RUN_STATUSES:
        return RunInspection(
            manifest, tuple(checks), False,
            f"运行已处于终态 {manifest.status.value}，请创建新运行",
            "not_resumable",
        )
    try:
        loaded = load_run_configuration(run_repository, run_id)
        if not loaded.valid:
            raise RunIntegrityError(
                "运行配置快照校验失败: " + _validation_details(loaded.validation)
            )
        load_hardware_config(run_repository, run_id)
        _require_completed_stage_inputs(run_repository, manifest)
    except OSError as error:
        return RunInspection(manifest, tuple(checks), False, str(error), "integrity")
    except ValueError as error:
        return RunInspection(manifest, tuple(checks), False, str(error), "integrity")
    return RunInspection(manifest, tuple(checks), True)


def _require_completed_stage_inputs(
    run_repository: RunRepositoryPort, manifest: RunManifest
) -> None:
    """只校验已完成阶段的结果输入，避免无关输出阻断前置恢复检查。"""
    for name in (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING):
        record = manifest.stage(name)
        if record.status is not StageStatus.COMPLETED or record.result is None:
            continue
        reference = next((item for item in manifest.inputs if item.path == record.result), None)
        if reference is None:
            raise RunIntegrityError(f"阶段 {name} 的结果未登记: {record.result}")
        try:
            run_repository.verify_file(manifest.run_id, reference)
        except (OSError, ValueError) as error:
            raise RunIntegrityError(f"阶段 {name} 的输入校验失败: {error}") from error


@dataclass(frozen=True)
class RunSnapshot:
    """一次已创建运行的标识、目录和初始配置快照引用。

    运行契约快照必须同时冻结硬件配置，因此 ``hardware_config_path`` 是必需
    字段且不允许为空；没有运行目录与硬件配置快照就没有可恢复的运行。
    """

    run_id: str
    run_directory: Path
    config_path: Path
    manifest: RunManifest
    hardware_config_path: Path

    def __post_init__(self) -> None:
        # 类型标注只提供静态保证，这里补上运行时保证：即便显式传入 None 也拒绝，
        # 避免构造出缺少硬件配置、无法被 load_prepared_run 恢复的快照。
        if self.hardware_config_path is None:
            raise ValueError(
                "RunSnapshot.hardware_config_path 不能为空："
                "运行契约快照必须包含 inputs/hardware_config.json"
            )


def configuration_snapshot(
    configuration: RunConfiguration,
    *,
    run_id: str,
    software_version: str | None = None,
    git_commit: str | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """把一次运行的完整配置序列化成运行目录 ``config.json`` 的内容。"""
    return {
        "schema_version": RUN_CONFIG_SNAPSHOT_SCHEMA_VERSION,
        "run_id": run_id,
        "created_at": created_at,
        "software_version": software_version,
        "git_commit": git_commit,
        "test_plan": configuration.test_plan.to_dict(),
        "run_mapping": configuration.run_mapping.to_dict(),
    }


def _validation_details(validation: ConfigValidationResult) -> str:
    return "; ".join(f"{issue.path}: {issue.message}" for issue in validation.errors)


def create_run_snapshot(
    loaded: ConfigurationLoadResult,
    *,
    run_repository: RunRepositoryPort,
    run_id: str,
    hardware_config: Mapping[str, Any],
    software_version: str | None = None,
    git_commit: str | None = None,
    notes: str | None = None,
    product_name: str | None = None,
    now: datetime | None = None,
) -> RunSnapshot:
    """校验配置并创建运行快照，失败时不产生可运行的运行目录。

    创建完整运行必须同时通过两层校验：

    1. 调用方加载结果 ``loaded.valid``（可能包含文件格式/版本转换错误）。
    2. 领域层的完整运行校验 :func:`validate_run_configuration`。

    功率语义标记、驱放最大输入等当前必填项都已在上述校验中判定；阶段专用校验（线损、
    驱动映射）通过但完整运行校验失败的配置仍会被拒绝，不会留下半成品运行目录，也不会
    被后续阶段误当作可运行运行。

    ``hardware_config`` 是**必需参数**：本次运行用于装配硬件端口的完整配置
    （旧版组合格式）。它会被冻结为 ``inputs/hardware_config.json`` 并登记到
    manifest，使运行目录自包含；硬件连接和测量阶段只消费该快照，而不是全局
    可变配置。缺少该参数、显式传入 ``None`` 或传入非映射对象时，都在创建任何
    运行目录之前立即失败，保证任何成功创建的运行都可以按当前恢复规则（
    ``load_prepared_run``）重新加载。

    硬件快照写入、登记或 manifest 更新失败时，会调用仓储的 ``discard_run``
    撤销刚创建的整个运行目录，不遗留看似有效的半成品运行；原始异常仍向
    调用方抛出，清理失败只记录日志，不掩盖创建错误。
    """
    if hardware_config is None:
        raise ValueError(
            "运行契约必须包含硬件配置快照：create_run_snapshot 的 "
            "hardware_config 不能为 None，缺少硬件配置的运行无法恢复"
        )
    if not isinstance(hardware_config, Mapping):
        # 在创建运行目录前拒绝非法参数，避免依赖后续补偿清理。
        raise ValueError("hardware_config 必须是配置映射")
    if not loaded.valid:
        raise ValueError(
            "运行配置校验失败，不能创建执行上下文: "
            + _validation_details(loaded.validation)
        )
    # 规则 16：1.0 配置可查看/导出，但不能据此创建新运行。
    version_issues = require_current_schema_version(loaded.configuration)
    if version_issues:
        raise ValueError(
            "旧版配置不能创建执行上下文: " + _validation_details(
                ConfigValidationResult(errors=version_issues, warnings=[])
            )
        )
    full_validation = validate_run_configuration(loaded.configuration)
    if not full_validation.valid:
        raise ValueError(
            "完整运行配置校验失败，不能创建执行上下文: "
            + _validation_details(full_validation)
        )
    created_at = utc_now_iso(now)
    payload = configuration_snapshot(
        loaded.configuration,
        run_id=run_id,
        software_version=software_version,
        git_commit=git_commit,
        created_at=created_at,
    )
    layout, manifest = run_repository.create_run(
        payload,
        run_id=run_id,
        software_version=software_version,
        notes=notes,
        product_name=product_name,
        now=now,
    )
    try:
        hardware_config_path = _freeze_hardware_config(
            run_repository, layout.run_id, hardware_config, now=now
        )
    except Exception:
        # 创建后的任何失败都撤销整个运行目录，不遗留半成品运行。
        _discard_created_run(run_repository, layout.run_id)
        raise
    return RunSnapshot(
        run_id=manifest.run_id,
        run_directory=Path(layout.run_directory),
        config_path=Path(layout.config_path),
        manifest=manifest,
        hardware_config_path=hardware_config_path,
    )


def _discard_created_run(run_repository: RunRepositoryPort, run_id: str) -> None:
    """创建失败后补偿清理整个运行目录；清理失败不掩盖原始创建异常。"""
    try:
        run_repository.discard_run(run_id)
    except Exception:  # noqa: BLE001 - 只记录清理失败上下文，仍抛原始异常
        logger.error(
            "硬件快照写入失败后清理运行目录 %s 也失败了；"
            "运行根目录中可能残留半成品运行，请人工检查",
            run_id,
            exc_info=True,
        )


def _freeze_hardware_config(
    run_repository: RunRepositoryPort,
    run_id: str,
    hardware_config: Mapping[str, Any],
    *,
    now: datetime | None,
) -> Path:
    """把硬件装配配置原子写入运行目录并登记，返回快照绝对路径。

    调用方 :func:`create_run_snapshot` 已在创建运行目录前校验 ``hardware_config``
    是配置映射，因此本函数不再重复校验类型。写入、登记或 manifest 更新抛出的
    异常直接上抛，由调用方通过 ``discard_run`` 撤销整个运行目录，因此本函数不做
    文件级补偿清理。
    """
    relative = run_repository.write_run_json(
        run_id, HARDWARE_CONFIG_INPUT_PATH, dict(hardware_config)
    )
    reference = run_repository.register_file(
        run_id,
        relative,
        description="硬件组装配置快照",
        now=now,
    )
    layout = run_repository.layout(run_id)
    return Path(layout.run_directory) / reference.path


def discard_unstarted_run(
    run_repository: RunRepositoryPort, run_id: str
) -> str:
    """撤销一个**尚未开始**的运行目录，并返回运行标识。

    这是“连接失败补偿”和“放弃/退出”共用的用例，业务判断只在这里做一次：

    - 只有 manifest 状态为 ``created`` 且全部阶段仍为 ``pending`` 才允许撤销；
    - 已进入测量（``running``）、已有任何阶段开始/结束，或运行已处于终态时抛出
      :class:`RunNotDiscardable`，文件系统保持不变；
    - 运行目录不存在时按幂等无操作处理，重复补偿不会失败，也**不会**再触碰该路径；
    - 目录存在但结构不完整或被替换时不做猜测，直接失败交给人工诊断。

    仓储层的 :meth:`RunRepositoryPort.discard_run` 仍只承担底层删除，不增加业务
    判断；本函数只在确认“未开始”后调用它。崩溃/强杀留下的残留运行不在这里自动
    扫描，仍通过历史/诊断工具处理。
    """
    layout = run_repository.layout(run_id)
    directory = Path(layout.run_directory)
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        # 路径存在但不是本仓储创建的运行目录：按底层同一条拒绝规则失败，
        # 不在这里猜测，也不删除任何内容。
        return run_repository.discard_run(run_id)
    if not directory.is_dir():
        # 目录已经不存在，撤销的正确结果就是“没有这份运行”。这里刻意不调用
        # discard_run()：检查与删除之间可能有另一个进程用同一 run_id 写出新的
        # 运行目录，盲目交给底层删除会删掉不属于本次补偿的运行。
        logger.info("运行 %s 的目录已不存在，按幂等撤销处理", run_id)
        return layout.run_id
    manifest = run_repository.load_manifest(run_id)
    _ensure_run_unstarted(manifest)
    discarded = run_repository.discard_run(run_id, expected_manifest=manifest)
    logger.info("已撤销未开始的运行 %s", run_id)
    return discarded


def _ensure_run_unstarted(manifest: RunManifest) -> None:
    """拒绝把已开始或已结束的运行当作未开始运行撤销。"""
    if manifest.status is not RunStatus.CREATED:
        raise RunNotDiscardable(
            f"运行 {manifest.run_id} 的状态为 {manifest.status.value}，"
            "已开始或已结束，不能按未开始运行放弃"
        )
    started = sorted(
        name
        for name, record in manifest.stages.items()
        if record.status is not StageStatus.PENDING
    )
    if started:
        raise RunNotDiscardable(
            f"运行 {manifest.run_id} 已有阶段开始或结束（{', '.join(started)}），"
            "不能按未开始运行放弃"
        )


def read_run_configuration_snapshot(
    run_repository: RunRepositoryPort, run_id: str
) -> dict[str, Any]:
    """读取领域配置快照并预检版本，不解析模型或读取硬件装配。"""
    payload = run_repository.read_config(run_id)
    return _preflight_run_configuration_snapshot(run_id, payload)


def _preflight_run_configuration_snapshot(run_id: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"运行 {run_id} 的 config.json 根节点必须是对象")
    version = payload.get("schema_version")
    if version != RUN_CONFIG_SNAPSHOT_SCHEMA_VERSION:
        raise ValueError(
            f"运行 {run_id} 的 config.json schema_version 不受支持: {version!r}，"
            f"期望 {RUN_CONFIG_SNAPSHOT_SCHEMA_VERSION}"
        )

    plan = payload.get("test_plan")
    mapping = payload.get("run_mapping")
    if not isinstance(plan, Mapping) or not isinstance(mapping, Mapping):
        return payload
    plan_version = plan.get("schema_version")
    mapping_version = mapping.get("schema_version")
    if all(
        isinstance(version, str) and version in ("1.0", "1.1")
        for version in (plan_version, mapping_version)
    ):
        # 版本门禁只读取两个版本字段；不把历史文档交给模型解析器。
        versions = RunConfiguration(
            TestPlan(schema_version=plan_version),
            RunResourceMapping(schema_version=mapping_version),
        )
        issues = require_current_schema_version(versions)
        raise RunIntegrityError(
            "运行使用旧版配置，不能继续测量: "
            + _validation_details(ConfigValidationResult(errors=issues, warnings=[]))
        )
    return payload


def load_run_configuration(
    run_repository: RunRepositoryPort, run_id: str, *, payload: dict[str, Any] | None = None
) -> ConfigurationLoadResult:
    """重建并校验领域配置；``payload`` 必须来自同一运行的快照读取入口。"""
    if payload is None:
        payload = read_run_configuration_snapshot(run_repository, run_id)
    else:
        payload = _preflight_run_configuration_snapshot(run_id, payload)
    try:
        plan = payload["test_plan"]
        mapping = payload["run_mapping"]
        if not isinstance(plan, Mapping):
            raise TypeError("test_plan 必须是对象")
        if not isinstance(mapping, Mapping):
            raise TypeError("run_mapping 必须是对象")
        test_plan = TestPlan.from_dict(plan)
        run_mapping = RunResourceMapping.from_dict(mapping)
    except (KeyError, TypeError) as error:
        raise ValueError(f"运行 {run_id} 的 config.json 缺少必需的配置段: {error}") from error
    configuration = RunConfiguration(test_plan=test_plan, run_mapping=run_mapping)
    validation = validate_run_configuration(configuration)
    if validation.valid:
        # 旧/当前混合版本不能通过，但应走普通配置校验失败路径。
        validation = ConfigValidationResult(
            errors=require_current_schema_version(configuration),
            warnings=validation.warnings,
        )
    return ConfigurationLoadResult(configuration=configuration, validation=validation)


def ensure_run_resumable(manifest: RunManifest) -> None:
    """拒绝把已完成、失败或取消的运行当作可继续测量的运行。

    重跑终态运行必须创建新运行或走显式覆盖流程，因此加载阶段就要失败，
    避免把用户带到连接仪器和接线确认之后才在阶段启动时失败。
    """
    if manifest.status in TERMINAL_RUN_STATUSES:
        raise RunNotResumable(
            f"运行 {manifest.run_id} 已处于终态 {manifest.status.value}，不能继续测量；"
            "请创建新运行"
        )


def has_run_contract(value: Any) -> bool:
    """运行契约的唯一判据：``PreparedRun`` 与 GUI 边界共用这一处实现。

    运行契约要求四项同时成立：运行标识（非空字符串）、运行目录、运行仓储与可调用
    的冻结快照解析入口（``hardware_connection_path()``）。任何一项缺失都视为“没有
    运行契约”，调用方必须明确失败，绝不退回全局可变配置。

    判据只读取属性、不要求具体类型，因此对真实
    :class:`application.dto.prepared_run.PreparedRun` 与测试契约替身给出同一个答案；
    :attr:`application.dto.prepared_run.PreparedRun.has_run_contract` 与
    :func:`presentation.qt.run_contract.is_valid_prepared_run` 都委托到这里，
    不允许再出现第二套判据。

    读取顺序（``run_id`` → ``run_directory`` → ``run_repository`` →
    ``hardware_connection_path``）是判据的一部分：按“最便宜的检查优先”短路，且
    ``tests/ui/test_gui_workers.py::_StopDuringValidation`` 依赖先读 ``run_id`` 来
    精确覆盖“校验期间收到停止请求”的分支。调整顺序请同时检查该测试。
    """
    if value is None:
        return False
    run_id = getattr(value, "run_id", None)
    if not isinstance(run_id, str) or not run_id.strip():
        return False
    if getattr(value, "run_directory", None) is None:
        return False
    if getattr(value, "run_repository", None) is None:
        return False
    return callable(getattr(value, "hardware_connection_path", None))


# 运行契约完整性校验所需的最小仓储能力：
#
# - ``read_config`` / ``read_run_json``：分别读取领域配置快照和任意已登记 JSON 输入；
# - ``load_manifest`` / ``verify_file``：解析硬件快照登记项并校验 SHA-256 与大小。
#
# ``run_repository`` 非空即代表这是一个运行契约运行；此时缺少任一能力都必须明确
# 失败，绝不因为方法缺失而静默跳过快照校验后继续连接仪器。
REQUIRED_RUN_REPOSITORY_METHODS: tuple[str, ...] = (
    "read_config",
    "read_run_json",
    "load_manifest",
    "verify_file",
)


def ensure_run_repository_supports_run_contract(run_repository: Any) -> None:
    """确认运行契约仓储具备快照完整性校验所需的全部能力。

    运行契约仓储缺少必需方法（``None``、错误注入、旧替身或未实现的适配器）时抛出
    :class:`RunNotResumable`：装配不完整不允许被当成“无需校验”，否则会绕过冻结快照
    的完整性检查。这里没有“没有仓储即无需校验”的早退——运行契约缺失属于调用错误。
    """
    missing = [
        name
        for name in REQUIRED_RUN_REPOSITORY_METHODS
        if not callable(getattr(run_repository, name, None))
    ]
    if missing:
        raise RunNotResumable(
            "运行契约仓储不完整，缺少 " + ", ".join(missing)
            + "，无法校验冻结快照；请重新连接仪器"
        )


def load_hardware_config(
    run_repository: RunRepositoryPort, run_id: str
) -> Mapping[str, Any]:
    """读取并校验当前运行已登记的硬件配置快照对象。

    这是硬件装配快照的**统一校验入口**：按 manifest 登记查找
    ``inputs/hardware_config.json``、校验 SHA-256 与大小，再确认根节点是 JSON
    对象。硬件快照不按领域运行配置解析，因此允许拥有与 ``config.json`` 完全不同的
    字段集合；缺少登记、文件被替换或根节点不是对象时抛出 :class:`RunNotResumable`，
    绝不回退到全局配置。
    """
    ensure_run_repository_supports_run_contract(run_repository)
    try:
        payload = run_repository.read_run_json(run_id, HARDWARE_CONFIG_INPUT_PATH)
    except RunNotResumable:
        raise
    except (OSError, ValueError) as error:
        raise RunNotResumable(
            f"运行 {run_id} 的硬件配置快照校验失败: {error}"
        ) from error
    if not isinstance(payload, Mapping):
        raise RunNotResumable(
            f"运行 {run_id} 的硬件配置快照根节点必须是 JSON 对象"
        )
    return payload


def find_run_hardware_config(
    run_repository: RunRepositoryPort, run_id: str
) -> Path:
    """返回当前运行**已登记且校验通过**的硬件配置快照绝对路径。

    运行目录内没有登记硬件配置快照、文件缺失或 SHA-256/大小不一致时抛出
    :class:`RunNotResumable`，保证硬件连接与测量阶段不会回退到全局可变配置。

    本函数只按硬件装配快照的规则做登记与完整性校验（manifest 引用 + SHA-256/
    大小），**不**把硬件配置当作领域运行配置解析。硬件快照的 schema 与领域配置
    快照 ``config.json`` 相互独立、可以各自演化；两者的从属关系由同一份带
    ``run_id`` 的运行 manifest 保证，无需互相套用对方的 schema。
    """
    ensure_run_repository_supports_run_contract(run_repository)
    manifest = run_repository.load_manifest(run_id)
    reference = next(
        (item for item in manifest.inputs if item.path == HARDWARE_CONFIG_INPUT_PATH),
        None,
    )
    if reference is None:
        raise RunNotResumable(
            f"运行 {run_id} 缺少硬件配置快照，不能继续测量；请重新保存配置并连接仪器"
        )
    try:
        return run_repository.verify_file(run_id, reference)
    except (FileNotFoundError, ValueError) as error:
        raise RunNotResumable(
            f"运行 {run_id} 的硬件配置快照校验失败: {error}"
        ) from error


def build_stage_config_document_body(
    run_config: Mapping[str, Any],
    hardware_config: Mapping[str, Any],
) -> bytes:
    """构建阶段任务冻结配置正文（运行配置 + 硬件装配快照的规范 JSON）。

    与 ``infrastructure.persistence.resume_files.build_stage_config_document_body``
    逐字节一致，供应用层组装 ``FrozenDocument`` 而不反向依赖基础设施。
    """
    if not isinstance(run_config, Mapping):
        raise TypeError("run_config 必须是配置映射")
    if not isinstance(hardware_config, Mapping):
        raise TypeError("hardware_config 必须是配置映射")
    return json.dumps(
        {
            "schema_version": STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION,
            STAGE_CONFIG_DOCUMENT_RUN_CONFIG_KEY: dict(run_config),
            STAGE_CONFIG_DOCUMENT_HARDWARE_KEY: dict(hardware_config),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def verify_stage_task_config_snapshot(
    run_repository: RunRepositoryPort,
    resume_store: ResumeReadOnlyStorePort,
    stage_task_id: str,
) -> FrozenDocument:
    """交叉校验阶段任务冻结配置正文与运行容器内既有快照。

    阶段任务库内正文是恢复权威；``config.json`` 与 ``inputs/hardware_config.json``
    继续供既有消费者使用。读取时同时校验两者语义一致，任一被替换、缺失或与冻结
    正文不符都抛出 :class:`RunIntegrityError`，不回退到全局可变配置。
    """
    identity = StageTaskIdentity.from_stage_task_id(stage_task_id)
    try:
        document = resume_store.read_frozen_document(
            stage_task_id, FrozenDocumentKind.CONFIG
        )
    except ResumeStoreError as error:
        raise RunIntegrityError(
            f"阶段任务 {stage_task_id} 的冻结配置正文不可用: {error}"
        ) from error
    try:
        payload = json.loads(document.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RunIntegrityError(
            f"阶段任务 {stage_task_id} 的冻结配置正文不是合法 UTF-8 JSON: {error}"
        ) from error
    if not isinstance(payload, Mapping):
        raise RunIntegrityError(
            f"阶段任务 {stage_task_id} 的冻结配置根节点必须是对象"
        )
    schema_version = payload.get("schema_version")
    if not isinstance(schema_version, str) or not schema_version.strip():
        raise RunIntegrityError(
            f"阶段任务 {stage_task_id} 的冻结配置缺少非空 schema_version"
        )
    try:
        run_config = run_repository.read_config(identity.run_id)
        hardware_config = run_repository.read_run_json(
            identity.run_id, HARDWARE_CONFIG_INPUT_PATH
        )
    except (OSError, ValueError) as error:
        raise RunIntegrityError(
            f"运行 {identity.run_id} 的既有快照不可用: {error}"
        ) from error
    if payload.get(STAGE_CONFIG_DOCUMENT_RUN_CONFIG_KEY) != run_config:
        raise RunIntegrityError(
            f"阶段任务 {stage_task_id} 的冻结运行配置与 config.json 不一致"
        )
    if payload.get(STAGE_CONFIG_DOCUMENT_HARDWARE_KEY) != hardware_config:
        raise RunIntegrityError(
            f"阶段任务 {stage_task_id} 的冻结硬件配置与硬件快照不一致"
        )
    return document


def ensure_domain_snapshot_is_intact(run_repository: Any, run_id: str) -> None:
    """校验领域配置快照的 manifest 完整性、schema 与完整运行语义。"""
    try:
        loaded = load_run_configuration(run_repository, run_id)
    except RunNotResumable:
        raise
    except Exception as error:  # noqa: BLE001 - 统一转成前置校验失败
        raise RunNotResumable(
            f"无法读取运行 {run_id} 的配置快照，拒绝连接仪器: {error}"
        ) from error
    if not loaded.valid:
        details = "; ".join(
            f"{issue.path}: {issue.message}" for issue in loaded.validation.errors
        )
        raise RunNotResumable(
            f"运行 {run_id} 的配置快照校验失败，拒绝连接仪器；"
            f"请重新保存配置并连接仪器: {details}"
        )


def ensure_hardware_snapshot_is_intact(run_repository: Any, run_id: str) -> None:
    """按硬件装配快照规则校验 manifest 登记、SHA-256/大小与 JSON 对象。"""
    load_hardware_config(run_repository, run_id)


def ensure_run_snapshots_are_intact(prepared_run: Any) -> None:
    """校验运行契约的领域配置与硬件装配两份冻结快照，绝不退到全局配置。"""
    run_repository = prepared_run.run_repository
    ensure_run_repository_supports_run_contract(run_repository)
    run_id = prepared_run.context.run_id
    ensure_domain_snapshot_is_intact(run_repository, run_id)
    ensure_hardware_snapshot_is_intact(run_repository, run_id)


__all__ = [
    "RUN_CONFIG_SNAPSHOT_SCHEMA_VERSION",
    "REQUIRED_RUN_REPOSITORY_METHODS",
    "RunNotResumable",
    "RunIntegrityError",
    "RunNotDiscardable",
    "RunInspection",
    "FileCheck",
    "RunSnapshot",
    "STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION",
    "build_stage_config_document_body",
    "configuration_snapshot",
    "create_run_snapshot",
    "discard_unstarted_run",
    "ensure_run_repository_supports_run_contract",
    "ensure_run_resumable",
    "ensure_domain_snapshot_is_intact",
    "ensure_hardware_snapshot_is_intact",
    "ensure_run_snapshots_are_intact",
    "find_run_hardware_config",
    "has_run_contract",
    "inspect_run",
    "load_hardware_config",
    "load_run_configuration",
    "read_run_configuration_snapshot",
    "verify_stage_task_config_snapshot",
]
