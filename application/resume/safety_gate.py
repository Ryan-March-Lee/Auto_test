"""S3.2 显式继续安全门与安全启动顺序（纯应用层，不依赖 Qt / 基础设施 / 仪器包）。

调用契约（首次定型，UI/组合根 S3.3/S5.1 只经本模块契约发起显式继续）：

1. ``ResumeSafetyGate.explicit_continue(...)``（或已持有租约时的
   ``continue_with_lease(lease, ...)``）是唯一主动继续入口；只读发现/浏览/加载
   不经过本模块，也不会触发任何仪器动作。``ResumeSafetyCheckPort.check`` 仅做
   S1.1 纯函数检查判定，不连接仪器、不写库。
2. ``explicit_continue`` 通过 ``ownership.session(run_id, store)`` 取得唯一一个
   ``ResumeSessionLease``，在同一个 ``with`` 块内依次完成：
   ① 七类条件矩阵核对与冻结正文 SHA-256 校验 →
   ② S1.4b ``resume_in_active_lease`` 租约内重检与起点授权 →
   ③ 重连/重初始化仪器 → 安全起始低功率 → 上电时序 → 等待稳定 →
   ④ 同一 ``lease.start_attempt`` 与 ``RecoveryRecord`` 持久化 →
   测量回调（在同一租约内开始测量循环）。
   中途绝不退出、释放或重取租约，绝不消费锁外预检缓存结果。
3. ``continue_with_lease`` 不进入也不退出调用方传入的租约，但要求当前线程正持有
   有效租约凭证（缺租约、已退出租约、伪造租约或另一 ``run_id`` 的租约一律拒绝，
   且仪器调用为 0）。
4. 任一门禁或条件未满足：抛 :class:`ResumeSafetyGateError`（兼容
   ``ResumeSafetyCheckError`` 与 ``ResumeManagementError``），保留存档、不新建
   尝试、不调用仪器；启动准备阶段失败：在同一租约内先做安全清理（RF -> 电源 ->
   连接），关闭本次已开尝试，抛出标明“未开测”的 :class:`ResumeStartupFailureError`，
   绝不进入测量循环。
5. 配置变化分支：
   - ``restore_frozen``：恢复原冻结配置正文（同一 ``stage_task_id``、同一冻结配置
     摘要，不新建任务）；
   - ``new_task``：必须在进入旧租约之前通过 ``RestartResumeTaskRequest`` 调用
     注入的 ``restart_service.restart_task`` 建新容器/新阶段任务（非重入守卫不得在
     租约内嵌套）；旧任务存档与进度不变，新任务进度从 0 开始。
"""

from __future__ import annotations

import builtins
import hashlib
import json
import math
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from uuid import uuid4

from application.lifecycle.measurement_runtime import classify_interruption

from application.dto.resume import (
    CreateResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    RestartResumeTaskRequest,
    ResumeSafetyCheckRequest,
    ResumeSafetyCheckResult,
    evaluate_resume_safety_check,
)
from application.measurements.cleanup import attach_secondary_error
from application.measurements.timing import (
    DEFAULT_AMPLIFIER_SETTLE_DELAY_S,
    DEFAULT_CABLE_LOSS_SETTLE_DELAY_S,
    DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S,
    settle_delay_from_config,
    settle_delay_seconds,
)
from application.ports.cancellation import CancellationMode, MeasurementCancelled
from application.ports.measurement_session import (
    ReconnectableMeasurementSessionBinding,
    MeasurementSessionPort,
    ReconnectableMeasurementSessionPort,
    SafetyCleanupError,
)
from application.ports.measurement_instrument import (
    MainAmplifierPowerHandoff,
    MainAmplifierPowerPort,
)
from application.ports.resume_safety import ResumeSafetyCheckError, ResumeSafetyCheckPort
from application.ports.resume_store import ResumeStoreError
from application.resume.management_service import (
    ResumeManagementError,
    ResumeOwnershipError,
    _token_has_valid_provenance,
    resume_in_active_lease,
)
from application.run_service import (
    STAGE_CONFIG_DOCUMENT_HARDWARE_KEY,
    STAGE_CONFIG_DOCUMENT_RUN_CONFIG_KEY,
)
from domain.resume.models import (
    PROTECTION_STATE_ACTIVE,
    PROTECTION_STATE_UNKNOWN,
    InterruptionKind,
    PlannedMeasurementGrid,
    RecoveryRecord,
    ResumeContractError,
    ResumeLifecycleState,
    ResumeStartPosition,
    StageTaskIdentity,
    TaskDeliveryStatus,
    parse_stage_task_id,
    plan_amplifier_resume,
    plan_driver_mapping_resume_rounds,
    resolve_protection_state,
)
from domain.run.models import HARDWARE_CONFIG_INPUT_PATH, generate_run_id

# 当前线程/调用正在执行的显式继续取消令牌；只用于让既有的租约检查点、等待与
# 测量循环自动感知停止请求，不在共享安全门对象上保存永久调用状态。
_ACTIVE_RESUME_CANCELLATION_TOKEN: ContextVar[Any] = ContextVar(
    "active_resume_cancellation_token", default=None
)


def _active_cancellation_token() -> Any:
    return _ACTIVE_RESUME_CANCELLATION_TOKEN.get()


def _raise_if_active_cancel_requested() -> None:
    token = _active_cancellation_token()
    if token is None:
        return
    raise_if_cancelled = getattr(token, "raise_if_cancelled", None)
    if callable(raise_if_cancelled):
        raise_if_cancelled()
        return
    if getattr(token, "is_cancelled", False):
        mode = getattr(token, "mode", None) or CancellationMode.STOP
        reason = getattr(token, "reason", None) or "用户停止"
        raise MeasurementCancelled(mode, reason)


def _notify_observer(observer: Callable[..., Any] | None, *args: Any) -> None:
    if callable(observer):
        observer(*args)


# 七类矩阵条件键（顺序与 Spec「续测前检查与安全边界」表格一致）。
MANUAL_OR_NORMAL_EXIT = "manual_or_normal_exit"
INSTRUMENT_COMMUNICATION = "instrument_communication"
CRASH_OR_POWER_LOSS = "crash_or_power_loss"
POWER_PROTECTION = "power_protection"
CONFIGURATION_CHANGE = "configuration_change"
CALIBRATION_CHANGE = "calibration_change"
DUT_OR_WIRING_CHANGE = "dut_or_wiring_change"

MATRIX_CATEGORIES: tuple[str, ...] = (
    MANUAL_OR_NORMAL_EXIT,
    INSTRUMENT_COMMUNICATION,
    CRASH_OR_POWER_LOSS,
    POWER_PROTECTION,
    CONFIGURATION_CHANGE,
    CALIBRATION_CHANGE,
    DUT_OR_WIRING_CHANGE,
)

CONFIG_ACTION_NONE = "none"
CONFIG_ACTION_RESTORE_FROZEN = "restore_frozen"
CONFIG_ACTION_NEW_TASK = "new_task"
_CONFIG_ACTIONS = (None, CONFIG_ACTION_RESTORE_FROZEN, CONFIG_ACTION_NEW_TASK)

DEFAULT_SAFE_START_POWER_DBM = -40.0
_SAFE_POWER_SAFETY_MARGIN_DB = 5.0

_SAFETY_BOOL_FIELDS: tuple[str, ...] = (
    "explicit_user_continue",
    "instrument_connection_verified",
    "wiring_confirmed",
    "power_confirmed",
    "configuration_confirmed",
    "calibration_confirmed",
    "communication_recovered",
    "protection_cause_cleared",
    "device_actual_safety_confirmed",
)

_STAGE_DEFAULT_SETTLE: Mapping[str, float] = {
    "cable_loss": DEFAULT_CABLE_LOSS_SETTLE_DELAY_S,
    "driver_mapping": DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S,
    "amplifier": DEFAULT_AMPLIFIER_SETTLE_DELAY_S,
}

_MATRIX_TITLES: Mapping[str, str] = {
    MANUAL_OR_NORMAL_EXIT: "手动停止或正常退出",
    INSTRUMENT_COMMUNICATION: "仪器通信异常",
    CRASH_OR_POWER_LOSS: "软件崩溃或电脑断电",
    POWER_PROTECTION: "功率保护触发",
    CONFIGURATION_CHANGE: "测量配置变化",
    CALIBRATION_CHANGE: "校准数据变化",
    DUT_OR_WIRING_CHANGE: "被测器件或接线变化",
}


def _utc_now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _require_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ResumeContractError(f"{label} 必须是布尔值")
    return value


def _append_reason(reasons: list[str], code: str) -> None:
    if code and code not in reasons:
        reasons.append(code)


@dataclass(frozen=True)
class ExplicitContinueRequest:
    """S3.2 显式继续安全门输入；所有确认项默认 False（缺省失败关闭）。

    只供用户在界面明确点击「继续测量」后由 UI/组合根构造并传给安全门；
    只读加载、发现或浏览流程不得用 ``explicit_user_continue=True`` 调用本门。
    """

    stage_task_id: str
    explicit_user_continue: bool = False
    instrument_connection_verified: bool = False
    wiring_confirmed: bool = False
    power_confirmed: bool = False
    configuration_confirmed: bool = False
    calibration_confirmed: bool = False
    communication_recovered: bool = False
    protection_cause_cleared: bool = False
    device_actual_safety_confirmed: bool = False
    # S3.2 补充的现场确认（S1.1 9 布尔之外的 DUT 适用性与原数据适用性确认）：
    dut_confirmed: bool = False
    original_data_applicable: bool = False
    # 配置变化分支：None / "restore_frozen" / "new_task"
    config_action: str | None = None
    # 调用方现场观测到的外部配置变化信号（容器快照交叉校验之外的补充信号）
    config_mismatch_observed: bool = False
    # 外部校准来源文件已修改/移动/删除的信号（仅作审计记录；恢复始终用任务副本原字节）
    calibration_source_changed: bool = False
    # config_action == "new_task" 时显式传入的 RestartResumeTaskRequest（可选）
    restart_request: RestartResumeTaskRequest | None = None
    # 线损路径 1 补齐后，操作者已明确确认路径 2 接线：允许在同一租约/尝试内衔接路径 2。
    # 默认 False 表示尚未确认路径 2 接线（跨路径接线确认不跨尝试/跨调用隐式继承）。
    path2_confirmed: bool = False

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        for name in _SAFETY_BOOL_FIELDS + (
            "dut_confirmed",
            "original_data_applicable",
            "config_mismatch_observed",
            "calibration_source_changed",
            "path2_confirmed",
        ):
            _require_bool(getattr(self, name), name)
        if self.config_action not in _CONFIG_ACTIONS:
            raise ResumeContractError(
                f"config_action 必须是 None、{CONFIG_ACTION_RESTORE_FROZEN!r} 或 "
                f"{CONFIG_ACTION_NEW_TASK!r}，收到 {self.config_action!r}"
            )
        if self.restart_request is not None and not isinstance(
            self.restart_request, RestartResumeTaskRequest
        ):
            raise ResumeContractError("restart_request 必须是 RestartResumeTaskRequest 或 None")

    def to_safety_check_request(self) -> ResumeSafetyCheckRequest:
        values = {name: getattr(self, name) for name in _SAFETY_BOOL_FIELDS}
        return ResumeSafetyCheckRequest(stage_task_id=self.stage_task_id, **values)


@dataclass(frozen=True)
class MatrixConditionResult:
    """七类矩阵中单类条件的可审计检查结果。"""

    category: str
    label: str
    applicable: bool
    passed: bool
    checks: tuple[str, ...]
    blocking_reasons: tuple[str, ...] = ()
    confirmations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.category not in MATRIX_CATEGORIES:
            raise ResumeContractError(f"未知矩阵类别: {self.category!r}")
        _require_bool(self.applicable, "applicable")
        _require_bool(self.passed, "passed")
        if self.passed and self.blocking_reasons:
            raise ResumeContractError("矩阵项通过时不得携带阻止原因")
        if not self.passed and not self.blocking_reasons:
            raise ResumeContractError("矩阵项未通过时必须给出阻止原因")

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "label": self.label,
            "applicable": self.applicable,
            "passed": self.passed,
            "checks": list(self.checks),
            "blocking_reasons": list(self.blocking_reasons),
            "confirmations": list(self.confirmations),
        }


@dataclass(frozen=True)
class ResumeSafetyGateReport:
    """一次显式继续安全门的可审计报告；不是续测授权凭证。"""

    stage_task_id: str
    passed: bool
    checked_at: str
    safety_check_id: str
    conditions: tuple[MatrixConditionResult, ...]
    operator_confirmations: tuple[tuple[str, bool], ...]
    blocking_reasons: tuple[str, ...]
    base_result: ResumeSafetyCheckResult
    config_action: str = CONFIG_ACTION_NONE
    protection_cleared: bool = False
    protection_triggered: bool = False

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        _require_bool(self.passed, "passed")
        if not self.safety_check_id or not self.safety_check_id.strip():
            raise ResumeContractError("safety_check_id 必须非空")
        if tuple(item.category for item in self.conditions) != MATRIX_CATEGORIES:
            raise ResumeContractError("安全门报告必须按固定顺序包含全部七类矩阵结果")
        if self.passed and self.blocking_reasons:
            raise ResumeContractError("安全门通过时不得携带阻止原因")
        if not self.passed and not self.blocking_reasons:
            raise ResumeContractError("安全门未通过时必须给出阻止原因")
        object.__setattr__(self, "operator_confirmations", tuple(self.operator_confirmations))

    def confirmations_dict(self) -> dict[str, bool]:
        return dict(self.operator_confirmations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_task_id": self.stage_task_id,
            "passed": self.passed,
            "checked_at": self.checked_at,
            "safety_check_id": self.safety_check_id,
            "conditions": [item.to_dict() for item in self.conditions],
            "operator_confirmations": dict(self.operator_confirmations),
            "blocking_reasons": list(self.blocking_reasons),
            "base_result": {
                "stage_task_id": self.base_result.stage_task_id,
                "passed": self.base_result.passed,
                "blocking_reasons": list(self.base_result.blocking_reasons),
                "checked_at": self.base_result.checked_at,
            },
            "config_action": self.config_action,
            "protection_cleared": self.protection_cleared,
            "protection_triggered": self.protection_triggered,
        }


