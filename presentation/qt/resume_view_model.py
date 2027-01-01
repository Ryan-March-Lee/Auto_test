"""断点续测「未完成测量」展示模型与窄服务协调（S3.3，纯 Python，不导入 Qt）。

边界：
- 只读发现/浏览/加载只调用 ``ResumeDiscoveryPort``（及可选的只读冻结正文
  ``read_frozen_document``），不取会话锁、不改写 ``ACTIVE`` 尝试、不触发仪器动作；
- 命名/阶段删除/重新开始只调用 ``ResumeManagementPort`` 的 ``rename_task`` /
  ``delete_task`` / ``restart_task``；绝不直连 ``RunDeletionPort``、
  ``RunHistoryService.delete_runs``、``FileRunDeletion`` 或 ``discard_run``；
- 删除的可用性与确认文案只看交付态 ``TaskDeliveryStatus.MEASURING``：生命周期
  ``STOPPED``/``INTERRUPTED``/``PROTECTION_BLOCKED`` 不阻止删除；非 ``MEASURING``
  交付态禁用确认删除并给出原因。未核清 ``ACTIVE``、活动会话、已测完等由管理端口
  最终裁定，拒绝时保留列表项与现场并如实显示原因；
- 取消删除零写入：不构造 ``DeleteResumeTaskRequest``，也不调用任何管理方法；
- 加载只恢复冻结配置/校准正文摘要与已测曲线/表格快照；「继续测量」只在用户显式
  点击后委托 S3.2 显式继续安全门契约。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
from types import MappingProxyType
from typing import Any, Callable, Mapping

from application.dto.resume import (
    CreateResumeTaskRequest,
    DeleteResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    RenameResumeTaskRequest,
    RestartResumeTaskRequest,
    ResumeTaskDetail,
    ResumeTaskSummary,
)
from application.errors import AutoTestError
from application.ports.resume_management import (
    ResumeDiscoveryPort,
    ResumeManagementPort,
)
from application.ports.resume_safety import ResumeSafetyCheckError
from application.ports.resume_store import ResumeStoreError
from application.ports.run_repository import RunRepositoryBusyError, RunRepositoryError
from application.run_service import (
    STAGE_CONFIG_DOCUMENT_HARDWARE_KEY,
    STAGE_CONFIG_DOCUMENT_RUN_CONFIG_KEY,
    STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION,
)
from domain.resume.models import (
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    AttemptOutcome,
    AttemptRecord,
    CommittedPoint,
    CompletionMarkers,
    InterruptionKind,
    InterruptionRecord,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ProgressSnapshot,
    RecoveryPosition,
    RecoveryRecord,
    ResumeContractError,
    ResumeLifecycleState,
    ResumeStartPosition,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    TaskDeliveryStatus,
    amplifier_progress_union_points,
    determine_resume_start,
    parse_stage_task_id,
    build_stage_task_id,
    select_driver_mapping_formal_rounds,
    select_amplifier_progress_rounds,
)
from domain.resume.models import validate_run_id_for_resume
from domain.run.models import generate_run_id


# 统一加载入口中未完成测量的标题文案。
UNFINISHED_CATEGORY_LABEL = "未完成测量"

# 主按钮文案。
START_BUTTON_TEXT = "开始测试"
CONTINUE_BUTTON_TEXT = "继续测量"
RESTART_BUTTON_TEXT = "重新开始"
CONTINUE_CONFIG_BUTTON_TEXT = "恢复原配置继续"
NEW_CONFIG_TASK_BUTTON_TEXT = "按新配置另建任务"

# 配置变化分支动作名（与 S3.2 ``ExplicitContinueRequest.config_action`` 对齐）。
CONFIG_ACTION_NONE = None
CONFIG_ACTION_RESTORE_FROZEN = "restore_frozen"
CONFIG_ACTION_NEW_TASK = "new_task"

_STAGE_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "cable_loss": "线损测量",
        "driver_mapping": "驱放映射",
        "amplifier": "主功放测量",
    }
)

_STAGE_SHORT_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "cable_loss": "线损",
        "driver_mapping": "驱放",
        "amplifier": "主功放",
    }
)

_DELIVERY_LABELS: Mapping[TaskDeliveryStatus, str] = MappingProxyType(
    {
        TaskDeliveryStatus.MEASURING: "测量中",
        TaskDeliveryStatus.PENDING_PUBLISH: "测量完成待发布",
        TaskDeliveryStatus.PENDING_DELIVERY: "待交付",
        TaskDeliveryStatus.DELIVERY_FAILED: "交付失败",
        TaskDeliveryStatus.REPAIRING: "修复中",
        TaskDeliveryStatus.DELIVERED: "已交付",
    }
)

_LIFECYCLE_LABELS: Mapping[ResumeLifecycleState, str] = MappingProxyType(
    {
        ResumeLifecycleState.MEASURING: "测量中",
        ResumeLifecycleState.STOPPED: "已停止",
        ResumeLifecycleState.INTERRUPTED: "异常中断",
        ResumeLifecycleState.PROTECTION_BLOCKED: "保护阻断",
        ResumeLifecycleState.MEASUREMENT_COMPLETE: "测量已完成",
        ResumeLifecycleState.DELETED: "已删除",
    }
)

_INTERRUPTION_LABELS: Mapping[InterruptionKind, str] = MappingProxyType(
    {
        InterruptionKind.MANUAL_STOP: "手动停止",
        InterruptionKind.NORMAL_EXIT: "正常退出",
        InterruptionKind.COMMUNICATION_ERROR: "仪器通信异常",
        InterruptionKind.ABNORMAL_EXIT: "软件异常退出",
        InterruptionKind.PROTECTION_TRIGGERED: "功率保护触发",
        InterruptionKind.WRITE_FAILURE: "存档写入失败",
    }
)

_DELETE_INELIGIBLE_DELIVERY_HINT: Mapping[TaskDeliveryStatus, str] = MappingProxyType(
    {
        TaskDeliveryStatus.PENDING_PUBLISH: "已测完待发布，已进入发布流程，不允许删除",
        TaskDeliveryStatus.PENDING_DELIVERY: "已进入发布/交付流程，不允许删除",
        TaskDeliveryStatus.DELIVERY_FAILED: "处于交付失败状态，不允许从未完成测量删除",
        TaskDeliveryStatus.REPAIRING: "处于修复流程中，不允许删除",
        TaskDeliveryStatus.DELIVERED: "已交付的正式阶段任务不允许删除",
    }
)

_STAGE_KEY_TO_MEASUREMENT_TYPE: Mapping[str, str] = MappingProxyType(
    {
        "cable_loss": "cable_loss",
        "driver_mapping": "driver_power_mapping",
        "amplifier": "amplifier",
    }
)


def stage_label_for(stage: str) -> str:
    """阶段键转中文显示名（未知键原样返回字符串）。"""
    return _STAGE_LABELS.get(stage, str(stage))


def delivery_label_for(status: TaskDeliveryStatus) -> str:
    return _DELIVERY_LABELS.get(status, str(status))


def lifecycle_label_for(state: ResumeLifecycleState) -> str:
    return _LIFECYCLE_LABELS.get(state, str(state))


def interruption_kind_label(kind: InterruptionKind | None) -> str:
    if kind is None:
        return "原因未知"
    return _INTERRUPTION_LABELS.get(kind, str(kind))


def format_utc_time(value: str | None, *, known: bool = True) -> str:
    if not known or value is None:
        return "未知"
    return value


def is_delete_delivery_eligible(summary_or_status: Any) -> bool:
    """删除入口前端门禁：仅按交付态 ``TaskDeliveryStatus.MEASURING`` 判断。

    绝不把 ``resume_state`` 为 ``STOPPED``/``INTERRUPTED``/``PROTECTION_BLOCKED``
    的 ``MEASURING`` 阶段任务误判为不可删除。
    """
    status = (
        summary_or_status.delivery_status
        if isinstance(summary_or_status, ResumeTaskSummary)
        else summary_or_status
    )
    return status is TaskDeliveryStatus.MEASURING


def is_rename_delivery_eligible(summary_or_status: Any) -> bool:
    """命名入口前端门禁：仅 ``TaskDeliveryStatus.MEASURING`` 可命名。"""
    return is_delete_delivery_eligible(summary_or_status)


def delete_ineligible_reason(summary: ResumeTaskSummary) -> str:
    """非 ``MEASURING`` 交付态时的禁用删除原因（非空）。"""
    if is_delete_delivery_eligible(summary):
        return ""
    status = summary.delivery_status
    hint = _DELETE_INELIGIBLE_DELIVERY_HINT.get(
        status, "当前交付状态不允许删除"
    )
    return f"交付状态为 {delivery_label_for(status)}（{status.value}），{hint}"


def rename_ineligible_reason(summary: ResumeTaskSummary) -> str:
    if is_rename_delivery_eligible(summary):
        return ""
    return (
        f"交付状态为 {delivery_label_for(summary.delivery_status)}"
        f"（{summary.delivery_status.value}），仅测量中（MEASURING）阶段任务允许命名"
    )


def build_delete_confirmation_text(
    display_name: str | None,
    stage_task_id: str,
    *,
    stage: str | None = None,
) -> str:
    """单阶段删除确认文案；只承诺删除目标 ``stage_task_id``，明确保留兄弟与正式产物。

    必须包含：目标阶段名称与 ``stage_task_id``、「只删除该未完成阶段任务」、
    「取消不做任何改动」、「保留同运行其他阶段任务（含其他未完成任务）、正式结果
    及其登记、校准数据、CSV 和报告」，并明确不会删除整个运行容器。
    """
    run_id, parsed_stage = parse_stage_task_id(stage_task_id)
    resolved_stage = stage or parsed_stage
    label = stage_label_for(resolved_stage)
    name = (
        display_name.strip()
        if isinstance(display_name, str) and display_name.strip()
        else f"{label}阶段任务"
    )
    return (
        f"确认删除未完成阶段任务「{name}」（{label} / {resolved_stage}）？\n"
        f"目标阶段任务名称：{name}；目标 stage_task_id：{stage_task_id}；run_id：{run_id}\n"
        f"本次只删除该未完成阶段任务（只删除所选中的未完成阶段任务「{name}」，"
        f"stage_task_id={stage_task_id}），取消不做任何改动。\n"
        "删除后：保留同运行其他阶段任务（含其他未完成任务）、正式结果及其登记、"
        "校准数据、CSV 和报告，即同运行其他阶段任务（含其他未完成任务）、已有正式结果及其登记、"
        "校准数据、CSV 和报告完整保留且可用；该 stage_task_id 不会再次复用。\n"
        "范围声明：本入口只作用于上述单个 stage_task_id，运行容器本身不会被移除或清空，"
        "运行容器与其他阶段存档保持原样；历史运行容器的整容器清理由历史运行界面的"
        "独立入口单独授权，本入口不与之共用按钮、确认框或授权。"
    )


def error_reason_text(error: BaseException, *, prefix: str = "") -> str:
    """从端口/管理拒绝异常提取非空、可审计的用户提示（含 reason_code 与 ACTIVE 说明）。"""
    code = getattr(error, "reason_code", None)
    reasons = getattr(error, "blocking_reasons", ()) or ()
    message = str(error).strip() or type(error).__name__
    parts: list[str] = []
    if prefix:
        parts.append(prefix)
    parts.append(message)
    if code:
        parts.append(f"原因码：{code}")
    extra_reasons = [str(item) for item in reasons if str(item).strip()]
    if extra_reasons:
        parts.append("明细：" + "、".join(extra_reasons))
    lowered = f"{code or ''} {message}".lower()
    if isinstance(error, RunRepositoryBusyError) or any(
        token in lowered for token in ("session_busy", "active_session", "lock_busy", "会话占用", "会话锁")
    ):
        parts.append("（目标存在活动测量会话或会话锁占用，界面不会绕过会话所有权）")
    elif "active" in lowered or "ACTIVE" in message:
        if "未核清" not in "".join(parts):
            parts.append("（存在未核清 ACTIVE 尝试，请先由合法会话持有者独立重整，界面不会自行关闭 ACTIVE）")
    result = "；".join(part for part in parts if part)
    return result or "操作被拒绝，原因未知"


# 管理端口与服务调用在边界处可能抛出的可预期拒绝/读取异常集合。
# 不使用宽泛 Exception（遵守静态质量门禁 BROAD_CATCH_BASELINE）。
RESUME_OPERATION_ERRORS: tuple[type[BaseException], ...] = (
    AutoTestError,
    ResumeSafetyCheckError,
    ResumeStoreError,
    RunRepositoryBusyError,
    RunRepositoryError,
    TimeoutError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    ArithmeticError,
    RuntimeError,
)


def catch_resume_operation_error(error: BaseException) -> bool:
    """辅助判断异常是否属于 UI 边界应转为非空提示的可预期异常。"""
    return isinstance(error, RESUME_OPERATION_ERRORS)


# ---------------------------------------------------------------------------
# 计划网格解析与位置/曲线投影（纯函数，不写库、不碰仪器）
# ---------------------------------------------------------------------------


def _run_config_from_payload(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        return {}
    inner = payload.get(STAGE_CONFIG_DOCUMENT_RUN_CONFIG_KEY)
    if isinstance(inner, Mapping):
        return inner
    return payload


def _plan_from_config(run_config: Mapping[str, Any]) -> Mapping[str, Any]:
    plan = run_config.get("test_plan")
    return plan if isinstance(plan, Mapping) else run_config


def _float_tuple(values: Any) -> tuple[float, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    result: list[float] = []
    for item in values:
        if isinstance(item, bool):
            continue
        try:
            number = float(item)
        except (TypeError, ValueError):
            continue
        if number == number and number not in (float("inf"), float("-inf")):
            result.append(number)
    return tuple(result)


def _config_frequencies(plan: Mapping[str, Any], run_config: Mapping[str, Any]) -> tuple[float, ...]:
    for candidate in (
        plan.get("frequencies"),
        plan.get("test_frequencies"),
        run_config.get("test_frequencies"),
        run_config.get("frequencies"),
    ):
        values = candidate.get("values") if isinstance(candidate, Mapping) else candidate
        freqs = _float_tuple(values)
        if freqs:
            return freqs
    hardware = run_config.get("hardware_config")
    if isinstance(hardware, Mapping):
        return _float_tuple(hardware.get("test_frequencies"))
    return ()


def _config_scan_plans(plan: Mapping[str, Any], run_config: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    for container in (plan, run_config):
        source = container.get("signal_source")
        source_map = source if isinstance(source, Mapping) else {}
        plans = source_map.get("power_scan_plans") or container.get("power_scan_plans")
        if isinstance(plans, (list, tuple)) and plans:
            return [item for item in plans if isinstance(item, Mapping)]
        # 兼容 1.1 单段标量写法（start_power / stop_power / step）。
        start = source_map.get("start_power", container.get("start_power"))
        stop = source_map.get("stop_power", container.get("stop_power"))
        step = source_map.get("step", source_map.get("power_step", container.get("power_step")))
        if start is not None and stop is not None and step is not None:
            return [{"start_power": start, "stop_power": stop, "step": step}]
    return []


def _config_max_input_power(plan: Mapping[str, Any], run_config: Mapping[str, Any]) -> Any:
    dut = plan.get("dut")
    dut_cfg = run_config.get("dut_config") or plan.get("dut_config")
    for candidate in (
        run_config.get("max_dut_input_power"),
        plan.get("max_dut_input_power"),
        plan.get("max_input_power"),
        dut.get("max_input_power") if isinstance(dut, Mapping) else None,
        dut_cfg.get("max_input_power") if isinstance(dut_cfg, Mapping) else None,
    ):
        if candidate is not None and not isinstance(candidate, bool):
            return candidate
    return None


def _target_power_values_from_plans(
    plans: list[Mapping[str, Any]], limit: Any
) -> tuple[float, ...]:
    from application.dto.amplifier_inputs import (
        PowerScanSchedule,
        PowerSweep,
        target_input_power_grid,
    )
    from domain.measurement.values import Decibels, PowerDbm

    if limit is None:
        return ()
    sweeps = tuple(
        PowerSweep(
            start=PowerDbm(float(item["start_power"])),
            stop=PowerDbm(float(item["stop_power"])),
            step=Decibels(float(item["step"])),
        )
        for item in plans
    )
    schedule = PowerScanSchedule(plans=sweeps)
    return tuple(
        float(entry.dbm)
        for entry in target_input_power_grid(schedule, PowerDbm(float(limit)))
    )


def planned_grid_from_config(
    stage: str,
    stage_task_id: str,
    run_config: Mapping[str, Any],
) -> PlannedMeasurementGrid:
    """从任务冻结配置正文（dict）推导计划网格，供只读下一测量位置展示与重新开始请求。

    支持正式冻结运行配置（``run_config.test_plan``）与测量服务展平配置
    （``test_frequencies`` / ``signal_source.power_scan_plans`` / ``max_dut_input_power``）。
    """
    if not isinstance(run_config, Mapping):
        raise ValueError("冻结运行配置必须是映射对象")
    run_config = _run_config_from_payload(run_config)
    plan = _plan_from_config(run_config)
    freqs = _config_frequencies(plan, run_config)
    if not freqs:
        raise ValueError(f"任务 {stage_task_id} 冻结配置缺少有效频点列表，无法确定计划网格")
    # 去重并保持顺序
    freqs = tuple(dict.fromkeys(float(f) for f in freqs))

    if stage == "cable_loss":
        paths = run_config.get("paths") or plan.get("paths") or ("path1", "path2")
        valid_paths = tuple(p for p in paths if p in ("path1", "path2"))
        return PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=freqs,
            paths=valid_paths or ("path1", "path2"),
        )

    plans = _config_scan_plans(plan, run_config)
    limit = _config_max_input_power(plan, run_config)
    powers: tuple[float, ...] = ()
    if plans and limit is not None:
        try:
            powers = _target_power_values_from_plans(plans, limit)
        except (ValueError, TypeError, KeyError, ArithmeticError, AutoTestError):
            powers = ()

    if stage == "driver_mapping":
        if not powers:
            powers = _float_tuple(run_config.get("target_inputs_dbm")) or _float_tuple(
                plan.get("target_inputs_dbm")
            )
        if not powers:
            raise ValueError(f"任务 {stage_task_id} 无法从冻结配置确定驱放目标功率网格")
        return PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=freqs,
            target_inputs_dbm=tuple(dict.fromkeys(powers)),
        )

    # amplifier
    if not powers:
        powers = _float_tuple(plan.get("power_points_dbm")) or _float_tuple(
            run_config.get("power_points_dbm")
        )
    if not powers:
        raise ValueError(f"任务 {stage_task_id} 无法从冻结配置确定主功放功率点网格")
    return PlannedMeasurementGrid(
        stage_task_id=stage_task_id,
        stage=stage,
        frequencies=freqs,
        power_points_dbm=tuple(dict.fromkeys(powers)),
    )


def _next_round_for(detail: ResumeTaskDetail) -> int:
    summary = detail.summary
    progress_round = int(summary.progress.scan_round)
    triggered = summary.protection.triggered_round if summary.protection is not None else None
    values = [
        progress_round,
        int(triggered or 0),
        *[int(r.scan_round) for r in detail.rounds],
        *[int(p.point.scan_round) for p in detail.points],
    ]
    return max(values + [0]) + 1


def effective_completion_markers(
    detail: ResumeTaskDetail,
    grid: PlannedMeasurementGrid | None,
) -> CompletionMarkers:
    """合并 ``summary.progress.markers`` 与已提交点事实，生成用于只读位置推算的标记。

    端口返回的真实摘要本身同事务一致；合并只是防御替身/精简 DTO 漏填标记时
    仍能给出与已提交点一致的已保存/下一位置，不修改任何持久状态。
    """
    base = detail.summary.progress.markers
    round_no = max(int(base.scan_round), 1)
    if detail.summary.stage == "cable_loss":
        pairs = {(str(p), float(f)) for p, f in base.completed_path_frequencies}
        for item in detail.points:
            if item.is_counted_valid_point and item.point.path in ("path1", "path2"):
                pairs.add((str(item.point.path), float(item.point.frequency_ghz)))
        grid_freqs = list(grid.frequencies) if grid is not None else sorted({f for _, f in pairs})
        paths = list(base.completed_paths)
        for path in ("path1", "path2"):
            path_freqs = {f for p, f in pairs if p == path}
            if grid_freqs and all(f in path_freqs for f in grid_freqs) and path not in paths:
                paths.append(path)
        return CompletionMarkers(
            stage_task_id=detail.summary.stage_task_id,
            scan_round=round_no,
            completed_paths=tuple(paths),
            completed_path_frequencies=tuple(sorted(pairs, key=lambda kv: (kv[0], kv[1]))),
        )
    if detail.summary.stage == "driver_mapping":
        targets = {(float(f), float(t)) for f, t in base.completed_target_points}
        for item in detail.points:
            if item.point.kind == POINT_KIND_TARGET and item.is_counted_valid_point and item.point.target_input_dbm is not None:
                targets.add((float(item.point.frequency_ghz), float(item.point.target_input_dbm)))
        freqs = list(dict.fromkeys(float(f) for f in base.completed_frequencies))
        for item in detail.rounds:
            if item.status is ScanRoundStatus.COMPLETED and not item.protection_triggered:
                for pt in detail.points:
                    f = float(pt.point.frequency_ghz)
                    if int(pt.point.scan_round) == int(item.scan_round) and f not in freqs:
                        freqs.append(f)
        return CompletionMarkers(
            stage_task_id=detail.summary.stage_task_id,
            scan_round=round_no,
            completed_frequencies=tuple(freqs),
            completed_target_points=tuple(sorted(targets)),
        )
    freqs = list(dict.fromkeys(float(f) for f in (*base.completed_frequencies, *detail.summary.progress.valid_frequencies)))
    for item in detail.rounds:
        if item.status is ScanRoundStatus.COMPLETED and not item.protection_triggered:
            for pt in detail.points:
                f = float(pt.point.frequency_ghz)
                if int(pt.point.scan_round) == int(item.scan_round) and f not in freqs:
                    freqs.append(f)
    return CompletionMarkers(
        stage_task_id=detail.summary.stage_task_id,
        scan_round=round_no,
        completed_frequencies=tuple(freqs),
    )


def compute_next_start_position(
    detail: ResumeTaskDetail,
    *,
    grid: PlannedMeasurementGrid | None = None,
) -> ResumeStartPosition | None:
    """纯展示用下一测量位置推算（不写库、不替代 S3.2 租约内授权）。

    保护仍阻断时不返回可续测起点（由 UI 标明保护阻断原因）；保护已由操作者清除后
    与 ``determine_resume_start`` 一样回到触发频点起点重扫。
    """
    summary = detail.summary
    stage_task_id = summary.stage_task_id
    stage = summary.stage
    protection = summary.protection
    if protection is not None and protection.blocks_resume:
        return None
    if summary.resume_state in (
        ResumeLifecycleState.MEASUREMENT_COMPLETE,
        ResumeLifecycleState.DELETED,
    ) or summary.delivery_status is not TaskDeliveryStatus.MEASURING:
        return None

    resolved_grid = grid
    if resolved_grid is None:
        return None

    next_round = _next_round_for(detail)
    try:
        markers = effective_completion_markers(detail, resolved_grid)
        if stage == "driver_mapping":
            # 与 S2.3 服务/安全门一致：结合正式映射闭合轮与进度标记跳过已完成频点。
            grid_freq_set = {float(x) for x in resolved_grid.frequencies}
            completed_freqs: set[float] = {
                float(f)
                for f in markers.completed_frequencies
                if float(f) in grid_freq_set
            }
            try:
                completed_rounds = select_driver_mapping_formal_rounds(
                    detail.rounds,
                    detail.points,
                    resolved_grid,
                    require_all_frequencies=False,
                )
                completed_freqs.update(float(value) for value in completed_rounds)
            except (ResumeContractError, ValueError, TypeError, KeyError):
                pass
            pending = [
                float(freq)
                for freq in resolved_grid.frequencies
                if float(freq) not in completed_freqs
            ]
            if not pending or not resolved_grid.target_inputs_dbm:
                return None
            if protection is not None and protection.triggered and protection.operator_cleared:
                trig = protection.triggered_point
                if trig is None or float(trig.frequency_ghz) != pending[0] or protection.blocks_resume:
                    return None
                next_round = max(
                    next_round,
                    int(protection.triggered_round or 0) + 1,
                    int(trig.scan_round) + 1,
                )
                return ResumeStartPosition(
                    stage_task_id=stage_task_id,
                    stage=stage,
                    scan_round=next_round,
                    path=None,
                    frequency_ghz=pending[0],
                    power_dbm=None,
                    target_input_dbm=float(resolved_grid.target_inputs_dbm[0]),
                    reason="protection_rescan",
                )
            return ResumeStartPosition(
                stage_task_id=stage_task_id,
                stage=stage,
                scan_round=next_round,
                path=None,
                frequency_ghz=pending[0],
                power_dbm=None,
                target_input_dbm=float(resolved_grid.target_inputs_dbm[0]),
                reason="unfinished_frequency_group",
            )
        if stage == "amplifier":
            grid_freq_set = {float(f) for f in resolved_grid.frequencies}
            closed = {
                float(value)
                for value in summary.progress.valid_frequencies
                if float(value) in grid_freq_set
            }
            closed.update(
                float(freq)
                for freq in markers.completed_frequencies
                if float(freq) in grid_freq_set
            )
            pending = [
                float(freq)
                for freq in resolved_grid.frequencies
                if float(freq) not in closed
            ]
            if protection is not None and protection.triggered and protection.operator_cleared:
                trig = protection.triggered_point
                if trig is None:
                    return None
                freq_val = float(trig.frequency_ghz)
                next_round = max(
                    next_round,
                    int(protection.triggered_round or 0) + 1,
                    int(trig.scan_round) + 1,
                )
                return ResumeStartPosition(
                    stage_task_id=stage_task_id,
                    stage=stage,
                    scan_round=next_round,
                    path=None,
                    frequency_ghz=freq_val,
                    power_dbm=float(resolved_grid.power_points_dbm[0]),
                    target_input_dbm=None,
                    reason="protection_rescan",
                )
            if not pending:
                return None
            return ResumeStartPosition(
                stage_task_id=stage_task_id,
                stage=stage,
                scan_round=next_round,
                path=None,
                frequency_ghz=pending[0],
                power_dbm=float(resolved_grid.power_points_dbm[0]),
                target_input_dbm=None,
                reason="unfinished_frequency",
            )
        return determine_resume_start(
            stage_task_id,
            resolved_grid,
            markers,
            next_scan_round=next_round,
            protection=protection,
        )
    except (ResumeContractError, ValueError, TypeError, KeyError):
        return None


def find_frozen_reference(
    detail: ResumeTaskDetail,
    kind: FrozenDocumentKind,
) -> Any | None:
    for ref in detail.frozen_documents:
        if ref.kind is kind:
            return ref
    return None


def _fmt_num(value: Any) -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.4f}".rstrip("0").rstrip(".")


def path_display_text(path: str | None) -> str:
    if path == "path1":
        return "路径 1（path1）"
    if path == "path2":
        return "路径 2（path2）"
    return path or "—"


def describe_position(point: Any, *, stage: str) -> str:
    """把 ``LogicalPointIdentity`` 或 ``ResumeStartPosition`` 渲染为中文位置说明。"""
    if point is None:
        return "无（尚无已提交点或已完成全部计划）"
    freq = f"{_fmt_num(getattr(point, 'frequency_ghz', None))} GHz"
    rnd = getattr(point, "scan_round", None)
    round_text = f"第 {rnd} 轮，" if rnd is not None else ""
    if stage == "cable_loss":
        return f"{path_display_text(getattr(point, 'path', None))}，频点 {freq}（{round_text}已完成坐标）"
    if stage == "driver_mapping":
        target = getattr(point, "target_input_dbm", None)
        target_text = f"，目标输入功率 {_fmt_num(target)} dBm" if target is not None else ""
        return f"频点 {freq}{target_text}（{round_text}下一组探测起点）"
    power = getattr(point, "power_dbm", None)
    power_text = f"，功率点 {_fmt_num(power)} dBm" if power is not None else ""
    return f"频点 {freq}{power_text}（{round_text}首个计划功率点）"


def describe_last_committed(detail: ResumeTaskDetail) -> str:
    last = detail.summary.progress.last_committed
    stage = detail.summary.stage
    if last is not None and last.point is not None:
        freq = f"{_fmt_num(last.point.frequency_ghz)} GHz"
        scan_round = last.scan_round
        prefix = f"第 {scan_round} 轮 · 有效点 {last.valid_points} 个 · "
        if stage == "cable_loss":
            path = path_display_text(last.point.path)
            return f"{prefix}已保存位置：{path}，最后提交频点 {freq}"
        if stage == "driver_mapping":
            return (
                f"{prefix}已保存位置：频点 {freq}，"
                f"最后提交目标 {_fmt_num(last.point.target_input_dbm)} dBm"
            )
        return (
            f"{prefix}已保存位置：频点 {freq}，"
            f"最后提交功率点 {_fmt_num(last.point.power_dbm)} dBm"
        )
    # 没有 last_committed 记录时，从已提交点或进度快照给出可核查位置。
    counted = [p for p in detail.points if p.is_counted_valid_point]
    if counted:
        last_point = counted[-1].point
        return "已保存位置：" + describe_position(last_point, stage=stage)
    progress = detail.summary.progress
    if progress.valid_frequencies:
        last_freq = progress.valid_frequencies[-1]
        return f"已保存位置：已完成频点至 {_fmt_num(last_freq)} GHz（有效点 {progress.committed_valid_points} 个）"
    return f"已保存位置：尚无已提交点（有效点 {progress.committed_valid_points} 个，最后成功提交以事务快照为准）"


def describe_next_position(
    next_start: ResumeStartPosition | None,
    summary: ResumeTaskSummary,
    *,
    grid: PlannedMeasurementGrid | None = None,
) -> str:
    if summary.protection is not None and summary.protection.blocks_resume:
        reason = summary.protection.trigger_reason or "功率保护触发原因尚未排除"
        trig = summary.protection.triggered_point
        trig_text = (
            f"，排除并经安全门通过后将重扫触发频点 {_fmt_num(trig.frequency_ghz)} GHz 起点"
            if trig is not None
            else ""
        )
        return f"保护阻断，不能直接续测（{reason}）{trig_text}"
    if next_start is None:
        if summary.progress.planned_points_total > 0 and summary.progress.all_planned_points_valid:
            return "即将开始测量位置：全部计划有效点已提交（无剩余待测点，等待交付/发布流程）"
        return "下一测量位置：暂不可确定（需结合安全门核对计划网格与保护清除状态）"
    stage = summary.stage
    freq = f"{_fmt_num(next_start.frequency_ghz)} GHz"
    freq_idx = _freq_index(grid, next_start.frequency_ghz)
    ordinal = f"第 {freq_idx + 1} 个计划频点" if grid is not None else ""
    if stage == "cable_loss":
        return (
            f"即将开始测量位置（下一测量起点）：{path_display_text(next_start.path)}，"
            f"{ordinal}首个未完成频点 {freq}（从该路径首个未完成频点继续）"
        )
    if stage == "driver_mapping":
        return (
            f"即将开始测量位置（下一测量起点）：{ordinal}频点 {freq}，"
            f"从目标输入功率 {_fmt_num(next_start.target_input_dbm)} dBm 起重新执行整组探测与目标映射"
        )
    skip_text = f"跳过前 {freq_idx} 个已完成频点，" if freq_idx > 0 else ""
    return (
        f"即将开始测量位置（下一测量起点）：{skip_text}{ordinal}（频点 {freq}）"
        f"从第 1 个（首个）计划功率点 {_fmt_num(next_start.power_dbm)} dBm 重新扫描整频点"
    )


def describe_interruption(interruption: Any | None) -> str:
    """上次中断信息（原因/时间，异常未知如实标明）。"""
    if interruption is None:
        return "上次中断信息：无已记录中断（任务尚未中断或无新关闭尝试）"
    if interruption.reason_known:
        reason = interruption_kind_label(interruption.kind)
    else:
        reason = "原因未知（按异常中断处理，未确认为正常退出）"
    if interruption.abnormal and interruption.reason_known and interruption.kind not in (
        InterruptionKind.ABNORMAL_EXIT,
        InterruptionKind.COMMUNICATION_ERROR,
        InterruptionKind.WRITE_FAILURE,
        InterruptionKind.PROTECTION_TRIGGERED,
    ):
        reason += "（异常中断）"
    when = format_utc_time(interruption.interrupted_at, known=interruption.time_known)
    time_part = f"中断时间：{when}" if interruption.time_known else "中断时间：未知（time_known=False）"
    return f"上次中断信息：原因：{reason}；{time_part}；尝试 #{interruption.attempt_id}"


# ---------------------------------------------------------------------------
# 已测曲线/表格投影与冻结配置/校准恢复载荷
# ---------------------------------------------------------------------------


def _round_priority_for_points(
    detail: ResumeTaskDetail,
    grid: PlannedMeasurementGrid | None,
) -> tuple[int, ...]:
    all_rounds = {
        int(p.point.scan_round) for p in detail.points
    } | {int(r.scan_round) for r in detail.rounds}
    if grid is not None and detail.summary.stage == "amplifier":
        try:
            selected_amp = select_amplifier_progress_rounds(
                detail.rounds, detail.points, grid
            )
            if isinstance(selected_amp, Mapping) and selected_amp:
                chosen = {int(r.scan_round) for r in selected_amp.values()}
                # 未完成频点的部分轮次也保留用于查看（如主功放 68 频点已存 30/50 点），
                # 但已闭合频点的旧部分轮点不在表格中重复出现。
                max_round = max(all_rounds | {1})
                return tuple(sorted(all_rounds | {max_round, *chosen})) or (max_round,)
        except (ResumeContractError, ValueError, TypeError, KeyError, AttributeError):
            pass
    max_round = max(
        list(all_rounds) + [int(detail.summary.progress.scan_round), 1]
    )
    return (max_round,)


def build_resume_projection(
    detail: ResumeTaskDetail,
    *,
    config_document: FrozenDocument | None = None,
    calibration_document: FrozenDocument | None = None,
    current_config_sha256: str | None = None,
) -> "ResumeTaskProjection":
    """把只读 ``ResumeTaskDetail`` 投影成界面可消费的恢复视图（纯计算）。"""
    summary = detail.summary
    stage = summary.stage
    run_config: Mapping[str, Any] = {}
    config_doc = config_document
    config_ref = find_frozen_reference(detail, FrozenDocumentKind.CONFIG)
    config_bytes = config_doc.body if config_doc is not None else b""
    config_sha = (
        hashlib.sha256(config_bytes).hexdigest()
        if config_bytes
        else (config_ref.sha256 if config_ref is not None else summary.frozen_config_sha256)
    )
    config_summary = f"冻结配置 SHA-256：{config_sha}（{len(config_bytes)} 字节，恢复原配置权威正文）"
    if config_bytes:
        try:
            decoded = json.loads(config_bytes.decode("utf-8"))
            run_config = _run_config_from_payload(decoded)
        except (UnicodeDecodeError, ValueError, TypeError):
            run_config = {}

    cal_doc = calibration_document
    cal_ref = find_frozen_reference(detail, FrozenDocumentKind.CALIBRATION)
    cal_bytes = cal_doc.body if cal_doc is not None else b""
    cal_sha = (
        hashlib.sha256(cal_bytes).hexdigest()
        if cal_bytes
        else (
            cal_ref.sha256
            if cal_ref is not None
            else summary.frozen_calibration_sha256
        )
    )
    cal_summary = (
        f"冻结校准正文 SHA-256：{cal_sha}（{len(cal_bytes)} 字节，来自任务副本）"
        if cal_sha
        else "本阶段无独立冻结校准正文（线损测量无需上游校准）"
    )

    grid: PlannedMeasurementGrid | None = None
    if run_config:
        try:
            grid = planned_grid_from_config(stage, summary.stage_task_id, run_config)
        except (ValueError, TypeError, KeyError):
            grid = None

    next_start = compute_next_start_position(detail, grid=grid)
    progress = summary.progress
    planned_total = progress.planned_points_total or (grid.planned_points_total if grid else 0)
    done = progress.committed_valid_points
    percent = (100.0 * done / planned_total) if planned_total > 0 else 0.0

    path_freq_text: str
    current_path_text: str
    current_freq_text: str
    power_point_text: str
    saved_power_text: str
    next_power_text: str

    saved_point = progress.last_committed.point if progress.last_committed is not None else None
    if stage == "cable_loss":
        saved_path = saved_point.path if saved_point is not None else None
        next_path = next_start.path if next_start is not None else None
        current_path_text = (
            f"当前路径：{path_display_text(next_path or saved_path)}"
            + (f"（下一测量路径：{path_display_text(next_path)}）" if next_path else "")
        )
        saved_freq = saved_point.frequency_ghz if saved_point is not None else (
            progress.valid_frequencies[-1] if progress.valid_frequencies else None
        )
        next_freq = next_start.frequency_ghz if next_start is not None else None
        current_freq_text = (
            f"已保存频点：{_fmt_num(saved_freq)} GHz；下一频点："
            + (f"{_fmt_num(next_freq)} GHz" if next_freq is not None else "—")
        )
        path_freq_text = f"线损路径与频点：{current_path_text}；{current_freq_text}"
        saved_power_text = "功率点位置：线损按路径×频点适用边界显示（无功率点网格）"
        next_power_text = "下一功率点位置：线损不适用功率点（按路径与频点定位）"
        power_point_text = f"{saved_power_text}；{next_power_text}"
    elif stage == "driver_mapping":
        saved_freq = saved_point.frequency_ghz if saved_point is not None else (
            progress.valid_frequencies[-1] if progress.valid_frequencies else None
        )
        next_freq = next_start.frequency_ghz if next_start is not None else None
        current_freq_text = (
            f"驱放当前频点：{_fmt_num(next_freq if next_freq is not None else saved_freq)} GHz"
            f"（已保存频点：{_fmt_num(saved_freq)} GHz）"
        )
        path_freq_text = f"驱放频点：{current_freq_text}"
        saved_t = saved_point.target_input_dbm if saved_point is not None else None
        next_t = next_start.target_input_dbm if next_start is not None else None
        saved_power_text = f"已保存目标位置：{_fmt_num(saved_t)} dBm（整频点重扫组内坐标）"
        next_power_text = f"下一目标探测起点：{_fmt_num(next_t)} dBm（驱放重扫当前中断频点整组目标）"
        power_point_text = f"{saved_power_text}；{next_power_text}"
    else:
        saved_freq = saved_point.frequency_ghz if saved_point is not None else (
            progress.valid_frequencies[-1] if progress.valid_frequencies else None
        )
        next_freq = next_start.frequency_ghz if next_start is not None else None
        current_freq_text = (
            f"主功放当前频点：{_fmt_num(next_freq if next_freq is not None else saved_freq)} GHz"
            f"（已保存频点：{_fmt_num(saved_freq)} GHz）"
        )
        path_freq_text = current_freq_text
        # 当前功率点（中断频点本次已保存到最后一个功率点）与续测起点计划功率点分开标注。
        current_freq_for_count = (
            next_freq
            if next_freq is not None
            else (float(saved_point.frequency_ghz) if saved_point is not None else None)
        )
        committed_at_current = [
            float(p.point.power_dbm)
            for p in detail.points
            if p.point.kind == POINT_KIND_TARGET
            and p.point.power_dbm is not None
            and p.is_valid_measured_point
            and current_freq_for_count is not None
            and float(p.point.frequency_ghz) == float(current_freq_for_count)
            and int(p.point.scan_round) == (
                next_start.scan_round - 1 if next_start is not None else progress.scan_round
            )
        ]
        planned_count = len(grid.power_points_dbm) if grid is not None else 0
        if not committed_at_current and next_freq is not None and detail.points:
            committed_at_current = [
                float(p.point.power_dbm)
                for p in detail.points
                if p.point.kind == POINT_KIND_TARGET
                and p.point.power_dbm is not None
                and p.is_valid_measured_point
                and float(p.point.frequency_ghz) == float(next_freq)
            ]
        saved_in_freq_count = len(set(committed_at_current))
        saved_power = (
            float(saved_point.power_dbm)
            if saved_point is not None and saved_point.power_dbm is not None
            else (max(set(committed_at_current)) if committed_at_current else None)
        )
        next_power = next_start.power_dbm if next_start is not None else (
            grid.power_points_dbm[0] if grid is not None and grid.power_points_dbm else None
        )
        saved_power_text = (
            f"当前/已保存功率点：{_fmt_num(saved_power)} dBm"
            f"（中断频点已保存 {saved_in_freq_count}/{planned_count or '—'} 个计划功率点）"
        )
        next_power_text = (
            f"下一计划功率点（续测重扫首个计划功率点）：{_fmt_num(next_power)} dBm"
            f"（频点 {_fmt_num(next_freq)} GHz 第 1 个功率点，跳过前 {int(_freq_index(grid, next_freq))} 个已完成频点）"
            if next_power is not None and next_freq is not None
            else "下一计划功率点：—（全部计划点已闭合或受保护阻断）"
        )
        power_point_text = f"功率点位置：{saved_power_text}；{next_power_text}"

    columns, rows, series, current_rows = _project_points(detail, stage=stage, grid=grid, next_start=next_start)
    saved_pos_text = describe_last_committed(detail)
    next_pos_text = describe_next_position(next_start, summary, grid=grid)
    interruption_text = describe_interruption(summary.last_interruption)

    config_changed = (
        current_config_sha256 is not None and current_config_sha256 != summary.frozen_config_sha256
    )

    return ResumeTaskProjection(
        stage_task_id=summary.stage_task_id,
        run_id=summary.run_id,
        stage=stage,
        summary=summary,
        detail=detail,
        config_document=config_doc,
        calibration_document=cal_doc,
        frozen_config_sha256=summary.frozen_config_sha256,
        config_body=config_bytes,
        frozen_calibration_sha256=cal_sha,
        calibration_body=cal_bytes,
        config_summary=config_summary,
        calibration_summary=cal_summary,
        progress_text=f"整体进度：{done}/{planned_total} 有效点（{percent:.1f}%）· 扫描轮次 {progress.scan_round}",
        progress_fraction=(min(1.0, done / planned_total) if planned_total > 0 else 0.0),
        saved_position_text=saved_pos_text,
        next_position_text=next_pos_text,
        position_text=(
            f"{saved_pos_text}\n{next_pos_text}\n"
            f"{path_freq_text}\n{power_point_text}\n{interruption_text}"
        ),
        path_and_frequency_text=path_freq_text,
        power_point_text=power_point_text,
        current_path_text=current_path_text if stage == "cable_loss" else "",
        current_frequency_text=current_freq_text,
        interruption_text=interruption_text,
        next_start=next_start,
        grid=grid,
        columns=columns,
        rows=tuple(rows),
        current_frequency_rows=tuple(current_rows),
        series=series,
        config_changed_observed=bool(config_changed),
        config_action=CONFIG_ACTION_RESTORE_FROZEN if config_changed else CONFIG_ACTION_NONE,
    )


def _freq_index(grid: PlannedMeasurementGrid | None, freq: float | None) -> int:
    if grid is None or freq is None:
        return 0
    for index, planned in enumerate(grid.frequencies):
        if abs(float(planned) - float(freq)) < 1e-9:
            return index
    return 0


def _pick(values: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in values and values[key] is not None:
            return values[key]
    return default


def _project_points(
    detail: ResumeTaskDetail,
    *,
    stage: str,
    grid: PlannedMeasurementGrid | None,
    next_start: ResumeStartPosition | None = None,
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...], dict[str, list[float]], tuple[tuple[str, ...], ...]]:
    """把已提交点投影成表格行与曲线序列。

    返回 ``(columns, all_rows, series, focus_frequency_rows)``：
    - ``all_rows``：恢复后全部有效已测点（按频点选中轮去重，不重复计数旧部分轮）；
    - ``focus_frequency_rows``：当前待续测/浏览频点的曲线表行（如主功放第 68 频点的 30 点），
      对应既有结果页按频点浏览的曲线展示口径。
    """
    rounds_order = _round_priority_for_points(detail, grid)
    allowed_rounds = set(rounds_order)

    if stage == "cable_loss":
        columns = ("路径", "频点 (GHz)", "线损/读数 (dB)", "扫描轮次", "状态")
        by_path_freq: dict[tuple[str, float], tuple[str, ...]] = {}
        # 按轮次顺序写：后轮覆盖前轮同一 (path, freq) 位置，不重复计数。
        sorted_points = sorted(
            (p for p in detail.points if p.point.path in ("path1", "path2") and p.is_valid_measured_point),
            key=lambda p: (int(p.point.scan_round), 0 if p.point.path == "path1" else 1, p.point.frequency_ghz),
        )
        for item in sorted_points:
            pt = item.point
            values = item.values
            raw_loss = _pick(
                values,
                "loss_db",
                "cable_loss_db",
                "attenuation_db",
                f"{pt.path}_loss",
                "loss",
                "raw_dbm",
            )
            by_path_freq[(str(pt.path), float(pt.frequency_ghz))] = (
                path_display_text(pt.path),
                f"{float(pt.frequency_ghz):.4f}",
                _fmt_num(raw_loss),
                str(pt.scan_round),
                "有效已提交",
            )
        rows = tuple(
            by_path_freq[key]
            for key in sorted(by_path_freq.keys(), key=lambda k: (k[0], k[1]))
        )
        series: dict[str, list[float]] = {
            "path1_x": [], "path1_y": [], "path2_x": [], "path2_y": [],
        }
        for (path_key, freq), row in sorted(by_path_freq.items()):
            try:
                y = float(row[2])
            except ValueError:
                continue
            series[f"{path_key}_x"].append(freq)
            series[f"{path_key}_y"].append(y)
        focus_path = next_start.path if next_start is not None and next_start.path else "path1"
        focus_rows = tuple(r for (p_key, _f), r in sorted(by_path_freq.items()) if p_key == focus_path)
        return columns, rows, series, focus_rows

    if stage == "driver_mapping":
        columns = ("频点 (GHz)", "类型", "源功率 (dBm)", "输出/目标 (dBm)", "增益 (dB)", "轮次")
        raw_rows: list[tuple[str, ...]] = []
        target_rows: dict[tuple[float, float], tuple[str, ...]] = {}
        target_round: dict[tuple[float, float], int] = {}
        ordered_points = sorted(
            detail.points,
            key=lambda p: (int(p.point.scan_round), p.point.frequency_ghz, float(p.point.source_power_dbm if p.point.source_power_dbm is not None else (p.point.target_input_dbm or 0.0))),
        )
        seen_raw: set[tuple[float, float, int]] = set()
        for item in ordered_points:
            if not item.is_valid_measured_point:
                continue
            pt = item.point
            v = item.values
            rnd = int(pt.scan_round)
            if pt.kind == POINT_KIND_DRIVER_RAW:
                key = (float(pt.frequency_ghz), float(pt.source_power_dbm or 0.0), rnd)
                if key in seen_raw:
                    continue
                seen_raw.add(key)
                # 若同一频点在更晚轮次重新探测，只展示最新轮的探测行，避免重扫残留重复。
                raw_rows.append((
                    f"{pt.frequency_ghz:.4f}",
                    f"原始探测(第{rnd}轮)",
                    _fmt_num(_pick(v, "source_power_dbm", "source_power", "input_power_sg", default=pt.source_power_dbm)),
                    _fmt_num(_pick(v, "driver_output_power_dbm", "output_power_dbm", "output_power_driver", "output_dbm")),
                    _fmt_num(_pick(v, "gain_db", "gain")),
                    str(rnd),
                ))
            else:
                freq = float(pt.frequency_ghz)
                tgt = float(pt.target_input_dbm or 0.0)
                out = _pick(v, "driver_output_power_dbm", "output_power_dbm", "output_power_driver", "output_dbm")
                gain = _pick(v, "gain_db", "gain")
                previous_round = target_round.get((freq, tgt))
                if previous_round is None or rnd >= previous_round:
                    target_round[(freq, tgt)] = rnd
                    target_rows[(freq, tgt)] = (
                        f"{freq:.4f}",
                        f"目标 {_fmt_num(tgt)} dBm",
                        _fmt_num(_pick(v, "source_power_dbm", "input_power_sg")),
                        _fmt_num(out),
                        _fmt_num(gain),
                        str(rnd),
                    )
        focus_freq = (
            next_start.frequency_ghz
            if next_start is not None
            else (float(detail.summary.progress.valid_frequencies[-1]) if detail.summary.progress.valid_frequencies else None)
        )
        rows = (*target_rows.values(), *raw_rows)
        focus_rows = tuple(r for r in target_rows.values() if focus_freq is None or abs(float(r[0]) - float(focus_freq)) < 1e-9)
        if not focus_rows:
            focus_rows = tuple(r for r in rows if focus_freq is not None and abs(float(r[0]) - float(focus_freq)) < 1e-9)
        series_x: list[float] = []
        series_y: list[float] = []
        for key in sorted(target_rows):
            row = target_rows[key]
            try:
                series_x.append(key[1])
                series_y.append(float(row[3]))
            except ValueError:
                continue
        return columns, tuple(rows), {"x": series_x, "y": series_y}, focus_rows

    # amplifier: 优先用与存储一致的进度并集（每频点只取选中轮），回退到每 (freq, power) 最新轮。
    columns = ("频点 (GHz)", "计划功率点 (dBm)", "DUT 输入 (dBm)", "DUT 输出 (dBm)", "增益 (dB)", "效率 (%)", "轮次")
    selected_items: list[Any] | None = None
    if grid is not None:
        try:
            selected_items = list(
                amplifier_progress_union_points(detail.rounds, detail.points, grid)
            )
        except (ResumeContractError, ValueError, TypeError, KeyError):
            selected_items = None

    amp_by_key: dict[tuple[float, float], tuple[int, tuple[str, ...]]] = {}
    if selected_items:
        iterable = list(selected_items)
    else:
        # 回退：按每个频点最新有点且非保护中止轮次取已提交有效点（兼容精简替身不带 rounds）。
        protected_rounds = {
            int(r.scan_round)
            for r in detail.rounds
            if r.status is ScanRoundStatus.PROTECTION_ABORTED or r.protection_triggered
        }
        rounds_by_freq: dict[float, set[int]] = {}
        for item in detail.points:
            if not item.is_valid_measured_point or item.point.kind != POINT_KIND_TARGET:
                continue
            if int(item.point.scan_round) in protected_rounds:
                continue
            f = float(item.point.frequency_ghz)
            rounds_by_freq.setdefault(f, set()).add(int(item.point.scan_round))
        chosen_rounds = {f: max(rs) for f, rs in rounds_by_freq.items() if rs}
        iterable = []
        for item in sorted(
            detail.points,
            key=lambda it: (float(it.point.frequency_ghz), float(it.point.power_dbm or 0.0)),
        ):
            if not item.is_valid_measured_point or item.point.kind != POINT_KIND_TARGET:
                continue
            f = float(item.point.frequency_ghz)
            if int(item.point.scan_round) != chosen_rounds.get(f):
                continue
            iterable.append(item)

    for item in iterable:
        pt = item.point
        v = item.values
        freq = float(pt.frequency_ghz)
        power = float(pt.power_dbm if pt.power_dbm is not None else v.get("target_input_power_dbm", 0.0))
        rnd = int(pt.scan_round)
        input_dut = _pick(v, "input_power_dut_dbm", "input_power_dut", default=power)
        row = (
            f"{freq:.4f}",
            _fmt_num(power),
            _fmt_num(input_dut),
            _fmt_num(_pick(v, "output_power_dut_dbm", "output_power_dut", "output_power_dbm")),
            _fmt_num(_pick(v, "gain_db", "gain")),
            _fmt_num(_pick(v, "efficiency_percent", "efficiency", "efficiency_pct")),
            str(rnd),
        )
        amp_by_key[(freq, power)] = (rnd, row)
    ordered_keys = sorted(amp_by_key)
    rows = tuple(amp_by_key[key][1] for key in ordered_keys)

    focus_freq: float | None
    if next_start is not None:
        focus_freq = float(next_start.frequency_ghz)
    elif detail.summary.progress.valid_frequencies:
        focus_freq = float(detail.summary.progress.valid_frequencies[-1])
    elif rows:
        focus_freq = float(rows[-1][0])
    else:
        focus_freq = None
    focus_rows = tuple(r for r in rows if focus_freq is not None and abs(float(r[0]) - focus_freq) < 1e-9)

    focus_xs = [float(r[2]) for r in focus_rows if r[2] != "—"]
    focus_outs = [float(r[3]) for r in focus_rows if r[3] != "—"]
    focus_gains = [float(r[4]) for r in focus_rows if r[4] != "—"]
    all_gains = [float(r[4]) for r in rows if r[4] != "—"]
    series = {
        "sweep_input_power_dut": focus_xs,
        "sweep_output_power_dut": focus_outs,
        "sweep_gain": focus_gains,
        "all_gain": all_gains,
        "frequencies": list(dict.fromkeys(float(r[0]) for r in rows)),
    }
    return columns, rows, series, focus_rows


@dataclass(frozen=True)
class ResumeTaskProjection:
    """加载未完成阶段任务后的完整只读展示投影。"""

    stage_task_id: str
    run_id: str
    stage: str
    summary: ResumeTaskSummary
    detail: ResumeTaskDetail
    config_document: FrozenDocument | None
    calibration_document: FrozenDocument | None
    frozen_config_sha256: str
    config_body: bytes
    frozen_calibration_sha256: str | None
    calibration_body: bytes
    config_summary: str
    calibration_summary: str
    progress_text: str
    progress_fraction: float
    saved_position_text: str
    next_position_text: str
    position_text: str
    path_and_frequency_text: str
    power_point_text: str
    current_path_text: str
    current_frequency_text: str
    interruption_text: str
    next_start: ResumeStartPosition | None
    grid: PlannedMeasurementGrid | None
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    current_frequency_rows: tuple[tuple[str, ...], ...] = ()
    series: Mapping[str, list[float]] = field(default_factory=dict)
    config_changed_observed: bool = False
    config_action: str | None = CONFIG_ACTION_NONE

    def to_detail_map(self) -> dict[str, Any]:
        """供 QML / 视图直接消费的 QVariantMap 字典（无 Qt 依赖）。"""
        return {
            "stageTaskId": self.stage_task_id,
            "runId": self.run_id,
            "stage": self.stage,
            "stageLabel": stage_label_for(self.stage),
            "displayName": self.summary.display_name or f"{stage_label_for(self.stage)}阶段任务",
            "deliveryStatus": self.summary.delivery_status.value,
            "deliveryLabel": delivery_label_for(self.summary.delivery_status),
            "resumeState": self.summary.resume_state.value,
            "lifecycleLabel": lifecycle_label_for(self.summary.resume_state),
            "progressText": self.progress_text,
            "progressValue": float(self.progress_fraction),
            "progressPercent": float(self.progress_fraction) * 100.0,
            "committedValidPoints": int(self.summary.progress.committed_valid_points),
            "plannedPointsTotal": int(self.summary.progress.planned_points_total),
            "savedPositionText": self.saved_position_text,
            "nextPositionText": self.next_position_text,
            "positionText": self.position_text,
            "pathAndFrequencyText": self.path_and_frequency_text,
            "powerPointText": self.power_point_text,
            "currentPathText": self.current_path_text,
            "currentFrequencyText": self.current_frequency_text,
            "currentFrequencyGhz": (
                float(self.next_start.frequency_ghz)
                if self.next_start is not None
                else (
                    float(self.summary.progress.last_committed.point.frequency_ghz)
                    if self.summary.progress.last_committed is not None
                    and self.summary.progress.last_committed.point is not None
                    else (float(self.rows[0][0 if self.stage != "cable_loss" else 1]) if self.rows else 0.0)
                )
            ),
            "interruptionText": self.interruption_text,
            "configSummary": self.config_summary,
            "calibrationSummary": self.calibration_summary,
            "configSha256": self.frozen_config_sha256,
            "calibrationSha256": self.frozen_calibration_sha256 or "",
            "configChanged": bool(self.config_changed_observed),
            "configAction": self.config_action or "",
            "columns": list(self.columns),
            "rows": [list(row) for row in self.rows],
            "currentRows": [list(row) for row in self.current_frequency_rows],
            "series": {key: list(value) for key, value in self.series.items()},
        }


# ---------------------------------------------------------------------------
# 列表项投影与管理 ViewModel
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResumeListItem:
    """列表中一个阶段任务的只读展示项。"""

    summary: ResumeTaskSummary
    can_delete: bool
    can_rename: bool
    delete_disabled_reason: str
    rename_disabled_reason: str
    name_text: str
    type_text: str
    progress_text: str
    interruption_text: str
    status_text: str
    identity_text: str

    @classmethod
    def from_summary(cls, summary: ResumeTaskSummary) -> "ResumeListItem":
        name = summary.display_name or f"{stage_label_for(summary.stage)}（{summary.stage}）"
        progress = summary.progress
        planned = progress.planned_points_total
        percent = (100.0 * progress.committed_valid_points / planned) if planned > 0 else 0.0
        progress_text = f"{progress.committed_valid_points}/{planned}（{percent:.1f}%）"
        if summary.last_interruption is not None:
            kind_text = (
                interruption_kind_label(summary.last_interruption.kind)
                if summary.last_interruption.reason_known
                else "中断原因未知"
            )
            interruption_text = kind_text
        elif summary.protection is not None and summary.protection.triggered:
            interruption_text = summary.protection.trigger_reason or "功率保护触发"
        else:
            interruption_text = "无中断记录"
        status_text = (
            f"交付：{delivery_label_for(summary.delivery_status)}"
            f" · 生命周期：{lifecycle_label_for(summary.resume_state)}"
        )
        return cls(
            summary=summary,
            can_delete=is_delete_delivery_eligible(summary),
            can_rename=is_rename_delivery_eligible(summary),
            delete_disabled_reason=delete_ineligible_reason(summary),
            rename_disabled_reason=rename_ineligible_reason(summary),
            name_text=name,
            type_text=stage_label_for(summary.stage),
            progress_text=progress_text,
            interruption_text=interruption_text,
            status_text=status_text,
            identity_text=summary.stage_task_id,
        )

    @property
    def stage_task_id(self) -> str:
        return self.summary.stage_task_id

    def to_map(self) -> dict[str, Any]:
        return {
            "stageTaskId": self.stage_task_id,
            "runId": self.summary.run_id,
            "stage": self.summary.stage,
            "name": self.name_text,
            "displayName": self.summary.display_name or "",
            "measurementType": self.summary.measurement_type,
            "typeText": self.type_text,
            "progressText": self.progress_text,
            "progressValue": (
                self.summary.progress.committed_valid_points / self.summary.progress.planned_points_total
                if self.summary.progress.planned_points_total > 0
                else 0.0
            ),
            "interruptionReason": self.interruption_text,
            "interruptionText": self.interruption_text,
            "deliveryStatus": self.summary.delivery_status.value,
            "resumeState": self.summary.resume_state.value,
            "statusText": self.status_text,
            "canDelete": self.can_delete,
            "deleteEnabled": self.can_delete,
            "deleteDisabledReason": self.delete_disabled_reason,
            "canRename": self.can_rename,
            "renameEnabled": self.can_rename,
            "renameDisabledReason": self.rename_disabled_reason,
        }


class ResumeManagementViewModel:
    """「未完成测量」视图模型（纯 Python，窄端口依赖，不导入 Qt）。

    参数：
    - ``discovery``：S1.4c 只读发现端口 ``ResumeDiscoveryPort``（必需）。
    - ``management``：S1.4 管理写入端口 ``ResumeManagementPort``（可后注入；仅命名/
      删除/重新开始需要）。
    - ``safety_gate``：S3.2 显式继续安全门（提供 ``explicit_continue``）；只在用户显式
      点击「继续测量」/「恢复原配置继续」后调用。
    - ``current_config_provider``：可选，返回当前界面/容器观测到的配置或配置摘要，
      用于提示配置是否发生变化；只读，不写库。
    - ``restart_run_id_factory``：可选新 ``run_id`` 生成函数；缺省使用
      ``domain.run.models.generate_run_id`` 保证不与原 ``run_id`` 相同，格式受
      ``validate_generated_run_id`` 校验。
    - ``clock``：可选 UTC 时间戳工厂（``YYYY-MM-DDTHH:MM:SSZ``）。
    """

    def __init__(
        self,
        discovery: ResumeDiscoveryPort,
        *,
        management: ResumeManagementPort | None = None,
        safety_gate: Any = None,
        current_config_provider: Callable[[], Any] | None = None,
        restart_run_id_factory: Callable[[], str] | None = None,
        clock: Callable[[], str] | None = None,
        startup_check: bool = True,
        log: Callable[[str], Any] | None = None,
    ) -> None:
        if discovery is None or not callable(getattr(discovery, "list_incomplete_tasks", None)):
            raise TypeError("discovery 必须实现 ResumeDiscoveryPort.list_incomplete_tasks")
        if management is not None and not callable(getattr(management, "delete_task", None)):
            raise TypeError("management 必须实现 ResumeManagementPort")
        if safety_gate is not None and not (
            callable(getattr(safety_gate, "explicit_continue", None))
            or callable(getattr(safety_gate, "continue_explicitly", None))
            or callable(safety_gate)
        ):
            raise TypeError("safety_gate 必须提供 explicit_continue() 或为可调用入口")
        if current_config_provider is not None and not callable(current_config_provider):
            raise TypeError("current_config_provider 必须可调用或为 None")
        if restart_run_id_factory is not None and not callable(restart_run_id_factory):
            raise TypeError("restart_run_id_factory 必须可调用或为 None")

        self._discovery = discovery
        self._management = management
        self._safety_gate = safety_gate
        self._current_config_provider = current_config_provider
        self._restart_run_id_factory = restart_run_id_factory
        self._clock = clock or (lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self._log = log

        self._summaries: tuple[ResumeTaskSummary, ...] = ()
        self._items: tuple[ResumeListItem, ...] = ()
        self._selected_stage_task_id: str | None = None
        self._projection: ResumeTaskProjection | None = None
        self._config_action: str | None = CONFIG_ACTION_NONE
        self._status_message: str = ""
        self._last_error: str = ""
        self._last_safety_outcome: Any = None
        self._confirm_delete_stage_task_id: str | None = None
        self._confirm_delete_text: str = ""
        self._startup_prompt_dismissed = False
        # 加载代次（每次成功加载/切换投影/清空加载递增，重载同一 stage_task_id 也递增）
        # 与状态消息归属任务标识：供 QML 横幅区分「消息属于本任务」还是其他任务的投影。
        self._load_epoch: int = 0
        self._status_stage_task_id: str = ""
        self._mode: str = ""

        # 启动只读发现：只列举摘要并生成可查看提示；绝不 load_task / continue / 仪器调用。
        self._startup_prompt = ""
        self._startup_task_count = 0
        if startup_check:
            self.refresh(startup=True)

    # ---- 只读状态属性 ----------------------------------------------------

    @property
    def summaries(self) -> tuple[ResumeTaskSummary, ...]:
        return self._summaries

    @property
    def items(self) -> tuple[ResumeListItem, ...]:
        return self._items

    @property
    def tasks(self) -> tuple[ResumeListItem, ...]:
        return self._items

    def items_as_maps(self) -> list[dict[str, Any]]:
        return [item.to_map() for item in self._items]

    @property
    def selected_stage_task_id(self) -> str | None:
        return self._selected_stage_task_id

    @property
    def selected_item(self) -> ResumeListItem | None:
        for item in self._items:
            if item.stage_task_id == self._selected_stage_task_id:
                return item
        return None

    @property
    def projection(self) -> ResumeTaskProjection | None:
        return self._projection

    @property
    def detail(self) -> ResumeTaskProjection | None:
        return self._projection

    @property
    def detail_map(self) -> dict[str, Any]:
        return self._projection.to_detail_map() if self._projection is not None else {}

    @property
    def config_action(self) -> str | None:
        return self._config_action

    @property
    def status_message(self) -> str:
        return self._status_message

    @property
    def load_epoch(self) -> int:
        """只读加载代次（单调递增；重载同一任务也会变化，用于确认框按尝试隔离）。"""
        return self._load_epoch

    @property
    def mode(self) -> str:
        """当前显式绑定的工作模式（``formal``/``mock``，未绑定或未知为空串）。"""
        return self._mode

    @property
    def status_stage_task_id(self) -> str:
        """当前 ``status_message``/``last_error`` 主要关联的阶段任务标识（无关联为空串）。"""
        return self._status_stage_task_id

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def startup_prompt(self) -> str:
        return self._startup_prompt

    @property
    def has_startup_prompt(self) -> bool:
        return bool(self._startup_prompt) and not self._startup_prompt_dismissed

    @property
    def startup_task_count(self) -> int:
        return self._startup_task_count

    @property
    def confirm_delete_text(self) -> str:
        return self._confirm_delete_text

    @property
    def delete_confirmation_pending(self) -> bool:
        return self._confirm_delete_stage_task_id is not None

    @property
    def pending_delete_stage_task_id(self) -> str | None:
        return self._confirm_delete_stage_task_id

    @property
    def can_delete_selected(self) -> bool:
        item = self.selected_item
        return item.can_delete if item is not None else False

    @property
    def can_rename_selected(self) -> bool:
        item = self.selected_item
        return item.can_rename if item is not None else False

    @property
    def has_loaded_task(self) -> bool:
        return self._projection is not None

    @property
    def start_button_text(self) -> str:
        return CONTINUE_BUTTON_TEXT if self._projection is not None else START_BUTTON_TEXT

    @property
    def restart_button_text(self) -> str:
        return RESTART_BUTTON_TEXT

    @property
    def load_target(self) -> Any:
        """「加载数据」入口中独立的「未完成测量」分类目标（与校准输入分离）。"""
        from .load_target_model import UNFINISHED_LOAD_KEY, LoadTarget

        source = (
            f"{len(self._items)} 个未完成阶段任务"
            if self._items
            else "暂无未完成阶段任务"
        )
        return LoadTarget(UNFINISHED_LOAD_KEY, UNFINISHED_CATEGORY_LABEL, source)

    def dismiss_startup_prompt(self) -> None:
        self._startup_prompt_dismissed = True
        self._status_message = "已关闭启动提示；存档未被修改，可随时在「未完成测量」中查看"

    # 启动提示操作别名（纯查看 / 忽略均只读，绝不自动加载或继续）。
    dismiss_prompt = dismiss_startup_prompt

    def view_startup_archive(self) -> tuple[ResumeListItem, ...]:
        return self.open_startup_prompt()

    @property
    def prompt_visible(self) -> bool:
        return self.has_startup_prompt

    # ---- 只读发现与加载 --------------------------------------------------

    def refresh(self, *, startup: bool = False) -> tuple[ResumeListItem, ...]:
        """只读刷新列表；绝不自动加载明细、绝不继续测量或触发仪器动作。"""
        try:
            summaries = tuple(self._discovery.list_incomplete_tasks())
        except RESUME_OPERATION_ERRORS as error:
            self._last_error = error_reason_text(error, prefix="读取未完成阶段任务失败")
            self._status_message = self._last_error
            if not startup:
                self._emit_log(self._last_error)
            return self._items

        # 列表按端口返回的未完成/待交付摘要展示，不伪造已删除或改写状态。
        self._summaries = summaries
        self._items = tuple(ResumeListItem.from_summary(item) for item in summaries)
        self._last_error = ""

        if self._selected_stage_task_id is not None and self._selected_stage_task_id not in {
            item.stage_task_id for item in self._items
        }:
            # 已确认删除后目标自然消失：清理选择，但绝不在本地主动隐藏未被端口确认的行。
            if self._projection is None or self._projection.stage_task_id != self._selected_stage_task_id:
                self._selected_stage_task_id = None

        if startup:
            self._startup_task_count = len(self._items)
            if self._items:
                self._startup_prompt = (
                    f"发现 {len(self._items)} 个未完成阶段任务存档，可前往「加载数据 → 未完成测量」查看。"
                    "浏览与加载均为只读，不会自动上电或自动续测。"
                )
            else:
                self._startup_prompt = ""
        return self._items

    def open_startup_prompt(self) -> tuple[ResumeListItem, ...]:
        """用户在启动提示上点「查看存档」：只读刷新并进入列表，不加载、不续测。"""
        self._startup_prompt_dismissed = True
        return self.refresh(startup=False)

    def select_task(self, stage_task_id: str) -> ResumeListItem | None:
        """只选择列表行（不加载明细、不写库）。"""
        for item in self._items:
            if item.stage_task_id == stage_task_id:
                self._selected_stage_task_id = stage_task_id
                if item.delete_disabled_reason:
                    self._status_message = item.delete_disabled_reason
                else:
                    self._status_message = f"已选中：{item.name_text}（{item.stage_task_id}）"
                self._status_stage_task_id = ""
                return item
        self._status_message = f"未在列表中找到阶段任务 {stage_task_id}"
        self._status_stage_task_id = ""
        return None

    def load_task(self, stage_task_id: str | None = None) -> ResumeTaskProjection | None:
        """只读加载目标阶段任务明细与冻结正文，恢复配置/校准/曲线/表格摘要。

        绝不自动调用安全门或仪器；加载后按钮文案变为「继续测量」。
        """
        sid = stage_task_id or self._selected_stage_task_id
        if not sid:
            self._status_message = "请先选择一个未完成阶段任务再加载"
            self._status_stage_task_id = ""
            return self._projection
        try:
            parse_stage_task_id(sid)
            detail = self._discovery.load_task(sid)
            config_doc = self._read_optional_document(sid, FrozenDocumentKind.CONFIG)
            cal_doc = self._read_optional_document(sid, FrozenDocumentKind.CALIBRATION)
        except RESUME_OPERATION_ERRORS as error:
            self._last_error = error_reason_text(error, prefix=f"加载阶段任务 {sid} 失败")
            self._status_message = self._last_error
            self._status_stage_task_id = sid
            self._emit_log(self._last_error)
            return None

        current_sha = self._current_config_sha()
        projection = build_resume_projection(
            detail,
            config_document=config_doc,
            calibration_document=cal_doc,
            current_config_sha256=current_sha,
        )
        self._projection = projection
        self._load_epoch += 1
        self._config_action = projection.config_action
        self._selected_stage_task_id = sid
        self._status_stage_task_id = sid
        self._last_error = ""
        self._status_message = (
            f"已只读加载 {projection.summary.display_name or sid}（{sid}）：{projection.progress_text}；"
            "按钮已切换为「继续测量」，点击前不会进行任何仪器操作。"
        )
        self._emit_log(self._status_message)
        # 若该任务同时在列表中，刷新其摘要投影，但其他行不变。
        self._sync_selected_summary(projection.summary)
        return projection

    def load_selected_task(self) -> ResumeTaskProjection | None:
        return self.load_task(self._selected_stage_task_id)

    def reload_current(self) -> ResumeTaskProjection | None:
        """重新只读加载当前已加载任务（例如命名或重新开始后）。"""
        if self._projection is None:
            return None
        return self.load_task(self._projection.stage_task_id)

    def record_local_refusal(self, message: str, stage_task_id: str | None = None) -> None:
        """记录一次未进入安全门的 UI 层拒绝原因（同时写入 last_error 与 status_message）。"""
        self._last_error = str(message or "安全门拒绝继续测量")
        self._status_message = self._last_error
        self._status_stage_task_id = str(stage_task_id or "") or (
            self._projection.stage_task_id if self._projection is not None else ""
        )
        self._emit_log(self._status_message)

    def clear_loaded_task(self) -> None:
        self._projection = None
        self._config_action = CONFIG_ACTION_NONE
        self._load_epoch += 1
        self._status_stage_task_id = ""

    def bind_service_ports(
        self,
        *,
        discovery: Any,
        management: Any,
        safety_gate: Any,
        mode: str = "",
    ) -> None:
        """原子替换当前模式的三个续测端口，不触发任何发现/加载/管理/安全门调用。"""
        self._discovery = discovery
        self._management = management
        self._safety_gate = safety_gate
        self._mode = mode if mode in ("formal", "mock") else ""

    def reset_for_mode_switch(self, *, error_message: str = "") -> None:
        """模式切换/绑定失败时清除跨模式旧列表、目标、确认与提示状态。"""
        self._summaries = ()
        self._items = ()
        self._selected_stage_task_id = None
        self._projection = None
        self._config_action = CONFIG_ACTION_NONE
        self._status_message = str(error_message or "")
        self._last_error = str(error_message or "")
        self._last_safety_outcome = None
        self._confirm_delete_stage_task_id = None
        self._confirm_delete_text = ""
        self._startup_prompt = ""
        self._startup_task_count = 0
        self._startup_prompt_dismissed = False
        self._load_epoch += 1
        self._status_stage_task_id = ""

    def build_projection_for(self, stage_task_id: str) -> ResumeTaskProjection | None:
        """纯只读构建指定任务的最新投影（不改写 ``self._projection`` 或任何状态消息）。"""
        sid = str(stage_task_id or "").strip()
        if not sid:
            return None
        try:
            parse_stage_task_id(sid)
            detail = self._discovery.load_task(sid)
            config_doc = self._read_optional_document(sid, FrozenDocumentKind.CONFIG)
            cal_doc = self._read_optional_document(sid, FrozenDocumentKind.CALIBRATION)
        except RESUME_OPERATION_ERRORS:
            return None
        if detail is None:
            return None
        return build_resume_projection(
            detail,
            config_document=config_doc,
            calibration_document=cal_doc,
            current_config_sha256=self._current_config_sha(),
        )

    def refresh_projection_preserving_status(self, stage_task_id: str) -> ResumeTaskProjection | None:
        """仅当共享投影当前仍是 ``stage_task_id`` 时静默刷新其进度快照。

        绝不改写 ``status_message``/``last_error``（保留本次续测结果或拒因），不递增
        ``load_epoch``（不触发任务重载语义），也绝不覆盖其他任务的共享投影。
        """
        sid = str(stage_task_id or "").strip()
        if self._projection is None or self._projection.stage_task_id != sid:
            return self.build_projection_for(sid)
        fresh = self.build_projection_for(sid)
        if fresh is not None and self._projection is not None and self._projection.stage_task_id == sid:
            self._projection = fresh
            self._sync_selected_summary(fresh.summary)
        return fresh

    def _read_optional_document(
        self, stage_task_id: str, kind: FrozenDocumentKind
    ) -> FrozenDocument | None:
        reader = getattr(self._discovery, "read_frozen_document", None)
        if callable(reader):
            try:
                return reader(stage_task_id, kind)
            except RESUME_OPERATION_ERRORS:
                return None
        return None

    def _sync_selected_summary(self, summary: ResumeTaskSummary) -> None:
        replaced = False
        summaries: list[ResumeTaskSummary] = []
        for existing in self._summaries:
            if existing.stage_task_id == summary.stage_task_id:
                summaries.append(summary)
                replaced = True
            else:
                summaries.append(existing)
        if replaced:
            self._summaries = tuple(summaries)
            self._items = tuple(ResumeListItem.from_summary(item) for item in self._summaries)

    # ---- 配置变化分支选择（纯 UI 状态，不触碰存储或仪器） -------------------

    def set_config_action(self, action: str | None) -> bool:
        if action not in (CONFIG_ACTION_NONE, CONFIG_ACTION_RESTORE_FROZEN, CONFIG_ACTION_NEW_TASK):
            self._status_message = f"未知的配置变化处理方式：{action}"
            return False
        self._config_action = action
        if self._projection is not None and action == CONFIG_ACTION_NEW_TASK:
            self._status_message = "已选择「按新配置另建任务」：确认后将通过 restart_task 新建容器与阶段任务"
        elif self._projection is not None and action == CONFIG_ACTION_RESTORE_FROZEN:
            self._status_message = "已选择「恢复原配置继续」：将使用同一 stage_task_id 的冻结配置进入安全门"
        return True

    def choose_restore_frozen_config(self) -> bool:
        return self.set_config_action(CONFIG_ACTION_RESTORE_FROZEN)

    def choose_new_config_task(self) -> bool:
        return self.set_config_action(CONFIG_ACTION_NEW_TASK)

    # ---- 命名：只经 ResumeManagementPort.rename_task ---------------------

    def rename_task(
        self,
        stage_task_id: str | None = None,
        new_name: str | None = None,
    ) -> tuple[bool, str]:
        """命名目标阶段任务；仅调用 ``ResumeManagementPort.rename_task``。

        若 ``new_name`` 省略而只传一个位置参数，支持 ``rename_task("新名称")`` 作用于当前
        选中项（为消除歧义，仅当单参数不含 ':' 且当前有选中项时如此解释）。
        """
        sid = stage_task_id
        name = new_name
        if name is None and sid is not None and ":" not in sid and self.selected_item is not None:
            name = sid
            sid = self._selected_stage_task_id
        sid = sid or self._selected_stage_task_id

        item = next((row for row in self._items if row.stage_task_id == sid), None)
        if item is not None and not item.can_rename:
            self._status_message = item.rename_disabled_reason
            self._last_error = item.rename_disabled_reason
            return False, item.rename_disabled_reason
        if self._management is None:
            message = "命名失败：未注入 ResumeManagementPort 管理端口"
            self._status_message = message
            self._last_error = message
            return False, message
        if not isinstance(name, str) or not name.strip():
            message = "命名失败：名称不能为空"
            self._status_message = message
            self._last_error = message
            return False, message
        target_sid = sid or (self._projection.stage_task_id if self._projection else None)
        if not target_sid:
            message = "命名失败：请先选择要命名的阶段任务"
            self._status_message = message
            self._last_error = message
            return False, message

        request = RenameResumeTaskRequest(stage_task_id=target_sid, new_name=name.strip())
        try:
            updated = self._management.rename_task(request)
        except RESUME_OPERATION_ERRORS as error:
            message = error_reason_text(error, prefix=f"命名 {target_sid} 被拒绝")
            self._last_error = message
            self._status_message = message
            self._emit_log(message)
            # 端口拒绝后保留原列表与原名称，不在本地假装改名。
            return False, message

        self._apply_renamed_summary(target_sid, updated, request.new_name)
        message = f"已将阶段任务 {target_sid} 命名为「{request.new_name}」（仅改名称，进度与曲线不变）"
        self._status_message = message
        self._last_error = ""
        self._emit_log(message)
        return True, message

    def _apply_renamed_summary(
        self,
        stage_task_id: str,
        updated: Any,
        fallback_name: str,
    ) -> None:
        new_summary: ResumeTaskSummary | None = None
        if isinstance(updated, ResumeTaskSummary):
            new_summary = updated
        else:
            # 端口替身可能返回 None 或旧摘要；只更新目标 display_name，不触碰进度/兄弟行。
            for existing in self._summaries:
                if existing.stage_task_id == stage_task_id:
                    new_summary = replace(existing, display_name=fallback_name)
                    break
        if new_summary is not None:
            self._sync_selected_summary(new_summary)
            if self._projection is not None and self._projection.stage_task_id == stage_task_id:
                self._projection = replace(self._projection, summary=new_summary)

    def _refresh_quietly(self) -> None:
        try:
            summaries = tuple(self._discovery.list_incomplete_tasks())
        except RESUME_OPERATION_ERRORS:
            return
        self._summaries = summaries
        self._items = tuple(ResumeListItem.from_summary(item) for item in summaries)

    # ---- 删除：确认文案 → 取消零调用 / 确认仅 delete_task(stage_task_id) ----

    def request_delete(
        self, stage_task_id: str | None = None
    ) -> tuple[bool, str]:
        """请求删除确认：生成确认文案并置待确认状态；本步绝不调用任何端口写入。"""
        sid = stage_task_id or self._selected_stage_task_id
        item = next((row for row in self._items if row.stage_task_id == sid), None)
        if sid is None or item is None:
            # 若目标不在列表中（例如刚加载但列表未包含），仍依据摘要/未知状态保守拒绝非 MEASURING。
            if self._projection is not None and self._projection.stage_task_id == sid:
                summary = self._projection.summary
                if not is_delete_delivery_eligible(summary):
                    reason = delete_ineligible_reason(summary)
                    self._status_message = reason
                    self._last_error = reason
                    return False, reason
                text = build_delete_confirmation_text(
                    summary.display_name, sid, stage=summary.stage
                )
                self._confirm_delete_stage_task_id = sid
                self._confirm_delete_text = text
                self._status_message = "等待删除确认"
                return True, text
            message = f"删除前准备失败：未找到目标阶段任务 {sid or '（未选择）'}"
            self._status_message = message
            self._last_error = message
            return False, message

        if not item.can_delete:
            reason = item.delete_disabled_reason or "当前交付状态不允许删除"
            self._confirm_delete_stage_task_id = None
            self._confirm_delete_text = ""
            self._status_message = reason
            self._last_error = reason
            return False, reason

        text = build_delete_confirmation_text(
            item.summary.display_name, sid, stage=item.summary.stage
        )
        self._confirm_delete_stage_task_id = sid
        self._confirm_delete_text = text
        self._status_message = f"等待确认删除阶段任务：{item.name_text}（{sid}）"
        return True, text

    # 常见别名，方便 Widgets/QML 调用与测试阅读。
    confirm_delete_dialog = request_delete
    begin_delete_confirmation = request_delete
    request_delete_confirmation = request_delete

    def cancel_delete(self) -> None:
        """取消删除确认：零端口调用、零构造写请求、列表与存储零变化。"""
        self._confirm_delete_stage_task_id = None
        self._confirm_delete_text = ""
        self._status_message = "已取消删除，取消不做任何改动（所有存档与列表保持不变）"

    cancel_delete_confirmation = cancel_delete

    def confirm_delete_selected(self) -> tuple[bool, str]:
        return self.confirm_delete(self._confirm_delete_stage_task_id or self._selected_stage_task_id)

    def confirm_delete(self, stage_task_id: str | None = None) -> tuple[bool, str]:
        """确认删除：仅调用 ``ResumeManagementPort.delete_task(DeleteResumeTaskRequest(stage_task_id=...))``。

        若调用方没有先调用 ``request_delete``（或直接传 ``stage_task_id`` 触发确认删除），
        也会为非 ``MEASURING`` 交付项保守拒绝并返回原因；确认后是否移除列表项取决于
        端口成功返回（端口拒绝则保留列表项并提示非空原因）。
        """
        sid = stage_task_id or self._confirm_delete_stage_task_id or self._selected_stage_task_id
        self._confirm_delete_stage_task_id = None
        self._confirm_delete_text = ""
        if not sid:
            message = "删除未执行：未指定目标 stage_task_id"
            self._status_message = message
            return False, message
        try:
            run_id, _stage = parse_stage_task_id(sid)
        except ValueError as error:
            message = f"删除未执行：stage_task_id 非法（{error}）"
            self._status_message = message
            self._last_error = message
            return False, message

        item = next((row for row in self._items if row.stage_task_id == sid), None)
        if item is not None and not item.can_delete:
            reason = item.delete_disabled_reason or "当前交付状态不允许删除"
            self._status_message = reason
            self._last_error = reason
            return False, reason
        if self._management is None:
            message = "删除未执行：未注入 ResumeManagementPort 管理端口"
            self._status_message = message
            self._last_error = message
            return False, message

        # 阶段级删除唯一入口：绝不传裸 run_id，绝不调用 RunDeletionPort / delete_runs / discard_run。
        request = DeleteResumeTaskRequest(stage_task_id=sid)
        try:
            self._management.delete_task(request)
        except RESUME_OPERATION_ERRORS as error:
            message = error_reason_text(
                error, prefix=f"删除阶段任务 {sid}（run_id={run_id}）被拒绝"
            )
            self._last_error = message
            self._status_message = message
            self._emit_log(message)
            # 端口拒绝时保留列表项与现场（列表内容与顺序均不改写）。
            return False, message

        # 端口成功后：目标从列表移除；兄弟行、另一容器行及正式结果标记完全不动。
        self._items = tuple(row for row in self._items if row.stage_task_id != sid)
        self._summaries = tuple(s for s in self._summaries if s.stage_task_id != sid)
        if self._selected_stage_task_id == sid:
            self._selected_stage_task_id = None
        # 若删除的正是当前已加载查看的任务，只清空当前预览指针，不触碰其它任务存档。
        if self._projection is not None and self._projection.stage_task_id == sid:
            self._projection = None
            self._config_action = CONFIG_ACTION_NONE
        # 再次只读确认其余列表与端口事实对齐（若端口替身只读列表已移除目标则幂等一致）。
        self._refresh_after_confirmed_delete(sid)

        remaining_siblings = [
            row.stage_task_id
            for row in self._items
            if row.summary.run_id == run_id
        ]
        sibling_note = (
            "；同运行兄弟阶段任务仍在列表中：" + "、".join(remaining_siblings)
            if remaining_siblings
            else ""
        )
        message = (
            f"已删除目标未完成阶段任务 {sid}（仅该 stage_task_id）；"
            f"同运行其他阶段任务（含其他未完成任务）、正式结果及其登记、校准数据、CSV 和报告完整保留{sibling_note}"
        )
        self._status_message = message
        self._last_error = ""
        self._emit_log(message)
        return True, message

    def _refresh_after_confirmed_delete(self, deleted_sid: str) -> None:
        """端口成功后与只读发现同步，但绝不把已确认删除的目标因替身列表滞后而复活。"""
        try:
            summaries = tuple(self._discovery.list_incomplete_tasks())
        except RESUME_OPERATION_ERRORS:
            return
        filtered = tuple(s for s in summaries if s.stage_task_id != deleted_sid)
        # 保留端口已删之外的其它已有行（防止只读替身未同步时误丢其它行）。
        known = {s.stage_task_id for s in filtered}
        merged = list(filtered)
        for existing in self._summaries:
            if existing.stage_task_id != deleted_sid and existing.stage_task_id not in known:
                merged.append(existing)
        self._summaries = tuple(merged)
        self._items = tuple(ResumeListItem.from_summary(item) for item in self._summaries)

    def delete_task(self, stage_task_id: str | None = None, *, confirmed: bool = False) -> tuple[bool, str]:
        """兼容直接方法调用：``confirmed=False`` 只返回确认文案（零写入）；``confirmed=True`` 执行确认。"""
        if not confirmed:
            return self.request_delete(stage_task_id)
        return self.confirm_delete(stage_task_id)

    # ---- 重新开始：只经 ResumeManagementPort.restart_task ----------------

    def restart_task(
        self,
        original_stage_task_id: str | None = None,
        *,
        new_run_id: str | None = None,
        use_new_config: bool = False,
        new_config: Mapping[str, Any] | None = None,
    ) -> ResumeTaskDetail | None:
        """重新开始：构造 ``RestartResumeTaskRequest`` 并只调用 ``restart_task``。

        - ``original_stage_task_id`` 为原阶段任务标识；``replacement.identity.run_id``
          为全新 ``run_id``（与 ``原 run_id`` 不同，且经 ``validate_generated_run_id``
          规则校验），``stage`` 与原 ``stage`` 完全一致；
        - UI 不预建 SQLite 库、不调用 ``create_run``/``create_run_snapshot``、不清空
          或覆盖旧库；具体容器与独立库创建完全由管理端口应用层完成；
        - 成功后切换到返回的新 ``stage_task_id`` 详情（进度 0），原任务仍保留在列表中
          可再次只读加载。
        """
        orig_sid = (
            original_stage_task_id
            or (self._projection.stage_task_id if self._projection is not None else None)
            or self._selected_stage_task_id
        )
        if not orig_sid:
            self._last_error = "重新开始失败：未指定原阶段任务 original_stage_task_id"
            self._status_message = self._last_error
            return None

        if self._management is None:
            self._last_error = "重新开始失败：未注入 ResumeManagementPort 管理端口"
            self._status_message = self._last_error
            return None

        try:
            request, seed_doc = self._build_restart_request_data(
                orig_sid,
                new_run_id=new_run_id,
                use_new_config=use_new_config,
                new_config=new_config,
            )
            new_detail = self._management.restart_task(request)
        except RESUME_OPERATION_ERRORS as error:
            message = error_reason_text(error, prefix=f"重新开始 {orig_sid} 被拒绝")
            self._last_error = message
            self._status_message = message
            self._emit_log(message)
            return None

        if new_detail is None or not hasattr(new_detail, "summary"):
            self._last_error = "重新开始失败：管理端口未返回新阶段任务明细"
            self._status_message = self._last_error
            return None

        new_sid_result = new_detail.summary.stage_task_id
        # 切换到返回的新任务详情（进度 0），把新任务加入列表供查看，同时保留原任务条目。
        self._insert_or_update_summary(new_detail.summary)
        self._load_detail_projection(new_detail, fallback_config_doc=seed_doc)
        self._selected_stage_task_id = new_sid_result
        self._load_epoch += 1
        self._last_error = ""
        self._status_message = (
            f"已重新开始为新运行 {new_detail.summary.run_id} 的阶段任务 {new_sid_result}"
            f"（同类型 {stage_label_for(new_detail.summary.stage)}，进度 0）；"
            f"原任务 {orig_sid} 的存档与进度保持不变，仍可重新加载。"
        )
        self._status_stage_task_id = new_sid_result
        self._emit_log(self._status_message)
        return new_detail

    # 中文按钮对应别名。
    restart = restart_task

    def _build_restart_request_data(
        self,
        orig_sid: str,
        *,
        new_run_id: str | None = None,
        use_new_config: bool = False,
        new_config: Mapping[str, Any] | None = None,
    ) -> tuple[RestartResumeTaskRequest, FrozenDocument]:
        """构造 ``RestartResumeTaskRequest``（只读读取原冻结正文与网格，不写任何存储）。"""
        old_run_id, stage = parse_stage_task_id(orig_sid)

        detail: ResumeTaskDetail | None = None
        summary: ResumeTaskSummary | None = None
        try:
            detail = self._discovery.load_task(orig_sid)
            summary = detail.summary
        except RESUME_OPERATION_ERRORS:
            summary = next(
                (s for s in self._summaries if s.stage_task_id == orig_sid), None
            )
            if summary is None and self._projection is not None and self._projection.stage_task_id == orig_sid:
                summary = self._projection.summary

        run_config: Mapping[str, Any] = {}
        hardware_config: Mapping[str, Any] = {}
        seed_config_doc: FrozenDocument | None = None
        if self._projection is not None and self._projection.stage_task_id == orig_sid and self._projection.config_body:
            try:
                payload = json.loads(self._projection.config_body.decode("utf-8"))
                run_config = _run_config_from_payload(payload)
                if isinstance(payload, Mapping) and isinstance(payload.get(STAGE_CONFIG_DOCUMENT_HARDWARE_KEY), Mapping):
                    hardware_config = payload[STAGE_CONFIG_DOCUMENT_HARDWARE_KEY]
            except (UnicodeDecodeError, ValueError):
                run_config = {}
        if detail is not None:
            reader = getattr(self._discovery, "read_frozen_document", None)
            if seed_config_doc is None and callable(reader):
                try:
                    doc = reader(orig_sid, FrozenDocumentKind.CONFIG)
                    seed_config_doc = doc
                    if not run_config:
                        payload = json.loads(doc.body.decode("utf-8"))
                        run_config = _run_config_from_payload(payload)
                        if isinstance(payload, Mapping) and isinstance(payload.get(STAGE_CONFIG_DOCUMENT_HARDWARE_KEY), Mapping):
                            hardware_config = payload[STAGE_CONFIG_DOCUMENT_HARDWARE_KEY]
                except RESUME_OPERATION_ERRORS:
                    pass

        effective_new_config: Mapping[str, Any] | None = new_config
        if effective_new_config is None and use_new_config:
            effective_new_config = self._observed_new_config_mapping()

        resolved_run_id = new_run_id or self._generate_new_run_id(old_run_id)
        if resolved_run_id == old_run_id:
            resolved_run_id = self._generate_new_run_id(old_run_id, exclude=old_run_id)
        validate_run_id_for_resume(resolved_run_id)
        if resolved_run_id == old_run_id:
            raise ValueError("重新开始必须生成与原 run_id 不同的新 run_id")
        new_sid = f"{resolved_run_id}:{stage}"
        identity = StageTaskIdentity.create(resolved_run_id, stage)

        grid: PlannedMeasurementGrid | None = None
        source_cfg = effective_new_config if isinstance(effective_new_config, Mapping) else run_config
        if isinstance(source_cfg, Mapping) and source_cfg:
            source_run_cfg = _run_config_from_payload(source_cfg)
            try:
                grid = planned_grid_from_config(stage, new_sid, source_run_cfg)
            except (ValueError, TypeError, KeyError):
                grid = None
        if grid is None:
            projection_grid = (
                self._projection.grid
                if self._projection is not None and self._projection.stage_task_id == orig_sid
                else None
            )
            if isinstance(effective_new_config, Mapping):
                projection_grid = None
            grid = self._fallback_grid_for_restart(
                stage, new_sid, summary, detail, projection_grid=projection_grid
            )
        else:
            grid = replace(grid, stage_task_id=new_sid)

        if isinstance(effective_new_config, Mapping):
            from application.run_service import build_stage_config_document_body

            inner_new = _run_config_from_payload(effective_new_config)
            new_hw = effective_new_config.get(STAGE_CONFIG_DOCUMENT_HARDWARE_KEY)
            config_body = build_stage_config_document_body(
                dict(inner_new),
                dict(new_hw) if isinstance(new_hw, Mapping) else dict(hardware_config),
            )
            seed_schema = STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION
        elif seed_config_doc is not None:
            config_body = seed_config_doc.body
            seed_schema = seed_config_doc.schema_version
        else:
            from application.run_service import build_stage_config_document_body

            config_body = build_stage_config_document_body(dict(run_config), dict(hardware_config))
            seed_schema = STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION

        seed_doc = FrozenDocument(
            stage_task_id=new_sid,
            kind=FrozenDocumentKind.CONFIG,
            schema_version=seed_schema,
            body=config_body,
        )
        frozen_documents: list[FrozenDocument] = [seed_doc]
        cal_reader = getattr(self._discovery, "read_frozen_document", None)
        if callable(cal_reader):
            try:
                cal_doc = cal_reader(orig_sid, FrozenDocumentKind.CALIBRATION)
            except RESUME_OPERATION_ERRORS:
                cal_doc = None
            if cal_doc is not None and isinstance(cal_doc, FrozenDocument):
                frozen_documents.append(
                    FrozenDocument(
                        stage_task_id=new_sid,
                        kind=FrozenDocumentKind.CALIBRATION,
                        schema_version=cal_doc.schema_version,
                        body=cal_doc.body,
                        source_path=cal_doc.source_path,
                    )
                )

        replacement = CreateResumeTaskRequest(
            identity=identity,
            grid=grid,
            created_at=self._clock(),
            frozen_documents=tuple(frozen_documents),
        )
        request = RestartResumeTaskRequest(
            original_stage_task_id=orig_sid,
            replacement=replacement,
        )
        return request, seed_doc

    def restart_with_new_config(
        self, new_config: Mapping[str, Any] | None = None
    ) -> ResumeTaskDetail | None:
        """配置变化分支「按新配置另建任务」：新建 run_id 与对应 stage_task_id。"""
        orig_sid = (
            self._projection.stage_task_id
            if self._projection is not None
            else self._selected_stage_task_id
        )
        return self.restart_task(
            orig_sid, use_new_config=True, new_config=new_config
        )

    def _generate_new_run_id(
        self, old_run_id: str, *, exclude: str | None = None
    ) -> str:
        forbidden = {old_run_id}
        if exclude is not None:
            forbidden.add(exclude)
        for _ in range(5):
            candidate = (
                self._restart_run_id_factory()
                if self._restart_run_id_factory is not None
                else generate_run_id(datetime.now(timezone.utc))
            )
            if isinstance(candidate, str) and candidate not in forbidden:
                return candidate
        raise ValueError("无法生成与原 run_id 不同的新 run_id")

    def _observed_new_config_mapping(self) -> Mapping[str, Any] | None:
        if self._current_config_provider is None:
            return None
        try:
            observed = self._current_config_provider()
        except RESUME_OPERATION_ERRORS:
            return None
        if isinstance(observed, Mapping):
            if STAGE_CONFIG_DOCUMENT_RUN_CONFIG_KEY in observed and isinstance(
                observed[STAGE_CONFIG_DOCUMENT_RUN_CONFIG_KEY], Mapping
            ):
                return dict(observed)
            return {
                STAGE_CONFIG_DOCUMENT_RUN_CONFIG_KEY: dict(observed),
                STAGE_CONFIG_DOCUMENT_HARDWARE_KEY: {},
            }
        return None

    def _fallback_grid_for_restart(
        self,
        stage: str,
        new_sid: str,
        summary: ResumeTaskSummary | None,
        detail: ResumeTaskDetail | None,
        *,
        projection_grid: PlannedMeasurementGrid | None = None,
    ) -> PlannedMeasurementGrid:
        if projection_grid is not None:
            return replace(projection_grid, stage_task_id=new_sid)
        if self._projection is not None and self._projection.stage_task_id == new_sid and self._projection.grid is not None:
            return replace(self._projection.grid, stage_task_id=new_sid)
        # 尽量从原明细/有效频点/已提交点推导频点；实在缺失时给占位网格，
        # 由 ResumeManagementPort（应用层管理写入服务）做权威校验与建库，
        # UI 不因此绕过端口、也不自行报“未调用端口”。
        freqs: tuple[float, ...] = ()
        if summary is not None and summary.progress.valid_frequencies:
            freqs = tuple(float(f) for f in summary.progress.valid_frequencies)
        if detail is not None and not freqs:
            seen: list[float] = []
            for item in detail.points:
                f = float(item.point.frequency_ghz)
                if f not in seen:
                    seen.append(f)
            freqs = tuple(seen)
        if not freqs:
            freqs = (1.0,)
        if stage == "cable_loss":
            return PlannedMeasurementGrid(stage_task_id=new_sid, stage=stage, frequencies=freqs, paths=("path1", "path2"))
        if stage == "driver_mapping":
            return PlannedMeasurementGrid(stage_task_id=new_sid, stage=stage, frequencies=freqs, target_inputs_dbm=(-10.0, 0.0))
        return PlannedMeasurementGrid(stage_task_id=new_sid, stage=stage, frequencies=freqs, power_points_dbm=(-10.0, 0.0))

    def _insert_or_update_summary(self, summary: ResumeTaskSummary) -> None:
        rows = [s for s in self._summaries if s.stage_task_id != summary.stage_task_id]
        rows.append(summary)
        rows.sort(key=lambda item: (item.created_at, item.stage_task_id))
        self._summaries = tuple(rows)
        self._items = tuple(ResumeListItem.from_summary(item) for item in self._summaries)

    def _load_detail_projection(
        self,
        detail: ResumeTaskDetail,
        *,
        fallback_config_doc: FrozenDocument | None = None,
    ) -> ResumeTaskProjection:
        config_doc = self._read_optional_document(detail.summary.stage_task_id, FrozenDocumentKind.CONFIG)
        cal_doc = self._read_optional_document(detail.summary.stage_task_id, FrozenDocumentKind.CALIBRATION)
        if config_doc is None:
            config_doc = fallback_config_doc
        projection = build_resume_projection(
            detail,
            config_document=config_doc,
            calibration_document=cal_doc,
            current_config_sha256=self._current_config_sha(),
        )
        self._projection = projection
        self._config_action = projection.config_action
        return projection

    # ---- 显式继续：仅由「继续测量」按钮点击触发 S3.2 安全门 ----------------

    def prepare_continue_measurement(
        self,
        *,
        confirmations: Mapping[str, Any] | None = None,
        config_action: str | None = None,
        restart_request: RestartResumeTaskRequest | None = None,
        request_factory: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """校验目标/确认并构造显式继续请求；不进入安全门、不触碰仪器/锁。"""
        prepared = self.prepare_continue_execution(
            confirmations=confirmations,
            config_action=config_action,
            restart_request=restart_request,
            request_factory=request_factory,
            **kwargs,
        )
        return None if prepared is None else prepared["request"]

    def prepare_continue_execution(
        self,
        *,
        confirmations: Mapping[str, Any] | None = None,
        config_action: str | None = None,
        restart_request: RestartResumeTaskRequest | None = None,
        request_factory: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        """返回可直接交给同步入口或异步 worker 的显式继续请求准备结果。"""
        return self._prepare_continue_data(
            confirmations=confirmations,
            config_action=config_action,
            restart_request=restart_request,
            request_factory=request_factory,
            **kwargs,
        )

    def _prepare_continue_data(
        self,
        *,
        confirmations: Mapping[str, Any] | None = None,
        config_action: str | None = None,
        restart_request: RestartResumeTaskRequest | None = None,
        request_factory: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        requested_sid = str(kwargs.pop("stage_task_id", "") or "").strip()
        if self._projection is None:
            self._last_error = "请先加载未完成阶段任务，再点击「继续测量」"
            self._status_message = self._last_error
            self._status_stage_task_id = requested_sid
            return None
        if requested_sid and requested_sid != self._projection.stage_task_id:
            self._last_error = (
                f"续测目标不一致（当前展示 {requested_sid}，共享会话投影为 {self._projection.stage_task_id}），"
                "已拒绝继续测量并保留存档；请重新加载目标任务后再确认"
            )
            self._status_message = self._last_error
            self._status_stage_task_id = requested_sid
            self._emit_log(self._last_error)
            return None
        gate = self._safety_gate
        if gate is None:
            self._last_error = "未注入 S3.2 显式继续安全门，无法启动续测"
            self._status_message = self._last_error
            self._status_stage_task_id = self._projection.stage_task_id
            return None

        sid = self._projection.stage_task_id
        self._status_stage_task_id = sid
        self._last_safety_outcome = None
        action = config_action if config_action is not None else self._config_action
        options: dict[str, Any] = {
            "stage_task_id": sid,
            "explicit_user_continue": True,
        }
        if confirmations:
            # 确认字典绝不允许改写目标 stage_task_id 或隐式关闭 explicit_user_continue。
            options.update(
                {
                    k: v
                    for k, v in confirmations.items()
                    if k not in ("stage_task_id", "explicit_user_continue")
                }
            )
        if action in (CONFIG_ACTION_RESTORE_FROZEN, CONFIG_ACTION_NEW_TASK):
            options["config_action"] = action
        if action == CONFIG_ACTION_NEW_TASK and restart_request is None:
            try:
                restart_request, _ = self._build_restart_request_data(
                    sid, use_new_config=True
                )
                options["restart_request"] = restart_request
            except RESUME_OPERATION_ERRORS:
                restart_request = None
        if restart_request is not None:
            options["restart_request"] = restart_request
        options.update(kwargs)

        try:
            request: Any
            if request_factory is not None:
                request = request_factory(**options)
            else:
                from application.resume.safety_gate import ExplicitContinueRequest

                allowed_fields = {
                    name for name in ExplicitContinueRequest.__dataclass_fields__
                }
                filtered = {k: v for k, v in options.items() if k in allowed_fields}
                request = ExplicitContinueRequest(**filtered)
        except RESUME_OPERATION_ERRORS as error:
            message = error_reason_text(error, prefix="安全门拒绝继续测量（已保留存档，未开测）")
            self._last_error = message
            self._status_message = message
            self._status_stage_task_id = sid
            self._emit_log(message)
            return None
        return {
            "request": request,
            "options": options,
            "action": action,
            "sid": sid,
            "gate": gate,
        }

    def continue_measurement(
        self,
        *,
        confirmations: Mapping[str, Any] | None = None,
        config_action: str | None = None,
        restart_request: RestartResumeTaskRequest | None = None,
        request_factory: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """用户显式点击「继续测量」后的唯一动作：进入 S3.2 显式继续安全门。

        加载任务、浏览列表、查看启动提示都不会调用本方法；安全门未通过前仪器
        调用保持为 0（由 S3.2 安全门自身保证）。调用方可通过 ``stage_task_id`` 显式
        指定按钮/面板当前展示的目标任务，只有它与共享投影一致时才允许进入安全门。
        """
        prepared = self.prepare_continue_execution(
            confirmations=confirmations,
            config_action=config_action,
            restart_request=restart_request,
            request_factory=request_factory,
            **kwargs,
        )
        if prepared is None:
            return None
        return self.execute_prepared_continue(prepared)

    def execute_prepared_continue(self, prepared: Mapping[str, Any]) -> Any:
        """同步执行已准备的显式继续请求并应用结果（直接调用方保持同步语义）。"""
        if not isinstance(prepared, Mapping) or "request" not in prepared:
            return None
        request = prepared["request"]
        options = prepared["options"]
        action = prepared["action"]
        sid = prepared["sid"]
        gate = prepared["gate"]
        try:
            explicit_entry = getattr(gate, "explicit_continue", None)
            if callable(explicit_entry):
                outcome = explicit_entry(request)
            elif callable(getattr(gate, "continue_explicitly", None)):
                outcome = gate.continue_explicitly(request)
            elif callable(getattr(gate, "check", None)):
                if action == CONFIG_ACTION_NEW_TASK and self._management is not None:
                    return self.restart_with_new_config()
                # 最小 S1.1 ``ResumeSafetyCheckPort`` 替身：把显式继续请求转成安全检查 DTO。
                from application.dto.resume import ResumeSafetyCheckRequest

                check_fields = {
                    name for name in ResumeSafetyCheckRequest.__dataclass_fields__
                }
                check_req = ResumeSafetyCheckRequest(
                    **{
                        k: v
                        for k, v in options.items()
                        if k in check_fields
                    }
                )
                outcome = gate.check(check_req)
            elif callable(gate):
                outcome = gate(request)
            else:
                raise ResumeSafetyCheckError("注入的安全门对象不提供显式继续入口")
        except RESUME_OPERATION_ERRORS as error:
            self.record_continue_failure(error, stage_task_id=sid)
            return None
        return self.apply_continue_outcome(outcome, stage_task_id=sid)

    def record_continue_failure(
        self,
        error: BaseException | str,
        *,
        stage_task_id: str | None = None,
        prefix: str = "安全门拒绝继续测量（已保留存档，未开测）",
        reason_code: str = "",
        blocking_reasons: tuple[str, ...] | list[str] = (),
    ) -> None:
        """把异步续测拒绝/失败写入当前 VM 状态（不重载投影、不清空已有错误）。"""
        sid = stage_task_id or (self._projection.stage_task_id if self._projection is not None else "")
        if isinstance(error, BaseException):
            message = error_reason_text(error, prefix=prefix) if prefix else error_reason_text(error)
        else:
            parts = [part for part in (prefix, str(error).strip()) if part]
            if reason_code:
                parts.append(f"原因码：{reason_code}")
            extra_reasons = [str(item) for item in blocking_reasons if str(item).strip()]
            if extra_reasons:
                parts.append("明细：" + "；".join(extra_reasons))
            message = "；".join(parts) or "安全门拒绝继续测量"
        self._last_error = message
        self._status_message = message
        self._status_stage_task_id = sid
        self._emit_log(message)

    def apply_continue_outcome(
        self, outcome: Any, *, stage_task_id: str | None = None
    ) -> Any:
        """应用安全门/续测 worker 返回的显式继续结果到 VM 状态与投影。"""
        if outcome is None:
            sid = stage_task_id or (
                self._projection.stage_task_id if self._projection is not None else ""
            )
            message = self._last_error or self._status_message or "安全门拒绝继续测量"
            self._last_error = message
            self._status_message = message
            self._status_stage_task_id = sid
            self._emit_log(message)
            return None
        sid = str(getattr(outcome, "stage_task_id", "") or stage_task_id or "")
        if not sid and self._projection is not None:
            sid = self._projection.stage_task_id
        self._last_safety_outcome = outcome
        self._status_stage_task_id = sid
        new_sid = getattr(outcome, "new_stage_task_id", None)
        if new_sid and new_sid != sid:
            self._last_error = ""
            detail = getattr(outcome, "new_task_detail", None)
            if detail is not None and hasattr(detail, "summary"):
                self._insert_or_update_summary(detail.summary)
                self._load_detail_projection(detail)
                self._selected_stage_task_id = new_sid
                self._load_epoch += 1
                self._status_stage_task_id = new_sid
            self._status_message = f"按新配置另建任务完成：已切换到新阶段任务 {new_sid}（进度 0），原任务 {sid} 保持不变"
        else:
            report = getattr(outcome, "report", None)
            passed_raw = getattr(report, "passed", None)
            if passed_raw is None:
                passed_raw = getattr(outcome, "passed", True)
            passed = bool(passed_raw)
            action_name = str(getattr(outcome, "action", "") or "")
            if not passed:
                # Spec：检查未通过时说明阻止续测的原因并保留存档；绝不重跑 load_task 清掉拒绝原因。
                reasons = list(getattr(report, "blocking_reasons", ()) or ()) or list(
                    getattr(outcome, "blocking_reasons", ()) or ()
                )
                reason_text = "、".join(str(r) for r in reasons if str(r).strip()) or "safety_check_failed"
                message = (
                    f"安全门拒绝继续测量（任务 {sid}，已保留存档，未开测）：{reason_text}"
                    f"；请核对安全确认项、DUT/接线与原数据适用性、保护原因及配置分支后重试"
                )
                self._last_error = message
                self._status_message = message
                self._emit_log(message)
                return outcome
            self._last_error = ""
            if action_name == "publish_recovery":
                rec = getattr(outcome, "measurement_result", None)
                ds = str(getattr(rec, "delivery_status", "") or "")
                self._status_message = (
                    f"任务 {sid} 续测安全门已通过并在同一租约内完成发布/交付恢复（{ds or '已处理'}）"
                    if bool(getattr(rec, "success", True))
                    else f"任务 {sid} 发布/交付恢复已在同一租约内执行"
                )
            elif bool(getattr(outcome, "measurement_completed", False)):
                self._status_message = f"任务 {sid} 续测已完成并交付"
            else:
                status_value = None
                result = getattr(outcome, "measurement_result", None)
                status = result.get("status") if isinstance(result, Mapping) else getattr(result, "status", None)
                status_value = getattr(status, "value", status)
                if status_value in ("waiting", "waiting_for_continue"):
                    self._status_message = (
                        f"任务 {sid} 续测已停在路径 2 接线确认点，请确认路径 2 后再次继续"
                    )
                else:
                    self._status_message = f"任务 {sid} 续测安全门已通过并进入测量流程"
        self._emit_log(self._status_message)
        return outcome

    def continue_with_restored_config(
        self,
        *,
        confirmations: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """「恢复原配置继续」：同一 ``stage_task_id``、恢复冻结配置进入安全门。"""
        self._config_action = CONFIG_ACTION_RESTORE_FROZEN
        return self.continue_measurement(
            confirmations=confirmations,
            config_action=CONFIG_ACTION_RESTORE_FROZEN,
            **kwargs,
        )

    # ---- 辅助 ------------------------------------------------------------

    def _current_config_sha(self) -> str | None:
        if self._current_config_provider is None:
            return None
        try:
            observed = self._current_config_provider()
        except RESUME_OPERATION_ERRORS:
            return None
        if isinstance(observed, str) and len(observed) == 64:
            return observed
        if isinstance(observed, Mapping):
            explicit = observed.get("sha256") or observed.get("frozen_config_sha256")
            if isinstance(explicit, str) and len(explicit) == 64:
                return explicit
            import hashlib

            try:
                body = json.dumps(dict(observed), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                return hashlib.sha256(body).hexdigest()
            except (TypeError, ValueError):
                return None
        return None

    def _emit_log(self, message: str) -> None:
        if self._log is not None:
            self._log(message)


__all__ = [
    # 便于 tests/ui 仅经 presentation / DTO / 端口边界取得领域值类型构造替身数据。
    "AttemptRecord",
    "RecoveryRecord",
    "POINT_KIND_DRIVER_RAW",
    "POINT_KIND_TARGET",
    "CommittedPoint",
    "CompletionMarkers",
    "InterruptionKind",
    "InterruptionRecord",
    "LogicalPointIdentity",
    "ProgressSnapshot",
    "RecoveryPosition",
    "ScanRound",
    "ScanRoundStatus",
    "StageTaskIdentity",
    "TaskDeliveryStatus",
    "ResumeLifecycleState",
    "PlannedMeasurementGrid",
    "parse_stage_task_id",
    "build_stage_task_id",
    "CONFIG_ACTION_NEW_TASK",
    "CONFIG_ACTION_NONE",
    "CONFIG_ACTION_RESTORE_FROZEN",
    "CONTINUE_BUTTON_TEXT",
    "CONTINUE_CONFIG_BUTTON_TEXT",
    "NEW_CONFIG_TASK_BUTTON_TEXT",
    "RESTART_BUTTON_TEXT",
    "START_BUTTON_TEXT",
    "UNFINISHED_CATEGORY_LABEL",
    "ResumeListItem",
    "ResumeManagementViewModel",
    "ResumeTaskProjection",
    "build_delete_confirmation_text",
    "build_resume_projection",
    "compute_next_start_position",
    "delete_ineligible_reason",
    "delivery_label_for",
    "error_reason_text",
    "is_delete_delivery_eligible",
    "is_rename_delivery_eligible",
    "lifecycle_label_for",
    "planned_grid_from_config",
    "rename_ineligible_reason",
    "stage_label_for",
    "effective_completion_markers",
    "path_display_text",
    "describe_interruption",
]