class ResumeSafetyGateError(ResumeSafetyCheckError, ResumeManagementError):
    """安全门拒绝显式继续；保留存档，仪器调用为 0。"""

    def __init__(
        self,
        message: str,
        *,
        stage_task_id: str | None = None,
        reason_code: str = "safety_check_failed",
        blocking_reasons: tuple[str, ...] = (),
        report: ResumeSafetyGateReport | None = None,
        check_result: ResumeSafetyCheckResult | None = None,
    ) -> None:
        ResumeSafetyCheckError.__init__(self, message, stage_task_id=stage_task_id)
        self.reason_code = reason_code
        self.blocking_reasons = tuple(blocking_reasons)
        self.report = report
        self.check_result = check_result


class ResumeStartupFailureError(ResumeSafetyGateError):
    """安全启动阶段失败：未开测，已执行安全清理并在同一租约内收尾尝试。"""


@dataclass(frozen=True)
class ResumeSessionRequest:
    """传给会话工厂 ``session_factory`` 的只读装配输入（来自任务副本冻结正文）。"""

    stage_task_id: str
    run_id: str
    stage: str
    store: Any
    lease: Any
    config_body: bytes
    run_config: Mapping[str, Any]
    hardware_config: Mapping[str, Any]
    calibration_body: bytes | None
    config_sha256: str
    calibration_sha256: str | None
    resume_start: Any = None


@dataclass
class ResumeStartupContext:
    """安全启动完成、进入测量循环前构造的上下文（在同一租约内交给测量回调）。

    ``measurement_started`` 初始为 ``False``，只有在真正进入扫描测量时才由
    :meth:`mark_measurement_started`（或 UseCase 扫描端口首次 ``rf_output_on`` /
    ``measure_power_with_average``）置为 ``True`` 并发出一次 ``measurement_begin`` 探针。
    在此之前的装配/构造/预检异常属于「未开测」启动失败。
    """

    stage_task_id: str
    run_id: str
    stage: str
    lease: Any
    store: Any
    session: MeasurementSessionPort
    instrument: Any
    summary_before: Any
    grid: PlannedMeasurementGrid | None
    start: ResumeStartPosition
    attempt: Any
    recovery: RecoveryRecord
    config_document: FrozenDocument
    config_payload: Mapping[str, Any]
    run_config: Mapping[str, Any]
    hardware_config: Mapping[str, Any]
    calibration_document: FrozenDocument | None
    calibration_body: bytes | None
    calibration_sha256: str | None
    safety_check_request: ResumeSafetyCheckRequest
    report: ResumeSafetyGateReport
    options: ExplicitContinueRequest
    measurement_started: bool = False
    # 开测前预检解析出的校准输入 ``(loss_data, driver_mapping_input)``（若有）。
    calibration_inputs: Any = None
    # 路径 2 接线确认（仅本次显式继续有效）：布尔或 ``(path) -> bool`` 回调。
    path2_confirmed: bool = False
    path2_confirm_fn: Callable[[str], bool | None] | None = None
    power_ready_handoff: MainAmplifierPowerHandoff | None = None
    cancellation_token: Any = None
    use_case_observer: Callable[[Any], None] | None = None
    attempt_observer: Callable[[int], None] | None = None
    session_observer: Callable[[Any], None] | None = None
    port_observer: Callable[[Any], None] | None = None
    _on_measurement_begin: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    _measurement_begin_emitted: bool = field(default=False, init=False, repr=False, compare=False)

    def mark_measurement_started(self) -> None:
        """声明真正进入扫描测量循环（幂等，只发出一次 ``measurement_begin`` 探针）。"""
        if not getattr(self.lease, "held", False):
            raise ResumeOwnershipError("标记开测时测量租约已释放，拒绝继续")
        self.measurement_started = True
        if not self._measurement_begin_emitted:
            self._measurement_begin_emitted = True
            if self._on_measurement_begin is not None:
                self._on_measurement_begin()

    def mark_scan_started(self) -> None:
        """``mark_measurement_started`` 的等价别名。"""
        self.mark_measurement_started()


@dataclass(frozen=True)
class ResumePrepareContext:
    """上电前输入/校准预检上下文（持有同一租约、尚未连接或上电仪器时提供）。"""

    stage_task_id: str
    run_id: str
    stage: str
    lease: Any
    store: Any
    summary: Any
    grid: PlannedMeasurementGrid | None
    start: ResumeStartPosition
    config_document: FrozenDocument
    config_payload: Mapping[str, Any]
    run_config: Mapping[str, Any]
    hardware_config: Mapping[str, Any]
    calibration_document: FrozenDocument | None
    calibration_body: bytes | None
    calibration_sha256: str | None
    safety_check_request: ResumeSafetyCheckRequest
    report: ResumeSafetyGateReport
    options: ExplicitContinueRequest
    driver_enabled: bool
    settle_delay_s: float
    safe_start_power_dbm: float
    cancellation_token: Any = None
    use_case_observer: Callable[[Any], None] | None = None
    attempt_observer: Callable[[int], None] | None = None
    session_observer: Callable[[Any], None] | None = None
    port_observer: Callable[[Any], None] | None = None


class _UseCaseScanPort:
    """默认 UseCase 测量端口薄包装：首次真实 RF/扫描读数时同步开测事实，其余透传。"""

    def __init__(self, target: Any, on_scan_start: Callable[[], None]) -> None:
        self._target = target
        self._on_scan_start = on_scan_start

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._target, name)
        if name in ("set_frequency", "rf_output_on", "measure_power_with_average") and callable(attr):
            on_scan_start = self._on_scan_start

            def _wrapped(*args: Any, **kwargs: Any) -> Any:
                on_scan_start()
                return attr(*args, **kwargs)

            return _wrapped
        return attr


@dataclass(frozen=True)
class ExplicitContinueOutcome:
    """显式继续安全门的执行结果（继续原任务或按新配置另建任务）。"""

    stage_task_id: str
    action: str
    safety_check_id: str
    report: ResumeSafetyGateReport
    start_position: ResumeStartPosition | None = None
    attempt_id: int | None = None
    recovery: RecoveryRecord | None = None
    config_sha256: str = ""
    config_body: bytes = b""
    calibration_sha256: str | None = None
    calibration_body: bytes | None = None
    measurement_result: Any = None
    measurement_started: bool = False
    measurement_completed: bool = False
    new_task_detail: Any = None
    lease_used: Any = None
    calibration_inputs: Any = None
    # 若门在正常返回分支替回调收尾了仍打开的尝试，这里记录非伪造的收尾原因。
    attempt_close_kind: InterruptionKind | None = None
    cleanup_record: Any = None
    cleanup_error: BaseException | None = None
    # 正常返回时由库内摘要确认的交付状态（完成交付必须为 DELIVERED）。
    delivery_status: Any = None
    # 正常返回/异常时尝试是否已由真实收尾确认结束（不是伪造的手动停止）。
    attempt_end_confirmed: bool = False
    # 显式端口所有权来源：仅由安全门自身默认会话工厂创建的端口为 True；
    # 调用方借入/注入的会话端口必须为 False，绝不进入 worker 收管或协调器重试关闭。
    owns_measurement_port: bool = False

    @property
    def new_stage_task_id(self) -> str | None:
        detail = self.new_task_detail
        if detail is None:
            return None
        return detail.summary.stage_task_id

    @property
    def new_run_id(self) -> str | None:
        detail = self.new_task_detail
        if detail is None:
            return None
        return detail.summary.run_id


class _DefaultSafetyCheckPort(ResumeSafetyCheckPort):
    """默认 ``ResumeSafetyCheckPort`` 实现：委托 S1.1 纯函数检查判定。"""

    def __init__(self, *, clock: Callable[[], str] | None = None) -> None:
        self._clock = clock or _utc_now_text

    def check(self, request: ResumeSafetyCheckRequest) -> ResumeSafetyCheckResult:
        if not isinstance(request, ResumeSafetyCheckRequest):
            raise ResumeSafetyCheckError("安全检查输入必须是 ResumeSafetyCheckRequest")
        return evaluate_resume_safety_check(request, checked_at=self._clock())


class ResumeSafetyGate(ResumeSafetyCheckPort):
    """S3.2 显式继续安全门与安全启动顺序编排（应用层，经端口/注入接缝工作）。

    构造参数：
    - ``store``：目标容器共置续测库（``ResumeStorePort`` 协议）；
    - ``ownership``：会话所有权入口（``SessionOwnershipPort`` / ``ResumeSessionOwnership``，
      提供 ``session(run_id, store)`` 与 ``hold_session_guard``）；必须与
      ``run_repository`` 使用同一运行根目录以共享同一把会话锁；
    - ``safety_port``：S1.1 ``ResumeSafetyCheckPort`` 实现（默认纯函数判定实现）；
    - ``run_repository``：可选运行仓储端口（用于交叉核对容器配置/硬件快照）；
    - ``management_service`` / ``restart_service``：用于配置变化 ``new_task`` 分支在
      租约外执行 ``restart_task``（``ResumeManagementService``，不在安全门内恢复任何
      端口外继续旁路）；
    - ``session_factory``：仅在安全门与租约内重检通过后、于持有同一租约时被调用的
      仪器会话装配工厂 ``(ResumeSessionRequest) -> MeasurementSessionPort``；
    - ``reconnect_fn``：对不支持 ``reconnect()`` 的普通会话执行重连的注入回调；
    - ``grid``：目标阶段任务的冻结计划网格（用于租约内重检计算起点）；
    - ``measure``：默认测量循环回调 ``(ResumeStartupContext) -> Any``，在④登记
      尝试与恢复记录之后、仍在同一租约内调用。调用方也可在单次 ``explicit_continue``
      中传入 ``measure`` 或 ``use_case`` 覆盖。
    """

    def __init__(
        self,
        *,
        store: Any = None,
        store_for_run: Callable[[str], Any] | None = None,
        ownership: Any,
        safety_port: ResumeSafetyCheckPort | None = None,
        run_repository: Any = None,
        management_service: Any = None,
        restart_service: Any = None,
        session_factory: Callable[[ResumeSessionRequest], MeasurementSessionPort] | None = None,
        reconnect_fn: Callable[[MeasurementSessionPort], Any] | None = None,
        grid: PlannedMeasurementGrid | None = None,
        measure: Callable[[ResumeStartupContext], Any] | None = None,
        prepare_measure: Callable[[ResumePrepareContext], Callable[[ResumeStartupContext], Any] | None] | None = None,
        path2_confirm_fn: Callable[[str], bool | None] | None = None,
        clock: Callable[[], str] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        safe_start_power_dbm: float = DEFAULT_SAFE_START_POWER_DBM,
        stage_probe: Callable[[str, Any], None] | None = None,
        id_factory: Callable[[], str] | None = None,
        owns_created_session_port: bool = False,
    ) -> None:
        if store is None and store_for_run is None:
            raise ValueError("ResumeSafetyGate 必须注入 store 或 store_for_run(run_id)")
        if store is not None and not callable(getattr(store, "read_summary", None)):
            raise ValueError("store 必须提供 read_summary()")
        if store_for_run is not None and not callable(store_for_run):
            raise ValueError("store_for_run 必须是可调用对象或 None")
        if ownership is None or not callable(getattr(ownership, "session", None)):
            raise ValueError("ResumeSafetyGate 必须注入提供 session() 的 ownership")
        if safety_port is not None and not callable(getattr(safety_port, "check", None)):
            raise ValueError("safety_port 必须提供 check() 方法")
        for name, value in (
            ("session_factory", session_factory),
            ("reconnect_fn", reconnect_fn),
            ("measure", measure),
            ("prepare_measure", prepare_measure),
            ("path2_confirm_fn", path2_confirm_fn),
            ("clock", clock),
            ("sleep_fn", sleep_fn),
            ("stage_probe", stage_probe),
            ("id_factory", id_factory),
        ):
            if value is not None and not callable(value):
                raise ValueError(f"{name} 必须是可调用对象或 None")
        safe_power = float(safe_start_power_dbm)
        if not math.isfinite(safe_power):
            raise ValueError("safe_start_power_dbm 必须是有限数值")

        self.store = store
        self.store_for_run = store_for_run
        self.ownership = ownership
        self.safety_port: ResumeSafetyCheckPort = safety_port or _DefaultSafetyCheckPort(clock=clock)
        self.run_repository = run_repository
        self.management_service = management_service
        self.restart_service = restart_service if restart_service is not None else management_service
        self.session_factory = session_factory
        # 显式所有权来源：只有组合根用自身默认工厂创建的会话端口才归本次测量所有；
        # 调用方注入的 session_factory / session 一律按借入处理。
        self._owns_created_session_port = bool(owns_created_session_port)
        self.reconnect_fn = reconnect_fn
        self.grid = grid
        self.measure = measure
        self.prepare_measure = prepare_measure
        self.path2_confirm_fn = path2_confirm_fn
        self._clock = clock or _utc_now_text
        self._sleep_fn = sleep_fn or time.sleep
        self.safe_start_power_dbm = safe_power
        self._stage_probe = stage_probe
        self._id_factory = id_factory

    # -- ResumeSafetyCheckPort 契约：纯检查，不做租约/仪器动作 ------------------

    def check(self, request: ResumeSafetyCheckRequest) -> ResumeSafetyCheckResult:
        """实现 S1.1 ``ResumeSafetyCheckPort``；只做纯安全条件判定，不触碰仪器或写库。"""
        if not isinstance(request, ResumeSafetyCheckRequest):
            raise ResumeSafetyCheckError("request 必须是 ResumeSafetyCheckRequest")
        return self.safety_port.check(request)

    # -- 公开显式继续入口 -------------------------------------------------------

    def explicit_continue(
        self,
        request: ExplicitContinueRequest | ResumeSafetyCheckRequest,
        *,
        dut_confirmed: bool | None = None,
        original_data_applicable: bool | None = None,
        config_action: str | None = None,
        config_mismatch_observed: bool | None = None,
        calibration_source_changed: bool | None = None,
        restart_request: RestartResumeTaskRequest | None = None,
        grid: PlannedMeasurementGrid | None = None,
        session: MeasurementSessionPort | None = None,
        session_factory: Callable[[ResumeSessionRequest], MeasurementSessionPort] | None = None,
        measure: Callable[[ResumeStartupContext], Any] | None = None,
        prepare_measure: Callable[[ResumePrepareContext], Callable[[ResumeStartupContext], Any] | None] | None = None,
        use_case: Any = None,
        resume_start: ResumeStartPosition | None = None,
        safe_start_power_dbm: float | None = None,
        settle_delay_s: float | None = None,
        lease: Any = None,
        path2_confirmed: bool | None = None,
        path2_confirm_fn: Callable[[str], bool | None] | None = None,
        cancellation_token: Any = None,
        use_case_observer: Callable[[Any], None] | None = None,
        attempt_observer: Callable[[int], None] | None = None,
        session_observer: Callable[[Any], None] | None = None,
        port_observer: Callable[[Any], None] | None = None,
        ownership_observer: Callable[[bool], None] | None = None,
    ) -> ExplicitContinueOutcome:
        """用户显式点击「继续测量」后的唯一完整续测入口。

        默认自行通过 ``ownership.session(run_id, store)`` 获取唯一一个会话租约并在
        其中完成全部阶段；若调用方显式传入 ``lease``，则委托 ``continue_with_lease``
        且不进入/退出该租约（用于锁外预检旁路负例与自有租约宿主衔接）。
        """
        opts = self._coerce_options(
            request,
            dut_confirmed=dut_confirmed,
            original_data_applicable=original_data_applicable,
            config_action=config_action,
            config_mismatch_observed=config_mismatch_observed,
            calibration_source_changed=calibration_source_changed,
            restart_request=restart_request,
        )
        if path2_confirmed is not None:
            opts = replace(opts, path2_confirmed=_require_bool(path2_confirmed, "path2_confirmed"))
        resolved_prepare = (
            prepare_measure
            if prepare_measure is not None
            else (None if (measure is not None or use_case is not None) else self.prepare_measure)
        )
        resolved_path2_fn = path2_confirm_fn if path2_confirm_fn is not None else self.path2_confirm_fn
        run_id, _stage = parse_stage_task_id(opts.stage_task_id)
        target_grid = self._resolve_grid(opts.stage_task_id, grid)

        if lease is not None:
            return self.continue_with_lease(
                lease,
                opts,
                grid=target_grid,
                session=session,
                session_factory=session_factory,
                measure=measure,
                prepare_measure=resolved_prepare,
                use_case=use_case,
                resume_start=resume_start,
                safe_start_power_dbm=safe_start_power_dbm,
                settle_delay_s=settle_delay_s,
                path2_confirm_fn=resolved_path2_fn,
                cancellation_token=cancellation_token,
                use_case_observer=use_case_observer,
                attempt_observer=attempt_observer,
                session_observer=session_observer,
                port_observer=port_observer,
                ownership_observer=ownership_observer,
            )

        # 配置变化分支 (b)：另建新 run_id / 新阶段任务必须在进入旧租约前执行（非重入守卫）。
        if opts.config_action == CONFIG_ACTION_NEW_TASK:
            return self._execute_new_task_branch(opts)

        run_store = self._store_for_run(run_id)
        with self.ownership.session(run_id, run_store) as active_lease:
            return self._continue_held(
                active_lease,
                opts,
                grid=target_grid,
                session=session,
                session_factory=session_factory,
                measure=measure,
                prepare_measure=resolved_prepare,
                use_case=use_case,
                resume_start=resume_start,
                safe_start_power_dbm=safe_start_power_dbm,
                settle_delay_s=settle_delay_s,
                path2_confirm_fn=resolved_path2_fn,
                cancellation_token=cancellation_token,
                use_case_observer=use_case_observer,
                attempt_observer=attempt_observer,
                session_observer=session_observer,
                port_observer=port_observer,
                ownership_observer=ownership_observer,
            )

    def continue_with_lease(
        self,
        lease: Any,
        request: ExplicitContinueRequest | ResumeSafetyCheckRequest,
        *,
        dut_confirmed: bool | None = None,
        original_data_applicable: bool | None = None,
        config_action: str | None = None,
        config_mismatch_observed: bool | None = None,
        calibration_source_changed: bool | None = None,
        restart_request: RestartResumeTaskRequest | None = None,
        grid: PlannedMeasurementGrid | None = None,
        session: MeasurementSessionPort | None = None,
        session_factory: Callable[[ResumeSessionRequest], MeasurementSessionPort] | None = None,
        measure: Callable[[ResumeStartupContext], Any] | None = None,
        prepare_measure: Callable[[ResumePrepareContext], Callable[[ResumeStartupContext], Any] | None] | None = None,
        use_case: Any = None,
        resume_start: ResumeStartPosition | None = None,
        safe_start_power_dbm: float | None = None,
        settle_delay_s: float | None = None,
        path2_confirmed: bool | None = None,
        path2_confirm_fn: Callable[[str], bool | None] | None = None,
        cancellation_token: Any = None,
        use_case_observer: Callable[[Any], None] | None = None,
        attempt_observer: Callable[[int], None] | None = None,
        session_observer: Callable[[Any], None] | None = None,
        port_observer: Callable[[Any], None] | None = None,
        ownership_observer: Callable[[bool], None] | None = None,
    ) -> ExplicitContinueOutcome:
        """在调用方已持有的同一 ``ResumeSessionLease`` 内执行显式继续安全门与开测。

        本方法绝不调用 ``lease.__enter__`` / ``lease.__exit__``，也不释放或重取租约；
        传入 ``None``、已退出租约、伪造租约或另一 ``run_id`` 的租约一律拒绝且仪器为 0。
        """
        opts = self._coerce_options(
            request,
            dut_confirmed=dut_confirmed,
            original_data_applicable=original_data_applicable,
            config_action=config_action,
            config_mismatch_observed=config_mismatch_observed,
            calibration_source_changed=calibration_source_changed,
            restart_request=restart_request,
        )
        if path2_confirmed is not None:
            opts = replace(opts, path2_confirmed=_require_bool(path2_confirmed, "path2_confirmed"))
        resolved_prepare = (
            prepare_measure
            if prepare_measure is not None
            else (None if (measure is not None or use_case is not None) else self.prepare_measure)
        )
        resolved_path2_fn = path2_confirm_fn if path2_confirm_fn is not None else self.path2_confirm_fn
        target_grid = self._resolve_grid(opts.stage_task_id, grid)
        return self._continue_held(
            lease,
            opts,
            grid=target_grid,
            session=session,
            session_factory=session_factory,
            measure=measure,
            prepare_measure=resolved_prepare,
            use_case=use_case,
            resume_start=resume_start,
            safe_start_power_dbm=safe_start_power_dbm,
            settle_delay_s=settle_delay_s,
            path2_confirm_fn=resolved_path2_fn,
            cancellation_token=cancellation_token,
            use_case_observer=use_case_observer,
            attempt_observer=attempt_observer,
            session_observer=session_observer,
            port_observer=port_observer,
            ownership_observer=ownership_observer,
        )

    def restart_with_new_config(
        self,
        restart_request: RestartResumeTaskRequest,
        *,
        request: ExplicitContinueRequest | ResumeSafetyCheckRequest | None = None,
    ) -> Any:
        """配置变化分支 (b) 的租约外入口：经 ``restart_task`` 建新容器与新阶段任务。

        必须在未持有任何会话租约的上下文中调用；绝不启动旧任务测量或触碰仪器。
        """
        if not isinstance(restart_request, RestartResumeTaskRequest):
            raise ResumeSafetyGateError(
                "restart_with_new_config 必须接收 RestartResumeTaskRequest",
                reason_code="restart_request_invalid",
            )
        service = self.restart_service
        if service is None or not callable(getattr(service, "restart_task", None)):
            raise ResumeSafetyGateError(
                "配置变化另建新任务需要注入 management_service/restart_service.restart_task",
                stage_task_id=restart_request.original_stage_task_id,
                reason_code="restart_dependency_unavailable",
            )
        if request is not None:
            opts = self._coerce_options(request)
            if not opts.explicit_user_continue:
                raise ResumeSafetyGateError(
                    "按新配置另建任务也必须来自用户明确操作（explicit_user_continue=True）",
                    stage_task_id=restart_request.original_stage_task_id,
                    reason_code="explicit_continue_required",
                    blocking_reasons=("explicit_continue_required",),
                )
        try:
            return service.restart_task(restart_request)
        except ResumeManagementError:
            raise
        except (ValueError, RuntimeError, OSError) as error:
            raise ResumeSafetyGateError(
                f"按新配置另建任务被拒绝: {error}",
                stage_task_id=restart_request.original_stage_task_id,
                reason_code=str(getattr(error, "reason_code", None) or "restart_task_failed"),
            ) from error

    # -- 七类矩阵核对（纯函数式，不触碰仪器/写库） ------------------------------

    def evaluate_matrix(
        self,
        request: ExplicitContinueRequest | ResumeSafetyCheckRequest,
        *,
        summary: Any,
        config_document: FrozenDocument,
        calibration_document: FrozenDocument | None = None,
        calibration_ref_sha256: str | None = None,
        calibration_ref_size: int | None = None,
        container_mismatch: bool = False,
        checked_at: str | None = None,
        safety_check_id: str | None = None,
        resume_detail: Any = None,
    ) -> ResumeSafetyGateReport:
        """按七类 Spec 矩阵逐项核对条件并返回可审计报告（不触碰仪器、不写库）。"""
        opts = self._coerce_options(request)
        check_req = opts.to_safety_check_request()
        now_text = checked_at or self._clock()
        check_result = self.safety_port.check(check_req)
        base_passed = bool(check_result.passed)
        base_reasons = tuple(check_result.blocking_reasons)
        check_id = safety_check_id or self._new_safety_check_id(opts.stage_task_id, now_text)

        confirmation_names = _SAFETY_BOOL_FIELDS + ("dut_confirmed", "original_data_applicable")
        confirmations = tuple((name, bool(getattr(opts, name))) for name in confirmation_names)

        sid = opts.stage_task_id
        interruption = getattr(summary, "last_interruption", None)
        interruption_kind = getattr(interruption, "kind", None) if interruption is not None else None
        time_known = getattr(interruption, "time_known", True) if interruption is not None else True
        reason_known = getattr(interruption, "reason_known", True) if interruption is not None else True
        protection = getattr(summary, "protection", None)
        resume_state = getattr(summary, "resume_state", None)
        # 保护状态一律由持久事实解析：保护行缺失/写失败/触发后未持久化/状态矛盾
        # 时判为未知并 fail-closed，绝不把缺失的保护行当作未触发或已清除。
        _run_id_for_stage, resolution_stage = parse_stage_task_id(opts.stage_task_id)
        protection_resolution = resolve_protection_state(
            protection,
            stage=resolution_stage,
            resume_state=resume_state,
            rounds=getattr(resume_detail, "rounds", ()) if resume_detail is not None else (),
            attempts=getattr(resume_detail, "attempts", ()) if resume_detail is not None else (),
            last_interruption=getattr(summary, "last_interruption", None),
        )
        protection_triggered = bool(
            protection is not None and protection.triggered
        ) or bool(protection_resolution.evidence)
        protection_active = bool(protection_resolution.status == PROTECTION_STATE_ACTIVE)
        protection_blocks = bool(protection_resolution.blocks_resume)
        protection_cleared = bool(protection_resolution.cleared)

        cfg_sha = hashlib.sha256(config_document.body).hexdigest()
        summary_cfg_sha = getattr(summary, "frozen_config_sha256", None)
        expected_cfg_sha = summary_cfg_sha or cfg_sha
        cfg_copy_ok = cfg_sha == expected_cfg_sha
        config_changed = bool(opts.config_mismatch_observed or container_mismatch)

        summary_cal_sha = getattr(summary, "frozen_calibration_sha256", None)
        calibration_expected = (
            summary_cal_sha is not None
            or calibration_document is not None
            or calibration_ref_sha256 is not None
        )
        cal_reasons: list[str] = []
        if calibration_expected:
            if calibration_document is None:
                cal_copy_ok = False
                cal_reasons.append("frozen_calibration_missing")
            else:
                cal_sha = hashlib.sha256(calibration_document.body).hexdigest()
                ref_ok = calibration_ref_sha256 is None or cal_sha == calibration_ref_sha256
                size_ok = calibration_ref_size is None or len(calibration_document.body) == calibration_ref_size
                summary_ok = summary_cal_sha is None or cal_sha == summary_cal_sha
                cal_copy_ok = bool(ref_ok and size_ok and summary_ok)
                if not cal_copy_ok:
                    cal_reasons.append("frozen_calibration_digest_mismatch")
        else:
            cal_copy_ok = True

        # -- 1. 手动停止或正常退出 -------------------------------------------
        row1_applicable = interruption_kind in (InterruptionKind.MANUAL_STOP, InterruptionKind.NORMAL_EXIT)
        row1_reasons: list[str] = []
        if not opts.instrument_connection_verified:
            _append_reason(row1_reasons, "instrument_connection_unverified")
        if not opts.wiring_confirmed:
            _append_reason(row1_reasons, "wiring_unconfirmed")
        if not opts.power_confirmed:
            _append_reason(row1_reasons, "power_unconfirmed")
        if not opts.configuration_confirmed or not cfg_copy_ok:
            _append_reason(row1_reasons, "configuration_unconfirmed" if not opts.configuration_confirmed else "frozen_config_mismatch")
        if not opts.calibration_confirmed or not cal_copy_ok:
            _append_reason(row1_reasons, "calibration_unconfirmed" if not opts.calibration_confirmed else cal_reasons[0])
        row1 = self._condition(
            MANUAL_OR_NORMAL_EXIT,
            row1_applicable,
            ("instrument_connection", "wiring", "power_supply", "configuration", "calibration", "reconnect_after_exit"),
            row1_reasons,
            ("instrument_connection_verified", "wiring_confirmed", "power_confirmed", "configuration_confirmed", "calibration_confirmed"),
        )

        # -- 2. 仪器通信异常 --------------------------------------------------
        row2_applicable = interruption_kind is InterruptionKind.COMMUNICATION_ERROR
        row2_reasons: list[str] = []
        if not opts.communication_recovered:
            _append_reason(row2_reasons, "communication_not_recovered")
        if not opts.instrument_connection_verified:
            _append_reason(row2_reasons, "instrument_connection_unverified")
        row2 = self._condition(
            INSTRUMENT_COMMUNICATION,
            row2_applicable,
            ("communication_restored", "instrument_reinitialization_before_resume"),
            row2_reasons,
            ("communication_recovered", "instrument_connection_verified"),
        )

        # -- 3. 软件崩溃或电脑断电 --------------------------------------------
        row3_applicable = (
            interruption_kind in (InterruptionKind.ABNORMAL_EXIT, InterruptionKind.WRITE_FAILURE)
            or not bool(time_known)
            or not bool(reason_known)
            or resume_state is ResumeLifecycleState.INTERRUPTED
        )
        row3_reasons: list[str] = []
        if not opts.device_actual_safety_confirmed:
            _append_reason(row3_reasons, "device_safety_unconfirmed")
        if not opts.power_confirmed:
            _append_reason(row3_reasons, "power_unconfirmed")
        if not opts.instrument_connection_verified:
            _append_reason(row3_reasons, "instrument_connection_unverified")
        row3 = self._condition(
            CRASH_OR_POWER_LOSS,
            row3_applicable,
            ("device_actual_safety_confirmed_not_assumed", "power_state_confirmed", "instrument_reconnect"),
            row3_reasons,
            ("device_actual_safety_confirmed", "power_confirmed", "instrument_connection_verified"),
        )

        # -- 4. 功率保护触发 --------------------------------------------------
        row4_applicable = (
            protection_triggered
            or resume_state is ResumeLifecycleState.PROTECTION_BLOCKED
            or protection_resolution.blocks_resume
        )
        row4_reasons: list[str] = []
        if protection_resolution.status == PROTECTION_STATE_UNKNOWN:
            for reason in protection_resolution.reasons:
                _append_reason(row4_reasons, reason)
            _append_reason(row4_reasons, "protection_state_unknown")
        if protection_blocks or protection_active:
            _append_reason(row4_reasons, "protection_active")
        if protection is not None and protection.triggered and not protection.operator_cleared:
            _append_reason(row4_reasons, "protection_not_cleared_by_operator")
        if not opts.protection_cause_cleared:
            _append_reason(row4_reasons, "protection_cause_not_cleared")
        row4 = self._condition(
            POWER_PROTECTION,
            row4_applicable,
            ("protection_cause_cleared", "operator_protection_cleared", "protection_rescan_from_trigger_frequency_first_power"),
            row4_reasons,
            ("protection_cause_cleared", "device_actual_safety_confirmed"),
        )

        # -- 5. 测量配置变化 --------------------------------------------------
        row5_applicable = config_changed or opts.config_action is not None
        row5_reasons: list[str] = []
        if not cfg_copy_ok:
            _append_reason(row5_reasons, "frozen_config_mismatch")
        if not opts.configuration_confirmed:
            _append_reason(row5_reasons, "configuration_unconfirmed")
        if config_changed and opts.config_action is None:
            _append_reason(row5_reasons, "configuration_change_branch_required")
        row5 = self._condition(
            CONFIGURATION_CHANGE,
            row5_applicable,
            ("frozen_config_sha256", "container_config_snapshot_crosscheck", "config_branch_selection"),
            row5_reasons,
            ("configuration_confirmed",),
        )
        report_action = CONFIG_ACTION_NONE
        if opts.config_action == CONFIG_ACTION_RESTORE_FROZEN:
            report_action = CONFIG_ACTION_RESTORE_FROZEN
        elif opts.config_action == CONFIG_ACTION_NEW_TASK and not row5_reasons:
            report_action = CONFIG_ACTION_NEW_TASK

        # -- 6. 校准数据变化 --------------------------------------------------
        row6_reasons: list[str] = list(cal_reasons)
        if not opts.calibration_confirmed:
            _append_reason(row6_reasons, "calibration_unconfirmed")
        row6_applicable = bool(opts.calibration_source_changed) or calibration_expected
        row6 = self._condition(
            CALIBRATION_CHANGE,
            row6_applicable,
            ("task_copy_calibration_sha256", "task_copy_body_authority_not_source_path"),
            row6_reasons,
            ("calibration_confirmed",),
        )

        # -- 7. 被测器件或接线变化 --------------------------------------------
        row7_reasons: list[str] = []
        if not opts.wiring_confirmed:
            _append_reason(row7_reasons, "wiring_unconfirmed")
        if not opts.dut_confirmed:
            _append_reason(row7_reasons, "dut_unconfirmed")
        if not opts.original_data_applicable:
            _append_reason(row7_reasons, "original_data_applicability_unconfirmed")
        row7 = self._condition(
            DUT_OR_WIRING_CHANGE,
            True,
            ("wiring_confirmation", "dut_confirmation", "original_data_applicability"),
            row7_reasons,
            ("wiring_confirmed", "dut_confirmed", "original_data_applicable"),
        )

        conditions = (row1, row2, row3, row4, row5, row6, row7)
        merged_reasons: list[str] = list(base_reasons)
        for item in conditions:
            for reason in item.blocking_reasons:
                _append_reason(merged_reasons, reason)
        passed = base_passed and all(item.passed for item in conditions)
        if not passed and not merged_reasons:
            merged_reasons.append("safety_check_failed")

        return ResumeSafetyGateReport(
            stage_task_id=sid,
            passed=passed,
            checked_at=now_text,
            safety_check_id=check_id,
            conditions=conditions,
            operator_confirmations=confirmations,
            blocking_reasons=tuple(merged_reasons),
            base_result=check_result,
            config_action=report_action,
            protection_cleared=protection_cleared,
            protection_triggered=protection_triggered,
        )

    # -- 内部实现 --------------------------------------------------------------

    @staticmethod
    def _condition(
        category: str,
        applicable: bool,
        checks: tuple[str, ...],
        reasons: list[str],
        confirmations: tuple[str, ...],
    ) -> MatrixConditionResult:
        unique: list[str] = []
        for item in reasons:
            _append_reason(unique, item)
        return MatrixConditionResult(
            category=category,
            label=_MATRIX_TITLES[category],
            applicable=bool(applicable),
            passed=not unique,
            checks=checks,
            blocking_reasons=tuple(unique),
            confirmations=confirmations,
        )

    def _coerce_options(
        self,
        request: ExplicitContinueRequest | ResumeSafetyCheckRequest,
        *,
        dut_confirmed: bool | None = None,
        original_data_applicable: bool | None = None,
        config_action: str | None = None,
        config_mismatch_observed: bool | None = None,
        calibration_source_changed: bool | None = None,
        restart_request: RestartResumeTaskRequest | None = None,
    ) -> ExplicitContinueRequest:
        if isinstance(request, ExplicitContinueRequest):
            opts = request
        elif isinstance(request, ResumeSafetyCheckRequest):
            values = {name: getattr(request, name) for name in _SAFETY_BOOL_FIELDS}
            opts = ExplicitContinueRequest(stage_task_id=request.stage_task_id, **values)
        else:
            raise ResumeSafetyGateError(
                "显式继续必须提供 ExplicitContinueRequest 或 ResumeSafetyCheckRequest，拒绝消费缓存的通过结果",
                reason_code="explicit_continue_required",
                blocking_reasons=("explicit_continue_required",),
            )
        overrides: dict[str, Any] = {}
        if dut_confirmed is not None:
            overrides["dut_confirmed"] = dut_confirmed
        if original_data_applicable is not None:
            overrides["original_data_applicable"] = original_data_applicable
        if config_action is not None:
            overrides["config_action"] = config_action
        if config_mismatch_observed is not None:
            overrides["config_mismatch_observed"] = config_mismatch_observed
        if calibration_source_changed is not None:
            overrides["calibration_source_changed"] = calibration_source_changed
        if restart_request is not None:
            overrides["restart_request"] = restart_request
        return replace(opts, **overrides) if overrides else opts

    def _resolve_grid(
        self, stage_task_id: str, grid: PlannedMeasurementGrid | None
    ) -> PlannedMeasurementGrid | None:
        resolved = grid if grid is not None else self.grid
        if resolved is not None:
            if not isinstance(resolved, PlannedMeasurementGrid):
                raise ResumeSafetyGateError(
                    "grid 必须是 PlannedMeasurementGrid",
                    stage_task_id=stage_task_id,
                    reason_code="grid_invalid",
                )
            if resolved.stage_task_id != stage_task_id:
                raise ResumeManagementError(
                    "传入的计划网格不属于目标阶段任务",
                    reason_code="stage_mismatch",
                )
        return resolved

    def _new_safety_check_id(self, stage_task_id: str, checked_at: str) -> str:
        if self._id_factory is not None:
            value = str(self._id_factory())
            if value.strip():
                return value
        run_id, stage = parse_stage_task_id(stage_task_id)
        return f"sg:{run_id}:{stage}:{checked_at}:{uuid4().hex}"

    def _execute_new_task_branch(self, opts: ExplicitContinueRequest) -> ExplicitContinueOutcome:
        sid = opts.stage_task_id
        if not opts.explicit_user_continue or not opts.configuration_confirmed:
            reasons = []
            if not opts.explicit_user_continue:
                reasons.append("explicit_continue_required")
            if not opts.configuration_confirmed:
                reasons.append("configuration_unconfirmed")
            raise ResumeSafetyGateError(
                "按新配置另建任务要求用户明确操作并确认配置（explicit_user_continue 与 configuration_confirmed）",
                stage_task_id=sid,
                reason_code="explicit_continue_required" if not opts.explicit_user_continue else "configuration_unconfirmed",
                blocking_reasons=tuple(reasons),
            )
        restart_request = opts.restart_request
        if restart_request is None:
            restart_request = self._build_restart_request(sid)
        if restart_request.original_stage_task_id != sid:
            raise ResumeManagementError(
                "restart_request 的原阶段任务与当前请求不一致",
                reason_code="stage_mismatch",
            )
        detail = self.restart_with_new_config(restart_request)
        now_text = self._clock()
        check_req = opts.to_safety_check_request()
        report = ResumeSafetyGateReport(
            stage_task_id=sid,
            passed=False,
            checked_at=now_text,
            safety_check_id=self._new_safety_check_id(sid, now_text),
            conditions=tuple(
                MatrixConditionResult(
                    category=category,
                    label=_MATRIX_TITLES[category],
                    applicable=category == CONFIGURATION_CHANGE,
                    passed=category == CONFIGURATION_CHANGE,
                    checks=("restart_task_outside_lease",) if category == CONFIGURATION_CHANGE else ("not_in_place_continuation",),
                    blocking_reasons=() if category == CONFIGURATION_CHANGE else ("routed_to_new_task_branch",),
                    confirmations=("configuration_confirmed",) if category == CONFIGURATION_CHANGE else (),
                )
                for category in MATRIX_CATEGORIES
            ),
            operator_confirmations=tuple(
                (name, bool(getattr(opts, name)))
                for name in _SAFETY_BOOL_FIELDS + ("dut_confirmed", "original_data_applicable")
            ),
            blocking_reasons=("routed_to_new_task_branch",),
            base_result=self.safety_port.check(check_req),
            config_action=CONFIG_ACTION_NEW_TASK,
        )
        return ExplicitContinueOutcome(
            stage_task_id=sid,
            action=CONFIG_ACTION_NEW_TASK,
            safety_check_id=report.safety_check_id,
            report=report,
            config_sha256=detail.summary.frozen_config_sha256,
            measurement_started=False,
            measurement_completed=False,
            new_task_detail=detail,
            lease_used=None,
        )

    def _build_restart_request(self, sid: str) -> RestartResumeTaskRequest:
        if self.run_repository is None:
            raise ResumeSafetyGateError(
                "自动构造 RestartResumeTaskRequest 需要注入 run_repository，或显式传入 restart_request",
                stage_task_id=sid,
                reason_code="restart_dependency_unavailable",
            )
        old_run_id, stage = parse_stage_task_id(sid)
        new_run_id = generate_run_id(datetime.now(timezone.utc))
        if new_run_id == old_run_id:
            raise ResumeSafetyGateError(
                "新 run_id 与原 run_id 冲突",
                stage_task_id=sid,
                reason_code="run_id_collision",
            )
        new_sid = f"{new_run_id}:{stage}"
        grid = self.grid
        if grid is None:
            raise ResumeSafetyGateError(
                "自动构造另建任务请求需要注入目标冻结计划网格 grid 或显式 restart_request",
                stage_task_id=sid,
                reason_code="resume_start_required",
            )
        new_grid = replace(grid, stage_task_id=new_sid)
        identity = StageTaskIdentity.create(new_run_id, stage)
        old_config_doc = self._store_for_run(old_run_id).read_frozen_document(
            sid, FrozenDocumentKind.CONFIG
        )
        seed_doc = FrozenDocument(
            stage_task_id=new_sid,
            kind=FrozenDocumentKind.CONFIG,
            schema_version=old_config_doc.schema_version,
            body=old_config_doc.body,
        )
        create_req = CreateResumeTaskRequest(
            identity=identity,
            grid=new_grid,
            created_at=self._clock(),
            frozen_documents=(seed_doc,),
        )
        return RestartResumeTaskRequest(original_stage_task_id=sid, replacement=create_req)

    def _require_live_lease(self, lease: Any, run_id: str) -> None:
        """锁外预检旁路防线：只承认当前线程持有的同一有效 ``ResumeSessionLease``。"""
        if lease is None:
            raise ResumeOwnershipError("显式继续必须传入当前活跃 ResumeSessionLease，禁止锁外预检旁路")
        if getattr(lease, "held", False) is not True:
            raise ResumeOwnershipError("ResumeSessionLease 未持有会话锁（已退出或未进入），拒绝继续")
        token = getattr(lease, "_lease_token", None)
        if (
            not _token_has_valid_provenance(token)
            or token.active is not True
            or token.lease_ref is not lease
            or token.owner_thread_id != threading.get_ident()
        ):
            raise ResumeOwnershipError("ResumeSessionLease 凭证无效或不属于当前持有线程")
        if not bool(token.held_check()):
            raise ResumeOwnershipError("当前线程未实际持有该测量租约的 OS 会话锁")
        if getattr(lease, "store", None) is not token.store:
            raise ResumeOwnershipError("ResumeSessionLease 的 store 与凭证绑定 store 不一致")
        lease_run_id = getattr(lease, "run_id", None)
        token_run_id = getattr(token, "run_id", None)
        if lease_run_id != run_id or token_run_id != run_id:
            raise ResumeManagementError(
                "传入的 ResumeSessionLease 属于另一运行容器，拒绝跨容器续测",
                reason_code="stage_mismatch",
            )
        lease_store = getattr(lease, "store", None)
        if lease_store is None:
            raise ResumeOwnershipError("ResumeSessionLease 未绑定有效的 store")
        if not callable(getattr(lease, "start_attempt", None)):
            raise ResumeOwnershipError("对象不是有效的 ResumeSessionLease")

    def _emit_probe(self, stage_name: str, lease: Any, sid: str, extra: Mapping[str, Any] | None = None) -> None:
        if not getattr(lease, "held", False):
            raise ResumeOwnershipError(f"阶段 {stage_name} 探针检测到租约已释放，拒绝继续")
        if self._stage_probe is None:
            return
        token = getattr(lease, "_lease_token", None)
        info: dict[str, Any] = {
            "stage": stage_name,
            "stage_task_id": sid,
            "lease": lease,
            "held": getattr(lease, "held", False),
            "token": token,
            "guard": getattr(lease, "_guard_cm", None),
        }
        if extra:
            info.update(extra)
        self._stage_probe(stage_name, info)

    def _store_for_run(self, run_id: str) -> Any:
        target = self.store_for_run(run_id) if self.store_for_run is not None else self.store
        if target is None or not callable(getattr(target, "read_summary", None)):
            raise ResumeStoreError(
                f"运行容器 {run_id} 的续测库不可用",
                operation="store_for_run",
                reason_code="store_unavailable",
            )
        return target

    @staticmethod
    def _require_lease_still_held(lease: Any) -> None:
        _raise_if_active_cancel_requested()
        if getattr(lease, "held", False) is not True:
            raise ResumeOwnershipError("续测过程中租约被提前释放，拒绝继续")
        token = getattr(lease, "_lease_token", None)
        if (
            _token_has_valid_provenance(token)
            and (
                token.active is not True
                or token.lease_ref is not lease
                or not bool(token.held_check())
            )
        ):
            raise ResumeOwnershipError("续测过程中租约凭证已失效或 OS 会话锁已释放，拒绝继续")

    def _continue_held(
        self,
        lease: Any,
        opts: ExplicitContinueRequest,
        *,
        grid: PlannedMeasurementGrid | None,
        session: MeasurementSessionPort | None,
        session_factory: Callable[[ResumeSessionRequest], MeasurementSessionPort] | None,
        measure: Callable[[ResumeStartupContext], Any] | None,
        prepare_measure: Callable[[ResumePrepareContext], Callable[[ResumeStartupContext], Any] | None] | None = None,
        use_case: Any,
        resume_start: ResumeStartPosition | None,
        safe_start_power_dbm: float | None,
        settle_delay_s: float | None,
        path2_confirm_fn: Callable[[str], bool | None] | None = None,
        cancellation_token: Any = None,
        use_case_observer: Callable[[Any], None] | None = None,
        attempt_observer: Callable[[int], None] | None = None,
        session_observer: Callable[[Any], None] | None = None,
        port_observer: Callable[[Any], None] | None = None,
        ownership_observer: Callable[[bool], None] | None = None,
    ) -> ExplicitContinueOutcome:
        token_ref = None
        if cancellation_token is not None:
            token_ref = _ACTIVE_RESUME_CANCELLATION_TOKEN.set(cancellation_token)
        try:
            return self._continue_held_impl(
                lease,
                opts,
                grid=grid,
                session=session,
                session_factory=session_factory,
                measure=measure,
                prepare_measure=prepare_measure,
                use_case=use_case,
                resume_start=resume_start,
                safe_start_power_dbm=safe_start_power_dbm,
                settle_delay_s=settle_delay_s,
                path2_confirm_fn=path2_confirm_fn,
                cancellation_token=cancellation_token,
                use_case_observer=use_case_observer,
                attempt_observer=attempt_observer,
                session_observer=session_observer,
                port_observer=port_observer,
                ownership_observer=ownership_observer,
            )
        finally:
            if token_ref is not None:
                _ACTIVE_RESUME_CANCELLATION_TOKEN.reset(token_ref)

    def _continue_held_impl(
        self,
        lease: Any,
        opts: ExplicitContinueRequest,
        *,
        grid: PlannedMeasurementGrid | None,
        session: MeasurementSessionPort | None,
        session_factory: Callable[[ResumeSessionRequest], MeasurementSessionPort] | None,
        measure: Callable[[ResumeStartupContext], Any] | None,
        prepare_measure: Callable[[ResumePrepareContext], Callable[[ResumeStartupContext], Any] | None] | None = None,
        use_case: Any,
        resume_start: ResumeStartPosition | None,
        safe_start_power_dbm: float | None,
        settle_delay_s: float | None,
        path2_confirm_fn: Callable[[str], bool | None] | None = None,
        cancellation_token: Any = None,
        use_case_observer: Callable[[Any], None] | None = None,
        attempt_observer: Callable[[int], None] | None = None,
        session_observer: Callable[[Any], None] | None = None,
        port_observer: Callable[[Any], None] | None = None,
        ownership_observer: Callable[[bool], None] | None = None,
    ) -> ExplicitContinueOutcome:
        sid = opts.stage_task_id
        run_id, stage = parse_stage_task_id(sid)
        self._require_live_lease(lease, run_id)

        if opts.config_action == CONFIG_ACTION_NEW_TASK:
            raise ResumeSafetyGateError(
                "按新配置另建任务不得在原任务的持有租约内直接继续，请在进入租约前通过 restart_task 另建任务",
                stage_task_id=sid,
                reason_code="configuration_change_requires_new_task",
                blocking_reasons=("configuration_change_requires_new_task",),
            )

        target_measure = measure if measure is not None else self.measure
        if target_measure is None and use_case is None and prepare_measure is None:
            raise ValueError("显式继续必须提供 measure 回调或 use_case 以在同一租约内启动测量循环")

        target_store = lease.store
        self._emit_probe("safety_check_begin", lease, sid)
        try:
            summary = target_store.read_summary(sid)
            detail = target_store.load_task(sid)
        except ResumeOwnershipError:
            raise
        except ResumeStoreError as error:
            # 损坏/不可读断点不得交给后续起点推导静默回退；在请求端口前失败关闭。
            raise ResumeSafetyGateError(
                f"续测安全检查读取存档失败，已保留存档并拒绝继续: {error}",
                stage_task_id=sid,
                reason_code="resume_store_unreadable",
                blocking_reasons=("resume_store_unreadable",),
            ) from error
        except (
            ResumeContractError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            OverflowError,
        ) as error:
            # 存储反序列化/构造 domain 对象时的契约或输入异常同样在端口创建前 fail-closed。
            raise ResumeSafetyGateError(
                "续测安全检查读取存档时反序列化/契约校验失败，已保留存档并拒绝继续: "
                f"{type(error).__name__}: {error}",
                stage_task_id=sid,
                reason_code="resume_store_unreadable",
                blocking_reasons=("resume_store_unreadable",),
            ) from error
        self._require_lease_still_held(lease)

        try:
            config_doc = target_store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
        except ResumeOwnershipError:
            raise
        except ResumeStoreError as error:
            raise ResumeSafetyGateError(
                f"冻结配置正文不可用，拒绝继续并保留存档: {error}",
                stage_task_id=sid,
                reason_code="safety_check_failed",
                blocking_reasons=("frozen_config_missing",),
            ) from error
        except (
            ResumeContractError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            OverflowError,
        ) as error:
            raise ResumeSafetyGateError(
                "冻结配置正文读取时契约/输入校验失败，拒绝继续并保留存档: "
                f"{type(error).__name__}: {error}",
                stage_task_id=sid,
                reason_code="resume_store_unreadable",
                blocking_reasons=("resume_store_unreadable",),
            ) from error
        self._decode_config_payload(config_doc)

        cal_ref = next(
            (ref for ref in detail.frozen_documents if ref.kind is FrozenDocumentKind.CALIBRATION),
            None,
        )
        summary_cal_sha = summary.frozen_calibration_sha256
        cal_doc: FrozenDocument | None = None
        if cal_ref is not None or summary_cal_sha is not None:
            try:
                cal_doc = target_store.read_frozen_document(sid, FrozenDocumentKind.CALIBRATION)
            except ResumeOwnershipError:
                raise
            except (
                ResumeStoreError,
                ResumeContractError,
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                AttributeError,
                OverflowError,
            ):
                cal_doc = None

        container_mismatch, _mismatch_reason = self._check_container_config_snapshot(
            run_id, config_doc
        )
        report = self.evaluate_matrix(
            opts,
            summary=summary,
            config_document=config_doc,
            calibration_document=cal_doc,
            calibration_ref_sha256=cal_ref.sha256 if cal_ref is not None else None,
            calibration_ref_size=cal_ref.byte_size if cal_ref is not None else None,
            container_mismatch=container_mismatch,
            resume_detail=detail,
        )
        self._require_lease_still_held(lease)
        self._emit_probe("safety_check", lease, sid, {"passed": report.passed, "report": report})

        if not report.passed:
            raise ResumeSafetyGateError(
                f"续测前安全检查未通过，已保留存档并关闭继续: {', '.join(report.blocking_reasons)}",
                stage_task_id=sid,
                reason_code="safety_check_failed",
                blocking_reasons=report.blocking_reasons,
                report=report,
                check_result=report.base_result,
            )

        # ② 租约内状态重检与授权起点（S1.4b 助手，内部再次校验凭证、held、run_id、安全门与状态机）。
        # 绝不直接采信锁外传入的 resume_start（N4）：只在当前租约内按最新持久事实与服务
        # 真实扫描计划推导起点，保证 RecoveryRecord.start_position 与实际首测点一致。
        aligned_start = (
            self._compute_service_aligned_start(sid, stage, target_store, summary, grid)
            if grid is not None
            else None
        )
        check_req = opts.to_safety_check_request()
        try:
            start = resume_in_active_lease(
                lease,
                check_req,
                resume_start=aligned_start,
                grid=grid,
                clock=self._clock,
                resume_detail=detail,
            )
        except ResumeOwnershipError:
            raise
        except ResumeManagementError as error:
            raise ResumeSafetyGateError(
                f"租约内状态重检未通过，已保留存档: {error}",
                stage_task_id=sid,
                reason_code=getattr(error, "reason_code", None) or "safety_check_failed",
                blocking_reasons=tuple(getattr(error, "blocking_reasons", ()) or ()) or (str(getattr(error, "reason_code", "safety_check_failed")),),
                report=report,
            ) from error
        except ResumeStoreError as error:
            raise ResumeSafetyGateError(
                f"租约内状态重检读取存档失败，已保留存档并拒绝继续: {error}",
                stage_task_id=sid,
                reason_code="resume_store_unreadable",
                blocking_reasons=("resume_store_unreadable",),
                report=report,
            ) from error
        except (
            ResumeContractError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            OverflowError,
        ) as error:
            raise ResumeSafetyGateError(
                "租约内状态重检起点/存档契约校验失败，已保留存档并拒绝继续: "
                f"{type(error).__name__}: {error}",
                stage_task_id=sid,
                reason_code="resume_start_state_invalid",
                blocking_reasons=("resume_start_state_invalid",),
                report=report,
            ) from error
        self._require_lease_still_held(lease)
        self._emit_probe("lease_recheck", lease, sid, {"start": start})

        protection = summary.protection
        if protection is not None and protection.triggered and protection.operator_cleared:
            triggered = protection.triggered_point
            protection_rescan_required = (
                aligned_start is None or aligned_start.reason == "protection_rescan"
            )
            if protection_rescan_required and (
                start.reason != "protection_rescan"
                or triggered is None
                or start.frequency_ghz != triggered.frequency_ghz
                or start.scan_round <= int(protection.triggered_round or 0)
                or (grid is not None and stage == "amplifier" and start.power_dbm != grid.power_points_dbm[0])
                or (
                    grid is not None
                    and stage == "driver_mapping"
                    and start.target_input_dbm != float(grid.target_inputs_dbm[0])
                )
            ):
                raise ResumeSafetyGateError(
                    "保护重扫起点不满足触发频点首计划功率点新轮次约束，拒绝继续",
                    stage_task_id=sid,
                    reason_code="protection_rescan_wrong_start",
                    blocking_reasons=("protection_rescan_wrong_start",),
                    report=report,
                )

        # 上电前校准/输入预检（组合根默认路径注入；不连接仪器、不登记尝试、不写库）。
        run_config = self._extract_run_config(config_doc)
        driver_enabled = self._driver_enabled(run_config, stage)
        resolved_settle_delay = self._resolve_settle_delay(run_config, stage, settle_delay_s)
        resolved_safe_power = self._resolve_safe_power(summary, safe_start_power_dbm)
        if prepare_measure is not None:
            pre_context = ResumePrepareContext(
                stage_task_id=sid,
                run_id=run_id,
                stage=stage,
                lease=lease,
                store=target_store,
                summary=summary,
                grid=grid,
                start=start,
                config_document=config_doc,
                config_payload=self._decode_config_payload(config_doc),
                run_config=run_config,
                hardware_config=self._extract_hardware_config(config_doc),
                calibration_document=cal_doc,
                calibration_body=cal_doc.body if cal_doc is not None else None,
                calibration_sha256=(cal_doc.sha256 if cal_doc is not None else summary_cal_sha),
                safety_check_request=check_req,
                report=report,
                options=opts,
                driver_enabled=driver_enabled,
                settle_delay_s=resolved_settle_delay,
                safe_start_power_dbm=resolved_safe_power,
                cancellation_token=cancellation_token,
                use_case_observer=use_case_observer,
                attempt_observer=attempt_observer,
                session_observer=session_observer,
                port_observer=port_observer,
            )
            try:
                prepared_measure = prepare_measure(pre_context)
                self._require_lease_still_held(lease)
            except ResumeOwnershipError:
                raise
            except builtins.Exception as prepare_error:
                self._require_lease_still_held(lease)
                wrapped = ResumeStartupFailureError(
                    f"续测校准/输入上电前预检失败，未上电、未开测: {type(prepare_error).__name__}: {prepare_error}",
                    stage_task_id=sid,
                    reason_code=str(getattr(prepare_error, "reason_code", None) or "resume_input_invalid_before_power_on"),
                    blocking_reasons=tuple(getattr(prepare_error, "blocking_reasons", ()) or ()),
                    report=report,
                )
                raise wrapped from prepare_error
            if prepared_measure is not None:
                if not callable(prepared_measure):
                    raise ResumeSafetyGateError(
                        "prepare_measure 必须返回可调用测量入口或 None",
                        stage_task_id=sid,
                        reason_code="resume_input_invalid_before_power_on",
                    )
                target_measure = prepared_measure

        # ③ 安全启动顺序 + ④ 登记尝试与恢复记录（同一租约内；任一失败安全清理并标明未开测）。
        active_session: MeasurementSessionPort | None = None
        session_port_owned = False
        opened_attempt_here = False
        try:
            active_session, session_port_owned = self._acquire_session(
                opts=opts,
                lease=lease,
                run_id=run_id,
                stage=stage,
                config_doc=config_doc,
                cal_doc=cal_doc,
                summary_cal_sha=summary_cal_sha,
                session=session,
                session_factory=session_factory,
                resume_start=start,
                ownership_observer=ownership_observer,
            )
            _notify_observer(session_observer, active_session)
            _notify_observer(port_observer, getattr(active_session, "instrument", None))
            self._require_lease_still_held(lease)

            reconnect_instrument = self._reconnect_in_session(active_session, session_factory, session)
            _notify_observer(port_observer, reconnect_instrument)
            self._require_lease_still_held(lease)
            self._emit_probe("reconnect", lease, sid, {"instrument": reconnect_instrument})
            if isinstance(active_session, ReconnectableMeasurementSessionPort):
                # 重连/新建端口后先按阶段释放残留电源输出，再下发安全低功率与上电时序。
                active_session.power_off_for_stage(stage)
                self._require_lease_still_held(lease)

            safe_power = resolved_safe_power
            reconnect_instrument.set_power(float(safe_power))
            self._require_lease_still_held(lease)
            self._emit_probe("safe_power", lease, sid, {"power_dbm": safe_power})

            self._emit_probe("power_on", lease, sid)
            uses_main_amplifier = self._uses_main_amplifier_power(reconnect_instrument, stage)
            self._execute_power_on(
                reconnect_instrument,
                stage,
                driver_enabled=driver_enabled,
                check_cancelled=lambda: self._require_lease_still_held(lease),
            )
            self._require_lease_still_held(lease)

            # 主功放统一供电使用一次独立的 2 秒可取消上电等待，不借用逐点 settle_delay。
            delay = 2.0 if uses_main_amplifier else resolved_settle_delay
            self._emit_probe("wait_stable_begin", lease, sid, {"settle_delay_s": delay})
            if uses_main_amplifier or _active_cancellation_token() is not None:
                self._sleep_cancellable(delay, lease)
            else:
                self._sleep_fn(delay)
            self._require_lease_still_held(lease)
            self._emit_probe("wait_stable", lease, sid, {"settle_delay_s": delay})

            self._emit_probe("start_attempt", lease, sid)
            attempt = lease.start_attempt(sid)
            opened_attempt_here = True
            _notify_observer(attempt_observer, attempt.attempt_id)
            resumed_at = self._clock()
            if protection is not None and protection.cleared_at and resumed_at < protection.cleared_at:
                resumed_at = protection.cleared_at
            if resumed_at < attempt.started_at:
                resumed_at = attempt.started_at
            recovery = RecoveryRecord(
                stage_task_id=sid,
                attempt_id=attempt.attempt_id,
                resumed_at=resumed_at,
                start_position=start,
                explicit_continue=True,
                safety_check_id=report.safety_check_id,
                protection_rescan=(start.reason == "protection_rescan"),
            )
            target_store.save_recovery(sid, recovery)
            self._require_lease_still_held(lease)
            self._emit_probe("recovery_saved", lease, sid, {"attempt_id": attempt.attempt_id})
        except builtins.Exception as startup_error:
            cleanup_result = self._safe_startup_cleanup(
                active_session, stage, driver_enabled=self._driver_enabled_safe(config_doc, stage)
            )
            if opened_attempt_here:
                self._settle_attempt_quietly(lease, sid, startup_error)
            if isinstance(startup_error, (ResumeOwnershipError, ResumeManagementError)) and not opened_attempt_here:
                # 租约凭证/会话守卫错误保持原类型上抛；存档中本次未开尝试。
                raise
            if isinstance(startup_error, ResumeStartupFailureError):
                self._attach_cleanup_facts(startup_error, cleanup_result)
                raise
            wrapped = ResumeStartupFailureError(
                f"续测安全启动准备失败，未开测（未进入扫描测量循环）: {type(startup_error).__name__}: {startup_error}",
                stage_task_id=sid,
                reason_code="resume_startup_failed",
                blocking_reasons=tuple(getattr(startup_error, "blocking_reasons", ()) or ()),
            )
            self._attach_cleanup_facts(wrapped, cleanup_result)
            raise wrapped from startup_error

        # ④ 测量循环入口（仍在同一持有租约内；__exit__ 只在此之后发生）。
        config_payload = self._decode_config_payload(config_doc)
        context = ResumeStartupContext(
            stage_task_id=sid,
            run_id=run_id,
            stage=stage,
            lease=lease,
            store=target_store,
            session=active_session,
            instrument=reconnect_instrument,
            summary_before=summary,
            grid=grid,
            start=start,
            attempt=attempt,
            recovery=recovery,
            config_document=config_doc,
            config_payload=config_payload,
            run_config=run_config,
            hardware_config=self._extract_hardware_config(config_doc),
            calibration_document=cal_doc,
            calibration_body=cal_doc.body if cal_doc is not None else None,
            calibration_sha256=(cal_doc.sha256 if cal_doc is not None else summary_cal_sha),
            safety_check_request=check_req,
            report=report,
            options=opts,
            measurement_started=False,
            path2_confirmed=opts.path2_confirmed,
            path2_confirm_fn=path2_confirm_fn,
            power_ready_handoff=(
                MainAmplifierPowerHandoff(
                    session_identity=reconnect_instrument,
                    stage_task_id=sid,
                    channels=reconnect_instrument.main_amplifier_power_plan(),
                )
                if uses_main_amplifier
                else None
            ),
            cancellation_token=cancellation_token,
            use_case_observer=use_case_observer,
            attempt_observer=attempt_observer,
            session_observer=session_observer,
            port_observer=port_observer,
            _on_measurement_begin=lambda: self._emit_probe(
                "measurement_begin", lease, sid, {"start": context.start}
            ),
        )
        self._require_lease_still_held(lease)

        try:
            if target_measure is not None:
                measurement_result = target_measure(context)
            else:
                measurement_result = self._run_default_use_case(use_case, context)
        except builtins.Exception as error:
            if context.power_ready_handoff is not None:
                context.power_ready_handoff.invalidate()
            if not context.measurement_started:
                # 尚未进入真实扫描循环（构造/入口/预检失败）：同租约先做 RF→电源→连接安全清理，
                # 再按原异常类型关闭本次已开尝试，并以带「未开测」的启动失败异常包装抛出。
                cleanup_result = self._safe_startup_cleanup(
                    active_session, stage, driver_enabled=self._driver_enabled_safe(config_doc, stage)
                )
                wrapped = ResumeStartupFailureError(
                    f"续测测量入口/构造阶段失败，未开测（未进入扫描测量循环）: "
                    f"{type(error).__name__}: {error}",
                    stage_task_id=sid,
                    reason_code="resume_startup_failed",
                    blocking_reasons=tuple(getattr(error, "blocking_reasons", ()) or ()),
                    report=report,
                    check_result=report.base_result,
                )
                wrapped.attempt_id = attempt.attempt_id
                wrapped.measurement_started = False
                self._attach_cleanup_facts(wrapped, cleanup_result)
                self._settle_attempt_for_exception(lease, sid, error, note_target=wrapped)
                raise wrapped from error
            self._settle_attempt_for_exception(lease, sid, error)
            raise

        # 正常返回：若回调未自行闭合尝试（例如线损等待路径 2 接线确认），门必须先在租约内
        # 做安全清理（释放端口资源），再按真实非手动语义收尾，绝不伪造 MANUAL_STOP。
        if not context.measurement_started:
            context.mark_measurement_started()
        summary_after = None
        try:
            summary_after = target_store.read_summary(sid)
        except (ResumeStoreError, OSError, ValueError):
            summary_after = None
        open_map = getattr(lease, "_open_attempts", None)
        attempt_still_open = isinstance(open_map, Mapping) and sid in open_map
        attempt_close_kind: InterruptionKind | None = None
        cleanup_record: Any = None
        cleanup_error: BaseException | None = None
        delivery_status = (
            getattr(summary_after, "delivery_status", None)
            if summary_after is not None
            else None
        )
        if summary_after is not None and summary_after.protection is not None and summary_after.protection.blocks_resume:
            if attempt_still_open:
                cleanup_record, cleanup_error = self._close_open_attempt_after_cleanup(
                    lease, sid, active_session, config_doc, stage, InterruptionKind.PROTECTION_TRIGGERED
                )
                attempt_close_kind = InterruptionKind.PROTECTION_TRIGGERED
            measurement_completed = False
        elif attempt_still_open:
            cleanup_record, cleanup_error = self._close_open_attempt_after_cleanup(
                lease, sid, active_session, config_doc, stage, InterruptionKind.NORMAL_EXIT
            )
            attempt_close_kind = InterruptionKind.NORMAL_EXIT
            measurement_completed = False
        else:
            measurement_completed = (
                self._compute_completion_state(result=measurement_result)
                and summary_after is not None
                and delivery_status is not TaskDeliveryStatus.MEASURING
            )
        attempt_end_confirmed = False
        if attempt.attempt_id is not None:
            try:
                attempts_after = target_store.load_task(sid).attempts
            except (ResumeStoreError, OSError, ValueError):
                attempts_after = ()
            for attempt_record in attempts_after:
                if getattr(attempt_record, "attempt_id", None) != attempt.attempt_id:
                    continue
                outcome_value = getattr(attempt_record, "outcome", None)
                attempt_end_confirmed = bool(
                    getattr(attempt_record, "ended_at", None) is not None
                    and getattr(outcome_value, "value", outcome_value) != "active"
                )
                break
        self._require_lease_still_held(lease)
        if context.power_ready_handoff is not None:
            context.power_ready_handoff.invalidate()

        return ExplicitContinueOutcome(
            stage_task_id=sid,
            action="continue",
            safety_check_id=report.safety_check_id,
            report=report,
            start_position=start,
            attempt_id=attempt.attempt_id,
            recovery=recovery,
            config_sha256=hashlib.sha256(config_doc.body).hexdigest(),
            config_body=config_doc.body,
            calibration_sha256=context.calibration_sha256,
            calibration_body=context.calibration_body,
            measurement_result=measurement_result,
            measurement_started=context.measurement_started,
            measurement_completed=measurement_completed,
            lease_used=lease,
            calibration_inputs=context.calibration_inputs,
            attempt_close_kind=attempt_close_kind,
            cleanup_record=cleanup_record if not isinstance(cleanup_record, BaseException) else None,
            cleanup_error=cleanup_error,
            delivery_status=delivery_status,
            attempt_end_confirmed=attempt_end_confirmed,
            owns_measurement_port=bool(session_port_owned),
        )

    def _close_open_attempt_after_cleanup(
        self,
        lease: Any,
        sid: str,
        active_session: MeasurementSessionPort,
        config_doc: FrozenDocument,
        stage: str,
        kind: InterruptionKind,
    ) -> tuple[Any, BaseException | None]:
        """先在租约内做 RF→电源→连接清理并释放资源，再按非手动语义关闭尝试。

        即使清理本身失败，也必须先关闭尝试（避免退出租约时被租约兜底写成 MANUAL_STOP），
        清理失败通过 ``cleanup_error`` 作为次级事实报告。
        """
        cleanup_result = self._safe_startup_cleanup(
            active_session,
            stage,
            driver_enabled=self._driver_enabled_safe(config_doc, stage),
        )
        lease.close_attempt(sid, kind=kind)
        if isinstance(cleanup_result, BaseException):
            return None, cleanup_result
        return cleanup_result, None

    @classmethod
    def _compute_service_aligned_start(
        cls,
        sid: str,
        stage: str,
        target_store: Any,
        summary: Any,
        grid: PlannedMeasurementGrid,
    ) -> ResumeStartPosition | None:
        """按各阶段服务真实续测计划推导首扫起点（供 ``resume_in_active_lease`` 状态机复核）。

        损坏/不可推导的断点不得静默回退到旧进度标记：在创建端口前抛出
        ``ResumeSafetyGateError`` 失败关闭并保留原档。
        """
        try:
            if stage == "driver_mapping":
                detail = target_store.load_task(sid)
                if not tuple(grid.target_inputs_dbm):
                    raise ResumeSafetyGateError(
                        "驱放映射冻结网格缺少目标输入功率，无法推导安全续测起点",
                        stage_task_id=sid,
                        reason_code="resume_start_state_invalid",
                        blocking_reasons=("resume_start_state_invalid",),
                    )
                protection = summary.protection
                # 唯一公式：与服务 _plan_resume 共用同一函数，涵盖未闭合频点顺序、
                # 轮次/点事实、>1 进度轮与保护触发轮次，避免起点与服务实际首测漂移。
                service_frequency_rounds = plan_driver_mapping_resume_rounds(
                    detail.rounds,
                    detail.points,
                    grid,
                    progress_scan_round=int(summary.progress.scan_round),
                    protection=protection,
                )
                if protection is not None and (
                    protection.active or protection.blocks_resume
                ):
                    raise ResumeSafetyGateError(
                        "功率保护仍有效，禁止经显式继续路径启动驱放映射测量",
                        stage_task_id=sid,
                        reason_code="protection_active",
                        blocking_reasons=("protection_active",),
                    )
                if (
                    protection is not None
                    and protection.triggered
                    and not protection.operator_cleared
                ):
                    raise ResumeSafetyGateError(
                        "功率保护触发记录尚未由操作者明确清除，拒绝继续并保留存档",
                        stage_task_id=sid,
                        reason_code="protection_not_cleared_by_operator",
                        blocking_reasons=("protection_not_cleared_by_operator",),
                    )
                # 全部频点闭合（即使存在已清除保护记录）只能走正式发布/仅发布合法路径；
                # 不得经测量继续路径重扫，服务此时实际计划为 finalize_existing/complete_existing。
                if not service_frequency_rounds:
                    raise ResumeSafetyGateError(
                        "驱放映射全部频点已闭合，不得经测量继续路径重扫；仅允许正式发布/仅发布恢复",
                        stage_task_id=sid,
                        reason_code="resume_measurement_complete",
                        blocking_reasons=("resume_measurement_complete",),
                    )
                delivery_status = getattr(summary, "delivery_status", None)
                if (
                    delivery_status is not None
                    and delivery_status is not TaskDeliveryStatus.MEASURING
                ):
                    # 服务 _plan_resume 在非 MEASURING 时会转完成/发布或直接拒绝，
                    # 不会进入待测频点计划；安全门不得在端口创建前放行测量路径。
                    raise ResumeSafetyGateError(
                        "驱放映射存档交付状态不可经测量路径继续，服务不会执行未闭合频点计划",
                        stage_task_id=sid,
                        reason_code="resume_start_state_invalid",
                        blocking_reasons=("resume_start_state_invalid",),
                    )
                service_first_frequency, service_first_round = (
                    service_frequency_rounds[0]
                )
                next_round = service_first_round
                pending_count = len(service_frequency_rounds)
                if next_round + pending_count - 1 > 2**63 - 1:
                    raise ResumeSafetyGateError(
                        "驱放映射续测扫描轮次已达到可持久化上限，拒绝启动硬件动作",
                        stage_task_id=sid,
                        reason_code="resume_start_state_invalid",
                        blocking_reasons=("resume_start_state_invalid",),
                    )
                if (
                    protection is not None
                    and protection.triggered
                    and protection.operator_cleared
                ):
                    triggered = protection.triggered_point
                    if triggered is None or protection.triggered_round is None:
                        raise ResumeSafetyGateError(
                            "保护记录缺少触发点或触发轮次，无法安全推导保护重扫起点",
                            stage_task_id=sid,
                            reason_code="protection_record_invalid",
                            blocking_reasons=("protection_record_invalid",),
                        )
                    triggered_frequency = float(triggered.frequency_ghz)
                    if triggered_frequency not in {
                        float(freq) for freq in grid.frequencies
                    }:
                        raise ResumeSafetyGateError(
                            "保护触发频点不在冻结计划网格内，无法安全推导保护重扫起点",
                            stage_task_id=sid,
                            reason_code="protection_rescan_wrong_start",
                            blocking_reasons=("protection_rescan_wrong_start",),
                        )
                    # 仅当服务实际计划的首个(频点, 轮次)与触发频点新轮完全一致才放行；
                    # 例如触发点位于非首个未闭合频点时服务会先测前序频点，必须 fail-closed。
                    if (
                        float(service_first_frequency) != triggered_frequency
                        or int(service_first_round) != int(next_round)
                        or int(next_round) <= int(protection.triggered_round)
                        or int(next_round) <= int(triggered.scan_round)
                    ):
                        raise ResumeSafetyGateError(
                            "保护重扫起点与服务实际下一首测频点/轮次不一致，拒绝继续并保留存档",
                            stage_task_id=sid,
                            reason_code="protection_rescan_wrong_start",
                            blocking_reasons=("protection_rescan_wrong_start",),
                        )
                    return ResumeStartPosition(
                        stage_task_id=sid,
                        stage=stage,
                        scan_round=next_round,
                        path=None,
                        frequency_ghz=service_first_frequency,
                        power_dbm=None,
                        target_input_dbm=float(grid.target_inputs_dbm[0]),
                        reason="protection_rescan",
                    )
                return ResumeStartPosition(
                    stage_task_id=sid,
                    stage=stage,
                    scan_round=next_round,
                    path=None,
                    frequency_ghz=service_first_frequency,
                    power_dbm=None,
                    target_input_dbm=float(grid.target_inputs_dbm[0]),
                    reason="unfinished_frequency_group",
                )
            if stage == "amplifier" and grid.power_points_dbm:
                detail = target_store.load_task(sid)
                progress = target_store.read_progress(sid)
                delivery_status = getattr(summary, "delivery_status", None)
                if (
                    delivery_status is not None
                    and delivery_status is not TaskDeliveryStatus.MEASURING
                ):
                    raise ResumeSafetyGateError(
                        "主功放存档交付状态不可经测量路径继续，服务不会执行未闭合频点计划",
                        stage_task_id=sid,
                        reason_code="resume_start_state_invalid",
                        blocking_reasons=("resume_start_state_invalid",),
                    )
                protection = summary.protection
                grid_frequency_set = {float(value) for value in grid.frequencies}
                if (
                    protection is not None
                    and protection.triggered
                    and protection.operator_cleared
                    and protection.triggered_point is not None
                    and float(protection.triggered_point.frequency_ghz)
                    not in grid_frequency_set
                ):
                    raise ResumeSafetyGateError(
                        "保护触发频点不在冻结计划网格内，无法安全推导保护重扫起点",
                        stage_task_id=sid,
                        reason_code="protection_rescan_wrong_start",
                        blocking_reasons=("protection_rescan_wrong_start",),
                    )
                closed_progress = {
                    float(value)
                    for value in progress.valid_frequencies
                    if float(value) in grid_frequency_set
                }
                plan = plan_amplifier_resume(
                    detail.rounds,
                    detail.points,
                    grid,
                    progress_scan_round=int(progress.scan_round),
                    closed_frequencies=closed_progress,
                    protection=protection,
                    attempts=detail.attempts,
                    recoveries=detail.recoveries,
                )
                if not plan.pending_frequencies:
                    raise ResumeSafetyGateError(
                        "主功放计划频点已闭合，不得经测量继续路径重扫；仅允许正式发布/仅发布恢复",
                        stage_task_id=sid,
                        reason_code="resume_measurement_complete",
                        blocking_reasons=("resume_measurement_complete",),
                    )
                start_frequency = float(plan.pending_frequencies[0])
                if plan.protection_rescan:
                    triggered = protection.triggered_point if protection is not None else None
                    if (
                        protection is None
                        or triggered is None
                        or protection.triggered_round is None
                    ):
                        raise ResumeSafetyGateError(
                            "保护记录缺少触发点或触发轮次，无法安全推导保护重扫起点",
                            stage_task_id=sid,
                            reason_code="protection_record_invalid",
                            blocking_reasons=("protection_record_invalid",),
                        )
                    if (
                        abs(start_frequency - float(triggered.frequency_ghz)) > 1e-9
                        or int(plan.next_scan_round) <= int(protection.triggered_round)
                        or int(plan.next_scan_round) <= int(triggered.scan_round)
                    ):
                        raise ResumeSafetyGateError(
                            "保护重扫起点与服务实际下一首测频点/轮次不一致，拒绝继续并保留存档",
                            stage_task_id=sid,
                            reason_code="protection_rescan_wrong_start",
                            blocking_reasons=("protection_rescan_wrong_start",),
                        )
                    reason = "protection_rescan"
                else:
                    reason = "unfinished_frequency"
                return ResumeStartPosition(
                    stage_task_id=sid,
                    stage=stage,
                    scan_round=int(plan.next_scan_round),
                    path=None,
                    frequency_ghz=start_frequency,
                    power_dbm=float(grid.power_points_dbm[0]),
                    target_input_dbm=None,
                    reason=reason,
                )
        except ResumeSafetyGateError:
            raise
        except ResumeOwnershipError:
            raise
        except ResumeStoreError as error:
            raise ResumeSafetyGateError(
                f"续测起点推导读取存档失败，已保留存档并拒绝继续: {error}",
                stage_task_id=sid,
                reason_code="resume_start_state_invalid",
                blocking_reasons=("resume_start_state_invalid",),
            ) from error
        except (
            ResumeContractError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            OverflowError,
        ) as error:
            raise ResumeSafetyGateError(
                "续测起点推导失败，断点状态不完整或损坏，已保留存档并拒绝继续: "
                f"{type(error).__name__}: {error}",
                stage_task_id=sid,
                reason_code="resume_start_state_invalid",
                blocking_reasons=("resume_start_state_invalid",),
            ) from error
        return None

    def _acquire_session(
        self,
        *,
        opts: ExplicitContinueRequest,
        lease: Any,
        run_id: str,
        stage: str,
        config_doc: FrozenDocument,
        cal_doc: FrozenDocument | None,
        summary_cal_sha: str | None,
        session: MeasurementSessionPort | None,
        session_factory: Callable[[ResumeSessionRequest], MeasurementSessionPort] | None,
        resume_start: ResumeStartPosition,
        ownership_observer: Callable[[bool], None] | None = None,
    ) -> tuple[MeasurementSessionPort, bool]:
        self._emit_probe("session_acquire", lease, opts.stage_task_id)
        if session is not None:
            resolved = session
            owns_port = False
            _notify_observer(ownership_observer, False)
        else:
            factory = session_factory if session_factory is not None else self.session_factory
            if factory is None:
                raise ValueError("未提供 session 也未注入 session_factory，无法重连/初始化仪器")
            # 只有本次门自身默认工厂创建的端口归本次测量所有；调用方按次注入
            # session_factory 或直接传入 session 都是借入会话，绝不越权关闭。
            owns_port = bool(
                session_factory is None and self._owns_created_session_port
            )
            _notify_observer(ownership_observer, owns_port)
            request = ResumeSessionRequest(
                stage_task_id=opts.stage_task_id,
                run_id=run_id,
                stage=stage,
                store=lease.store,
                lease=lease,
                config_body=config_doc.body,
                run_config=self._extract_run_config(config_doc),
                hardware_config=self._extract_hardware_config(config_doc),
                calibration_body=cal_doc.body if cal_doc is not None else None,
                config_sha256=config_doc.sha256,
                calibration_sha256=(cal_doc.sha256 if cal_doc is not None else summary_cal_sha),
                resume_start=resume_start,
            )
            resolved = factory(request)
        if resolved is None or not isinstance(resolved, MeasurementSessionPort):
            raise ValueError("session_factory 必须返回符合 MeasurementSessionPort 的会话对象")
        return resolved, owns_port

    def _reconnect_in_session(
        self,
        active_session: MeasurementSessionPort,
        session_factory: Callable[[ResumeSessionRequest], MeasurementSessionPort] | None,
        passed_session: MeasurementSessionPort | None,
    ) -> Any:
        is_binding = isinstance(active_session, ReconnectableMeasurementSessionBinding)
        binding_noop_reconnect = (
            is_binding and active_session._reconnect_factory is None
        )
        if isinstance(active_session, ReconnectableMeasurementSessionPort):
            if binding_noop_reconnect:
                # 默认空实现 reconnect() 不代表已重连（N2）：
                # - 调用方传入既有会话时拒绝依赖空转 reconnect，要求 reconnect_fn；
                # - 本次由工厂新建的会话，其端口刚完成连接与初始化，直接使用该新端口。
                if self.reconnect_fn is not None:
                    instrument = self.reconnect_fn(active_session)
                    if instrument is None:
                        raise ValueError("reconnect_fn 未返回有效测量端口")
                    return instrument
                if passed_session is not None:
                    raise ValueError(
                        "传入的 ReconnectableMeasurementSessionBinding 未配置 reconnect_factory，"
                        "reconnect() 为空实现；请注入 reconnect_fn 或改用 session_factory 新建会话"
                    )
                return active_session.instrument
            instrument = active_session.reconnect()
            if instrument is None:
                raise ValueError("会话 reconnect() 未返回有效测量端口")
            return instrument
        if self.reconnect_fn is not None:
            instrument = self.reconnect_fn(active_session)
            if instrument is None:
                raise ValueError("reconnect_fn 未返回有效测量端口")
            return instrument
        if passed_session is None and (session_factory is not None or self.session_factory is not None):
            # 工厂为本次继续新建的会话已完成端口连接/初始化（create_measurement_port 内
            # 执行 session.validate/connect/prepare），不依赖空转 reconnect。
            return active_session.instrument
        raise ValueError("会话不支持实际重连且未注入 reconnect_fn，无法保证重连后开测")

    def _resolve_safe_power(self, summary: Any, override: float | None) -> float:
        safe_power = float(self.safe_start_power_dbm if override is None else override)
        if not math.isfinite(safe_power):
            raise ValueError("安全起始功率必须是有限数值")
        last_point = None
        progress = getattr(summary, "progress", None)
        last_committed = getattr(progress, "last_committed", None) if progress is not None else None
        if last_committed is not None:
            last_point = getattr(last_committed, "point", None)
        interrupted_power = None
        if last_point is not None:
            for attr in ("power_dbm", "target_input_dbm"):
                candidate = getattr(last_point, attr, None)
                if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                    interrupted_power = float(candidate)
                    break
        if interrupted_power is not None and safe_power >= interrupted_power:
            safe_power = min(safe_power, interrupted_power - _SAFE_POWER_SAFETY_MARGIN_DB)
        return safe_power

    def _execute_power_on(
        self,
        target: Any,
        stage: str,
        *,
        driver_enabled: bool,
        check_cancelled: Callable[[], None] | None = None,
    ) -> None:
        if stage == "driver_mapping":
            target.setup_driver_amplifier_power()
            target.power_on_driver()
        elif stage == "amplifier":
            # 生产端口提供统一主功放供电：RF OFF 回读 -> 全量配置/保护 -> DUT 后 Driver。
            if not isinstance(target, MainAmplifierPowerPort):
                raise ResumeStartupFailureError(
                    "主功放端口不支持统一供电流程，拒绝续测上电",
                    reason_code="main_amplifier_power_port_missing",
                )
            target.power_on_main_amplifier(check_cancelled=check_cancelled)
        else:
            # 线损为无源链路：安全低功率已在前面设置，RF 保持关闭，不打开 DUT 电源。
            target.rf_output_off()

    @staticmethod
    def _uses_main_amplifier_power(target: Any, stage: str) -> bool:
        return stage == "amplifier" and isinstance(target, MainAmplifierPowerPort)

    def _sleep_cancellable(self, seconds: float, lease: Any) -> None:
        """把稳定等待切成可检查租约与取消令牌的片段，停止/失效不得等满 2 秒。"""
        remaining = float(seconds)
        token = _active_cancellation_token()
        while remaining > 0:
            self._require_lease_still_held(lease)
            interval = min(0.1, remaining)
            if token is not None and callable(getattr(token, "wait", None)):
                token.wait(interval)
            else:
                self._sleep_fn(interval)
            remaining -= interval
        self._require_lease_still_held(lease)

    def _resolve_settle_delay(
        self, run_config: Mapping[str, Any], stage: str, override: float | None
    ) -> float:
        if override is not None:
            return settle_delay_seconds(override, default=0.0, stage=stage)
        return settle_delay_from_config(
            run_config, default=_STAGE_DEFAULT_SETTLE[stage], stage=stage
        )

    @staticmethod
    def _driver_enabled(run_config: Mapping[str, Any], stage: str) -> bool:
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

    def _driver_enabled_safe(self, config_doc: FrozenDocument, stage: str) -> bool:
        try:
            return self._driver_enabled(self._extract_run_config(config_doc), stage)
        except (ValueError, TypeError, KeyError):
            return stage in ("amplifier", "driver_mapping")

    def _safe_startup_cleanup(
        self,
        active_session: MeasurementSessionPort | None,
        stage: str,
        *,
        driver_enabled: bool,
    ) -> Any:
        """启动失败在同一租约内执行 RF -> 电源 -> 资源清理；返回记录或错误供附加。"""
        if active_session is None:
            return None

        def power_cleanup() -> None:
            target = active_session.instrument
            if stage == "driver_mapping":
                target.power_off_driver()
            elif stage == "amplifier":
                # 生产端口统一关断：RF OFF -> Driver 逆序 -> DUT 安全规则。
                if not isinstance(target, MainAmplifierPowerPort):
                    raise ResumeStartupFailureError(
                        "主功放端口不支持统一安全关断流程",
                        reason_code="main_amplifier_power_port_missing",
                    )
                target.power_off_main_amplifier()

        try:
            return active_session.cleanup(power_cleanup=power_cleanup, release_resources=True)
        except SafetyCleanupError as cleanup_error:
            return cleanup_error
        except builtins.Exception as cleanup_error:
            return cleanup_error

    @staticmethod
    def _attach_cleanup_facts(primary: BaseException, cleanup_result: Any) -> None:
        if cleanup_result is None:
            return
        if isinstance(cleanup_result, BaseException):
            attach_secondary_error(primary, "cleanup_error", "启动失败后安全清理存在失败", cleanup_result)
        else:
            primary.add_note(f"启动失败后安全清理记录: {getattr(cleanup_result, 'to_dict', lambda: cleanup_result)()}")
            primary.cleanup_record = cleanup_result

    @staticmethod
    def _settle_attempt_quietly(lease: Any, sid: str, error: BaseException) -> None:
        open_map = getattr(lease, "_open_attempts", None)
        if isinstance(open_map, Mapping) and sid not in open_map:
            return
        if not getattr(lease, "held", False):
            return
        kind = classify_interruption(error).kind or InterruptionKind.ABNORMAL_EXIT
        try:
            lease.close_attempt(sid, kind=kind)
        except (ResumeStoreError, OSError, ValueError) as close_error:
            error.add_note(f"启动失败后尝试关闭未成功（交租约退出收尾）: {close_error}")

    def _settle_attempt_for_exception(
        self,
        lease: Any,
        sid: str,
        error: BaseException,
        *,
        note_target: BaseException | None = None,
    ) -> None:
        open_map = getattr(lease, "_open_attempts", None)
        if isinstance(open_map, Mapping) and sid not in open_map:
            return
        if not getattr(lease, "held", False):
            return
        kind = classify_interruption(error).kind or InterruptionKind.ABNORMAL_EXIT
        target = note_target if note_target is not None else error
        try:
            lease.close_attempt(sid, kind=kind)
        except (ResumeStoreError, OSError, ValueError) as close_error:
            target.add_note(f"租约内尝试异常收尾失败: {close_error}")

    def _run_default_use_case(self, use_case: Any, context: ResumeStartupContext) -> Any:
        _notify_observer(context.use_case_observer, use_case)
        port = _UseCaseScanPort(context.instrument, context.mark_measurement_started)
        if hasattr(use_case, "inst_ctrl"):
            use_case.inst_ctrl = port
        service = getattr(use_case, "_service", None)
        if service is not None and hasattr(service, "inst_ctrl"):
            service.inst_ctrl = port
        if context.stage == "cable_loss":
            return self._run_cable_loss_use_case(use_case, context)
        return use_case.measure_all_frequencies()

    def _run_cable_loss_use_case(self, use_case: Any, context: ResumeStartupContext) -> Any:
        return run_cable_loss_resume(use_case, context)

    def _compute_completion_state(self, *, result: Any) -> bool:
        status = getattr(result, "status", None)
        status_value = getattr(status, "value", status)
        if isinstance(result, Mapping):
            raw_status = result.get("status")
            if raw_status in ("waiting", "waiting_for_continue"):
                return False
            if result.get("complete") is False:
                return False
        if status_value in ("waiting", "waiting_for_continue", "cancelled", "failed", "protection_aborted"):
            return False
        return True

    def _check_container_config_snapshot(
        self, run_id: str, config_doc: FrozenDocument
    ) -> tuple[bool, str | None]:
        repo = self.run_repository
        if repo is None or not callable(getattr(repo, "read_config", None)):
            return False, None
        payload = self._decode_config_payload(config_doc)
        expected_run = payload.get(STAGE_CONFIG_DOCUMENT_RUN_CONFIG_KEY, payload)
        expected_hw = payload.get(STAGE_CONFIG_DOCUMENT_HARDWARE_KEY)
        has_hw_key = STAGE_CONFIG_DOCUMENT_HARDWARE_KEY in payload
        try:
            actual_run = repo.read_config(run_id)
        except (OSError, ValueError, KeyError) as error:
            return True, f"container_config_unreadable:{type(error).__name__}"
        if isinstance(actual_run, dict) and isinstance(expected_run, Mapping):
            if actual_run != dict(expected_run):
                keys = set(expected_run.keys())
                filtered = {key: actual_run.get(key) for key in keys}
                if filtered != dict(expected_run):
                    return True, "run_config_differs_from_frozen"
        elif actual_run is not None and not isinstance(actual_run, dict):
            return True, "container_config_not_mapping"

        if has_hw_key and expected_hw is not None and callable(getattr(repo, "read_run_json", None)):
            try:
                actual_hw = repo.read_run_json(run_id, HARDWARE_CONFIG_INPUT_PATH)
            except (OSError, ValueError, KeyError) as error:
                return True, f"hardware_snapshot_unreadable:{type(error).__name__}"
            if actual_hw != expected_hw:
                return True, "hardware_config_differs_from_frozen"
        return False, None

    @staticmethod
    def _decode_config_payload(config_doc: FrozenDocument) -> Mapping[str, Any]:
        try:
            decoded = json.loads(config_doc.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ResumeSafetyGateError(
                f"冻结配置正文不是合法 UTF-8 JSON: {error}",
                stage_task_id=config_doc.stage_task_id,
                reason_code="safety_check_failed",
                blocking_reasons=("frozen_config_json_invalid",),
            ) from error
        if not isinstance(decoded, Mapping):
            raise ResumeSafetyGateError(
                "冻结配置正文 JSON 根节点必须是对象",
                stage_task_id=config_doc.stage_task_id,
                reason_code="safety_check_failed",
                blocking_reasons=("frozen_config_root_not_object",),
            )
        return decoded

    @classmethod
    def _extract_run_config(cls, config_doc: FrozenDocument) -> Mapping[str, Any]:
        payload = cls._decode_config_payload(config_doc)
        inner = payload.get(STAGE_CONFIG_DOCUMENT_RUN_CONFIG_KEY)
        return inner if isinstance(inner, Mapping) else payload

    @classmethod
    def _extract_hardware_config(cls, config_doc: FrozenDocument) -> Mapping[str, Any]:
        payload = cls._decode_config_payload(config_doc)
        hw = payload.get(STAGE_CONFIG_DOCUMENT_HARDWARE_KEY)
        return hw if isinstance(hw, Mapping) else {}


def run_cable_loss_resume(use_case: Any, context: ResumeStartupContext) -> Any:
    """线损续测入口（默认/显式 UseCase 共用）：

    - 先确认 ``context.start.path`` 对应待测路径完成该路径剩余频点；
    - 若返回 ``waiting``（路径 1 补齐停在路径 2 确认点）且操作者显式给出路径 2 确认
      （``options.path2_confirmed`` 或 ``path2_confirm_fn``），在**同一租约、同一未关闭
      尝试**内调用 ``continue_to_step2(confirmed_path="path2")`` 完成真实双路径测量；
    - 未给出路径 2 确认时原样返回 ``waiting`` 结果，由安全门在同一租约内先执行
      RF→电源→连接安全清理，再按 ``NORMAL_EXIT``（非手动停止）收尾尝试。
    """
    start_path = context.start.path
    # 路径 1 的部分进度与续测起点都需要操作者确认路径 1 接线；路径 2 的首笔
    # 读数只能由显式 path2_confirmed / path2_confirm_fn 确认，不能因起点落在
    # path2 就自动确认接线。
    confirmed_path = start_path if start_path == "path1" else None
    result = use_case.measure_all_frequencies(confirmed_path=confirmed_path)
    if not _is_waiting_result(result):
        return result
    confirmed = bool(context.options.path2_confirmed)
    if not confirmed and context.path2_confirm_fn is not None:
        confirmed = context.path2_confirm_fn("path2") is True
    if confirmed:
        continue_step2 = getattr(use_case, "continue_to_step2", None)
        if callable(continue_step2):
            return continue_step2(confirmed_path="path2")
    return result


def _is_waiting_result(result: Any) -> bool:
    status = result.get("status") if isinstance(result, Mapping) else getattr(result, "status", None)
    status_value = getattr(status, "value", status)
    return status_value in ("waiting", "waiting_for_continue")


def to_explicit_continue_request(
    request: ResumeSafetyCheckRequest,
    *,
    dut_confirmed: bool = False,
    original_data_applicable: bool = False,
    config_action: str | None = None,
) -> ExplicitContinueRequest:
    """将 S1.1 ``ResumeSafetyCheckRequest`` 转换为 S3.2 ``ExplicitContinueRequest``。"""
    if not isinstance(request, ResumeSafetyCheckRequest):
        raise ResumeContractError("request 必须是 ResumeSafetyCheckRequest")
    values = {name: getattr(request, name) for name in _SAFETY_BOOL_FIELDS}
    return ExplicitContinueRequest(
        stage_task_id=request.stage_task_id,
        **values,
        dut_confirmed=dut_confirmed,
        original_data_applicable=original_data_applicable,
        config_action=config_action,
    )


__all__ = [
    "CALIBRATION_CHANGE",
    "CONFIG_ACTION_NEW_TASK",
    "CONFIG_ACTION_NONE",
    "CONFIG_ACTION_RESTORE_FROZEN",
    "CONFIGURATION_CHANGE",
    "CRASH_OR_POWER_LOSS",
    "DEFAULT_SAFE_START_POWER_DBM",
    "DUT_OR_WIRING_CHANGE",
    "ExplicitContinueOutcome",
    "ExplicitContinueRequest",
    "INSTRUMENT_COMMUNICATION",
    "MANUAL_OR_NORMAL_EXIT",
    "MATRIX_CATEGORIES",
    "MatrixConditionResult",
    "POWER_PROTECTION",
    "ResumePrepareContext",
    "ResumeSafetyGate",
    "ResumeSafetyGateError",
    "ResumeSafetyGateReport",
    "ResumeSessionRequest",
    "ResumeStartupContext",
    "ResumeStartupFailureError",
    "run_cable_loss_resume",
    "to_explicit_continue_request",
]
