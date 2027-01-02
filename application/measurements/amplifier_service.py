"""主功放测量服务的扫描执行、保护与结果装配。

PG-04 G1 把主功放从通用 ``services.py`` 迁到独立模块：本模块只保留单次扫描的
硬件动作、DUT 输入保护、结果计算与清理记录；扫描点计划由
:mod:`application.measurements.amplifier_scan_plan`、通信恢复由
:mod:`application.measurements.amplifier_recovery`、能力校验/取消等待/事件发布/
结构化清理由 :mod:`application.measurements.service_base` 提供。

安全清理边界：服务只保存注入的测量会话协议，由组装层把具体设备安全流程适配成
``SafetyCleanupPort``；清理失败时以 ``SafetyCleanupError`` 携带记录抛出，作为明确
的运行终态。恢复编排拥有重连策略、退避与清理失败事实，服务只执行单次扫描的硬件
动作。

单位边界：配置与输入文档只作为**字符串/JSON 边界**，服务在构造阶段收敛为
:mod:`domain.measurement.values` 的值对象（``Frequency`` / ``Decibels`` /
``PowerDbm`` / ``PowerWatt`` / ``Percent``），计算完成后只把数值写回结果文档。
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable

from application.dto.measurement_events import (
    MessageEvent,
    RealtimeDataEvent,
    StoppedEvent,
)
from application.dto.resume import DeliveryTransitionRequest
from application.errors import MeasurementError
from application.ports.cancellation import MeasurementCancelled
from application.ports.measurement_session import (
    CleanupRecord,
)
from application.dto.amplifier_inputs import (
    AmplifierInputError,
    AmplifierMeasurementInputs,
    SupplyChannel,
)
from application.dto.measurement_results import DriverMappingInput
from application.measurements.cleanup import (
    finish_cleanup_with_events,
    finish_local_action,
)
from application.measurements.amplifier_recovery import AmplifierRecoveryCoordinator
from application.measurements.amplifier_scan_plan import (
    AmplifierScanPoint,
    plan_amplifier_run_points,
    plan_amplifier_scan_points,
    planned_amplifier_grid,
)
from application.ports.resume_store import ResumeStoreError
from application.resume.checkpoint import PointCommitAdapter
from application.measurements.driver_target_grid import require_driver_target_grid
from application.measurements.service_base import (
    DEFAULT_MEASUREMENT_SPAN_MHZ,
    _Service,
    _loss_table,
    _publish,
)
from application.measurements.timing import DEFAULT_AMPLIFIER_SETTLE_DELAY_S
from domain.measurement.calculations import (
    calculate_compression_result,
    calculate_efficiency,
    calculate_gain,
    calculate_small_signal_gain,
    compensate_amplifier_output_power,
)
from domain.measurement.values import (
    Decibels,
    Frequency,
    Percent,
    PowerDbm,
    PowerWatt,
)
from application.ports.measurement_instrument import (
    DRIVER_POWER_CAPABILITIES,
    DUT_POWER_CAPABILITIES,
    SIGNAL_MEASUREMENT_CAPABILITIES,
    MainAmplifierPowerPort,
    MainAmplifierPowerHandoff,
    MeasurementInstrumentPort,
)
from domain.resume.models import (
    POINT_KIND_TARGET,
    PROTECTION_STATE_UNKNOWN,
    STAGE_AMPLIFIER,
    STAGE_SPECS,
    AttemptOutcome,
    CommittedPoint,
    CompletionMarkers,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ProtectionRecord,
    ResumeContractError,
    ResumeEvent,
    ResumeFacts,
    ResumeLifecycleState,
    ResumeStartPosition,
    ScanRound,
    ScanRoundStatus,
    TaskDeliveryStatus,
    amplifier_frequency_round_closure_valid,
    amplifier_progress_summary,
    amplifier_protection_rescan_required,
    build_stage_task_id,
    evaluate_measurement_completion,
    evaluate_resume_transition,
    parse_stage_task_id,
    plan_amplifier_resume,
    resolve_protection_state,
    select_amplifier_formal_rounds,
)


logger = logging.getLogger("pa_auto_test." + __name__)


class AmplifierProtectionError(MeasurementError):
    """主功放 DUT 输入功率保护阻断（保护未清除或运行以非完整保护结束）。"""

    def __init__(
        self,
        message: str,
        *,
        reason_code: str = "protection_triggered",
        protection_result: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.protection_result = dict(protection_result) if protection_result is not None else None


@dataclass(frozen=True)
class _AmplifierResumePlan:
    mode: str  # "run" | "complete_existing" | "finalize_existing"
    pending_frequencies: tuple[Frequency, ...] = ()
    protection_rescan: bool = False


def _utc_now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_protection_payload(payload: Any) -> bool:
    return bool(
        isinstance(payload, Mapping)
        and (
            payload.get("protection_triggered") is True
            or payload.get("status") == "protection_aborted"
        )
    )


class AmplifierMeasurementService(_Service):
    """Run the main amplifier sweep, including protection and compression logic.

    输入是技术债步骤 7 定义的正式模型 :class:`AmplifierMeasurementInputs`：服务不再
    读取历史配置字典，频率、扫描点、压缩目标、衰减器、DUT 输入限制、驱动模式与供电
    通道全部来自同一对象的类型化字段。

    效率计算只读用户指定的漏极路由（步骤 10）：每条漏极的电压 × 电流相加得到
    ``dc_power``（多漏极就是把多台漏极的直流功率求和），其余 DUT 通道仍逐通道采样
    并写入 ``voltages`` / ``currents``，但不计入效率。漏极不参与上电、间隔或关断，
    只是测量数据来源。
    """

    measurement_type = "amplifier_measurement"
    default_settle_delay_s = DEFAULT_AMPLIFIER_SETTLE_DELAY_S

    def __init__(self, inputs: AmplifierMeasurementInputs, instrument: MeasurementInstrumentPort,
                 loss_data: Mapping[str, Any],
                 driver_input: DriverMappingInput | None = None,
                 *, configuration_snapshot: Mapping[str, Any] | None = None,
                 checkpoint: Any | None = None,
                 stage_task_id: str | None = None,
                 resume_store: Any | None = None,
                 grid: PlannedMeasurementGrid | None = None,
                 resume_safety_check_passed: bool = True,
                  resume_explicit_continue: bool = True,
                  power_ready_handoff: MainAmplifierPowerHandoff | None = None,
                  **kwargs: Any):
        if not isinstance(inputs, AmplifierMeasurementInputs):
            raise TypeError(
                "AmplifierMeasurementService 输入必须是 AmplifierMeasurementInputs，"
                f"收到 {type(inputs).__name__}"
            )
        # 主功放测量需要效率，因此至少要有一条漏极。配置/运行校验（domain）已经在
        # 创建运行前拦截；这里再守一道，保证直接构造服务时也不会静默把 dc_power 算成
        # 0。漏极只用于读数，不会因此改变上电序列。
        if not inputs.drain_channel.is_configured:
            raise AmplifierInputError(
                "主功放测量必须指定至少一个漏极通道（drain_channel）："
                "效率计算读取这些物理通道的电压/电流并求和"
            )
        self.inputs = inputs
        kwargs.setdefault("settle_delay_s", self.default_settle_delay_s)
        if checkpoint is not None:
            kwargs["checkpoint"] = checkpoint
        super().__init__(inputs, instrument, **kwargs)
        self._resume_store = resume_store
        self._stage_task_id: str | None = None
        self._grid: PlannedMeasurementGrid | None = None
        self._resume_enabled = False
        self._resume_safety_check_passed = bool(resume_safety_check_passed)
        self._resume_explicit_continue = bool(resume_explicit_continue)
        self._power_ready_handoff = power_ready_handoff
        self._reported_storage_errors: list[ResumeStoreError] = []
        self._allocated_rounds: set[int] = set()
        # 仅实例内部持有的扫描上下文令牌：公开签名不暴露、不可由请求参数伪造。
        self._internal_sweep_token = object()
        self._round_started_at = _utc_now_text()
        self._round_start_times: dict[int, str] = {}
        self._last_protection_payload: dict[str, Any] | None = None
        self._last_run_complete = False
        self._bind_resume_checkpoint(
            checkpoint=checkpoint,
            stage_task_id=stage_task_id,
            resume_store=resume_store,
            grid=grid,
        )
        # 校准输入在构造阶段收敛为值对象，缺字段或错误单位不会等到扫描中途才暴露；
        # 服务只保留解析后的表，不再同时持有原始文档副本。
        self.loss_table = _loss_table(loss_data)
        # 驱动模式只消费目标网格（目标 DUT 输入 -> 源功率 + 插值驱放输出）；原始
        # 曲线留在驱动映射结果文档中供审计，不进入本服务。目标表必须与配置生成的
        # 目标 DUT 点逐点一致（4.4）：数量、顺序、频率和功率唯一性在构造阶段校验，
        # 缺点/重复点/旧单计划目标表都不会进入硬件动作。
        self._driver_targets = require_driver_target_grid(inputs, driver_input)
        self.attenuator_value = inputs.attenuator
        self.compression_value = inputs.compression_target
        self.configuration_snapshot = dict(configuration_snapshot or {})
        # 完整频点的结果；停止时只保存已经完整扫完的频点。
        self._results: dict[str, Any] = {}
        # 恢复编排拥有重连策略、退避与清理失败事实；服务只执行单次扫描的硬件动作。
        self.recovery = AmplifierRecoveryCoordinator(
            self.inst_ctrl,
            run_id=self.run_id,
            event_sink=self.event_sink,
            check_cancelled=self._check_cancelled,
            wait_or_cancel=self._wait_or_cancel,
            rf_output_off=self.inst_ctrl.rf_output_off,
        )

    @staticmethod
    def _store_is_read_only(store: Any) -> bool:
        flag = getattr(store, "read_only", False)
        value = flag() if callable(flag) else flag
        return bool(value)

    def _bind_resume_checkpoint(
        self,
        *,
        checkpoint: Any | None,
        stage_task_id: str | None,
        resume_store: Any | None,
        grid: PlannedMeasurementGrid | None,
    ) -> None:
        """绑定显式注入的续测存档；绝不从 ``checkpoint._store`` 推断存储。

        - 只有显式传入 ``resume_store`` 且可读任务/进度时才进入持久续测模式；
        - 显式 ``resume_store`` 未给 ``checkpoint`` 且非只读时，自建
          ``PointCommitAdapter``（事件在 store 提交成功后发出）；
        - 仅有 ``checkpoint`` 而没有显式 ``resume_store`` 时保持普通测量流程，
          只把逐点事实委托给注入的 ``checkpoint``（若可解析 stage_task_id）。
        """
        adapter_stage_id = (
            getattr(checkpoint, "stage_task_id", None)
            if checkpoint is not None
            else None
        )
        resolved_stage_id = stage_task_id or adapter_stage_id
        if resolved_stage_id is None and (
            resume_store is not None or grid is not None
        ):
            try:
                resolved_stage_id = build_stage_task_id(self.run_id, STAGE_AMPLIFIER)
            except ResumeContractError:
                resolved_stage_id = None
        if resolved_stage_id is not None:
            run_part, stage_part = parse_stage_task_id(resolved_stage_id)
            if stage_part != STAGE_AMPLIFIER or run_part != self.run_id:
                raise ValueError("stage_task_id 必须是本运行的 amplifier 阶段任务")
            self._stage_task_id = resolved_stage_id
            default_grid = planned_amplifier_grid(self.inputs, resolved_stage_id)
            if grid is not None:
                if not isinstance(grid, PlannedMeasurementGrid) or grid.stage != STAGE_AMPLIFIER:
                    raise TypeError("grid 必须是主功放 PlannedMeasurementGrid")
                if grid.stage_task_id != resolved_stage_id:
                    raise ValueError("grid 必须属于本阶段任务")
                self._grid = grid
            else:
                self._grid = default_grid

        if self.checkpoint is None and resume_store is not None and not self._store_is_read_only(resume_store):
            if self._stage_task_id is not None and callable(getattr(resume_store, "commit_point", None)):
                self.checkpoint = PointCommitAdapter(
                    resume_store,
                    stage_task_id=self._stage_task_id,
                    event_sink=self.event_sink,
                    request_safety_shutdown=self.request_safety_shutdown,
                    cancellation_token=self.cancellation_token,
                    progress_stage="scan",
                    realtime_measurement=self.measurement_type,
                )

        if (
            resume_store is not None
            and self._grid is not None
            and callable(getattr(resume_store, "read_summary", None))
            and callable(getattr(resume_store, "load_task", None))
            and callable(getattr(resume_store, "read_progress", None))
        ):
            summary = resume_store.read_summary(self._grid.stage_task_id)
            if summary.identity.run_id != self.run_id or summary.stage != STAGE_AMPLIFIER:
                raise ValueError("存档阶段任务身份与当前服务不一致")
            self._resume_enabled = True

    @property
    def resume_enabled(self) -> bool:
        return self._resume_enabled

    @property
    def stage_task_id(self) -> str | None:
        return self._stage_task_id

    @property
    def grid(self) -> PlannedMeasurementGrid | None:
        return self._grid

    @property
    def recovered_cleanup_failures(self) -> tuple[tuple[str, BaseException | str], ...]:
        """恢复前已被消费的异常所携带的清理失败事实（兼容读取入口）。"""
        return self.recovery.cleanup_failures

    def partial_payload(self) -> dict[str, Any]:
        """返回已经完整扫完的主功放频点结果。"""
        if self._resume_enabled and self._grid is not None and self._resume_store is not None:
            return {
                "results": self._completed_formal_results_for_resume(),
                "configuration_snapshot": dict(self.configuration_snapshot),
            }
        return {
            "results": {
                key: value
                for key, value in self._results.items()
                if not _is_protection_payload(value)
            },
            "configuration_snapshot": dict(self.configuration_snapshot),
        }

    @classmethod
    def required_capabilities(cls, inputs: Any) -> tuple[str, ...]:
        """主功放扫描必用 DUT 电源能力；驱动模式开启时才要求驱动电源能力。

        输入契约与构造器一致：独立调用本方法（例如装配层查询能力）也必须传入正式
        输入模型，不能因为类型不符而静默少报驱动电源能力。
        """
        if not isinstance(inputs, AmplifierMeasurementInputs):
            raise TypeError(
                "AmplifierMeasurementService.required_capabilities 的输入必须是 "
                f"AmplifierMeasurementInputs，收到 {type(inputs).__name__}"
            )
        capabilities = SIGNAL_MEASUREMENT_CAPABILITIES + DUT_POWER_CAPABILITIES
        if inputs.driver_enabled:
            capabilities += DRIVER_POWER_CAPABILITIES
        return capabilities

    def _plan_scan_points(
        self, frequency: Frequency
    ) -> tuple[AmplifierScanPoint, ...]:
        """在触碰仪器之前确定整组扫描点。

        计划计算与源功率范围预检属于纯计算，集中在
        :mod:`application.measurements.amplifier_scan_plan`：驱动模式只读取已完成
        的目标映射；无驱动模式把每个目标 DUT 输入按线①反算成源功率，并对整组点做
        范围预检。两种模式的失败都发生在任何仪器动作之前，因此不会留下“扫到一半
        才发现目标表或源功率不可用”的半成品运行。

        返回 ``(目标 DUT 输入, 实际下发的源功率, 驱放输出或 None)``。无驱动模式
        的第三项恒为 ``None``，``input_power_dut`` 直接记录第一项，不再二次扣减线损。
        """
        return plan_amplifier_scan_points(
            self.inputs,
            frequency,
            loss_table=self.loss_table,
            driver_targets=self._driver_targets,
        )

    def perform_power_sweep(
        self,
        frequency: float,
        *,
        frequency_index: int = 0,
        frequency_count: int = 1,
        scan_points: tuple[AmplifierScanPoint, ...] | None = None,
        scan_round_number: int | None = None,
    ) -> dict[str, Any]:
        """公开直接扫频入口：在任何仪器/硬件动作前先核验保护与租约授权。

        - 活动保护（``protection.blocks_resume``）：一律抛 ``AmplifierProtectionError``
          （``reason_code='protection_active'``），仪器零调用、不做多余下电动作；
        - 保护触发过的任务或生命周期 ``PROTECTION_BLOCKED``：必须存在合法同租约握手
          （``ACTIVE`` attempt + 匹配 ``RecoveryRecord``）才可扫频，不能靠闭合轮行、
          新轮次行、``scan_points``/``scan_round_number`` 参数或 caller flags 放行；
        - 从未触发保护的一般扫描保持原兼容行为（门禁通过后走私有已授权核心）。
        """
        if frequency_count < 1:
            raise ValueError("frequency_count 必须至少为 1")
        if not 0 <= frequency_index < frequency_count:
            raise ValueError("frequency_index 必须落在 [0, frequency_count) 内")
        if scan_round_number is not None:
            if isinstance(scan_round_number, bool) or not isinstance(scan_round_number, int) or scan_round_number < 1:
                raise ValueError("scan_round_number 必须是正整数或 None")
        self._guard_public_power_sweep(float(frequency), scan_round_number)
        if self._resume_store is None or self._stage_task_id is None:
            return self._perform_power_sweep_authorized(
                frequency,
                frequency_index=frequency_index,
                frequency_count=frequency_count,
                scan_points=scan_points,
                scan_round_number=scan_round_number,
            )
        try:
            return self._perform_power_sweep_authorized(
                frequency,
                frequency_index=frequency_index,
                frequency_count=frequency_count,
                scan_points=scan_points,
                scan_round_number=scan_round_number,
            )
        except (MeasurementError, ResumeStoreError, MeasurementCancelled):
            # 公开直接调用缺少 run() 的 finally 清理：一旦开测后异常退出必须补安全下电
            # （门禁拒绝发生在本 try 之外，保护 active 拒绝仍为仪器零调用）。
            self._cleanup_after_run()
            raise

    def _guard_public_power_sweep(
        self, frequency_ghz: float, scan_round_number: int | None
    ) -> None:
        """公开 ``perform_power_sweep`` 专用门禁（纯只读存储与状态机判断，零仪器动作）。"""
        if self._resume_store is None or self._stage_task_id is None:
            return
        summary = self._resume_store.read_summary(self._stage_task_id)
        protection = summary.protection
        if protection is not None and protection.blocks_resume:
            raise AmplifierProtectionError(
                "DUT 输入功率保护尚未由操作者排除，禁止公开直接扫频",
                reason_code="protection_active",
            )
        if self._store_is_read_only(self._resume_store):
            raise MeasurementError("只读续测存档不允许公开扫频写入")
        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            raise MeasurementError(
                f"主功放存档交付状态为 {summary.delivery_status.value}，不允许公开直接扫频写入"
            )
        detail = self._load_detail()
        resolution = self._protection_resolution(summary, detail)
        # 保护行缺失/写失败/触发后未持久化/状态矛盾：无法确认时一律拒绝，绝不按未触发放行。
        self._reject_unknown_protection(resolution)
        protection_history = (
            resolution.protection is not None and resolution.protection.triggered
        )
        if (
            summary.resume_state is not ResumeLifecycleState.PROTECTION_BLOCKED
            and not protection_history
        ):
            # 未受保护一般扫描兼容（保护从未触发且当前非保护阻断生命周期）。
            return

        handshake = self._lease_authorized_resume(detail, summary)
        if handshake is None:
            self._reject_direct_protection_resume(summary, protection, detail)
        assert handshake is not None
        if protection_history:
            closed_progress = set(self._progress_closed_frequencies(detail))
            protection_needs_rescan = self._protection_still_requires_priority_rescan(
                detail, protection, closed_progress
            )
            if protection_needs_rescan:
                start = handshake[0]
                if (
                    start.reason != "protection_rescan"
                    or abs(float(start.frequency_ghz) - float(frequency_ghz)) > 1e-9
                ):
                    raise AmplifierProtectionError(
                        "保护触发频点尚未完成授权重扫，公开扫频须指向租约授权的保护重扫触发频点",
                        reason_code="protection_rescan_start_required",
                    )
            # 保护后公开扫频只允许新建更大轮次，禁止指定改写既有轮次。
            max_existing_round = max(
                max((int(r.scan_round) for r in detail.rounds), default=0),
                int(self._load_progress().scan_round),
            )
            if scan_round_number is not None and scan_round_number <= max_existing_round:
                raise AmplifierProtectionError(
                    "保护后授权扫频必须新建扫描轮次，不允许复用既有轮号",
                    reason_code="protection_rescan_requires_new_round",
                )

    def _perform_power_sweep_authorized(
        self,
        frequency: float,
        *,
        frequency_index: int = 0,
        frequency_count: int = 1,
        scan_points: tuple[AmplifierScanPoint, ...] | None = None,
        scan_round_number: int | None = None,
    ) -> dict[str, Any]:
        """已授权上下文内的单频点扫描核心（内部 ``run`` 路径或公开门禁通过后调用）。

        ``frequency_index`` / ``frequency_count`` 描述本频点在整次主功放测量里的
        位置：进度始终是 0～1 的整体比例，不在每个频点重新从 0 开始。只扫单个频点
        的调用方保留默认值，此时整体进度就等于本频点进度。

        压缩提前结束是正常完成：进度只累计真实已采样的有效计划功率点，不补写未采样点、
        不为视觉边界伪造满额进度事件（仅无 checkpoint 的 legacy 路径保留本地频点边界
        补发兼容）；DUT 输入功率保护触发时属于异常停止，不补发结尾进度，且不调用
        ``calculate_compression_result``，直接返回显式非完整保护结果。

        S2.4：显式注入 ``resume_store``（或提供 ``checkpoint`` 且给定轮次/适配器）时，
        每个完成补偿与供电采样的有效功率点立即经提交适配器写入当前频点专属
        ``ScanRound``；正常扫完最后一点或压缩早停点在同一事务闭合该轮并写入
        ``completed_frequencies`` 标记，保护触发轮标为 ``PROTECTION_ABORTED`` 并写入
        ``ProtectionRecord``。未注入时完全保持旧兼容行为。
        """
        if frequency_count < 1:
            raise ValueError("frequency_count 必须至少为 1")
        if not 0 <= frequency_index < frequency_count:
            raise ValueError(
                "frequency_index 必须落在 [0, frequency_count) 内"
            )
        if scan_round_number is not None:
            if isinstance(scan_round_number, bool) or not isinstance(scan_round_number, int) or scan_round_number < 1:
                raise ValueError("scan_round_number 必须是正整数或 None")
        compression_value = self.compression_value
        attenuator_value = self.attenuator_value
        frequency_value = Frequency.from_ghz(frequency)
        maximum = self.inputs.max_dut_input_power.dbm
        # 先解析/预检整组点，再执行任何仪器动作：目标表缺频点、线损缺失或源功率
        # 越界都必须在 set_power/set_frequency/rf_output_on 之前暴露。整次运行已预检
        # 时直接复用同一份点列，恢复重扫不会重新计算或消费不同来源。
        if scan_points is None:
            planned_points = self._plan_scan_points(frequency_value)
        elif isinstance(scan_points, tuple) and all(
            isinstance(point, AmplifierScanPoint) for point in scan_points
        ):
            planned_points = scan_points
        else:
            raise TypeError("scan_points 必须是 AmplifierScanPoint 元组")

        persist_capable = self._can_persist_points()
        round_number = scan_round_number
        if persist_capable and round_number is None:
            if self._resume_enabled and self._resume_store is not None:
                round_number = self._next_scan_round_number(self._load_detail())
            else:
                # checkpoint-only 委托不读取私有 ``checkpoint._store``：以适配器公开
                # ``progress``（含 initial_progress 种子）和本实例已分配轮次为下界新建轮次，
                # 避免复用/改写已闭合旧轮；跨实例委托可经 ``initial_progress`` 传入公开进度。
                progress_snapshot = getattr(self.checkpoint, "progress", None)
                last_progress_round = int(getattr(progress_snapshot, "scan_round", 0) or 0)
                round_number = (
                    max(last_progress_round, max(self._allocated_rounds, default=0)) + 1
                )
        if persist_capable and round_number is not None:
            self._allocated_rounds.add(round_number)
        round_started_at = self._round_start_times.get(round_number) if round_number is not None else None
        if round_started_at is None:
            round_started_at = _utc_now_text()
            if round_number is not None:
                self._round_start_times[round_number] = round_started_at
        prior_closed_in_round = (
            self._prior_closed_markers_for(round_number)
            if persist_capable and round_number is not None
            else set()
        )
        prior_round_points: tuple[CommittedPoint, ...] = ()
        if persist_capable and round_number is not None and self._resume_store is not None:
            detail_snapshot = self._load_detail()
            prior_round_points = tuple(
                item for item in detail_snapshot.points
                if item.point.scan_round == round_number
                and item.is_counted_valid_point
            )
        local_round_points: list[CommittedPoint] = []
        committed_freqs_this_round: set[float] = set(prior_closed_in_round)

        # 驱动链路的初始化设定也受驱放输入上限约束；无驱动模式保持原来的 -40 dBm。
        initial_source_power = -40.0
        if self.inputs.driver_enabled:
            limit = self.inputs.driver_max_input_power
            # DTO 已保证驱动模式必填，保留防御式检查，避免未来绕开 DTO 时无界下发。
            if limit is None:
                raise AmplifierInputError("驱动模式缺少驱放最大输入功率")
            initial_source_power = min(initial_source_power, limit.dbm)
        self.inst_ctrl.set_power(initial_source_power)
        self.inst_ctrl.set_frequency(frequency)
        self.inst_ctrl.set_center_frequency(frequency)
        self.inst_ctrl.set_span(DEFAULT_MEASUREMENT_SPAN_MHZ)
        supplies = self.inputs.dut_supplies()
        # 效率只读用户指定的漏极路由（来自冻结的 test_plan.drain_channel）。多条
        # 漏极各自取电压 × 电流后相加；其它 DUT 通道照常逐通道采样并写入结果，但
        # 不参与 dc_power 求和。
        drain_routes = frozenset(self.inputs.drain_channel.routes)
        if not drain_routes:  # 构造阶段已拒绝；保留防御，避免静默算出 0 效率
            raise AmplifierInputError(
                "主功放测量必须指定至少一个漏极通道（drain_channel）："
                "效率计算读取这些物理通道的电压/电流并求和"
            )
        data = {"input_power_dut": [], "output_power_dut": [], "gain": [], "sg_power": [],
                "voltages": [], "currents": [], "dc_power": [], "efficiency": []}
        point_count = max(len(planned_points), 1)
        frequency_complete = True
        # 检测到保护越限即置真：该状态是不可清除的，必须先于任何会抛异常的回调/事件
        # 设置，保证回调异常在 finally 里也不会把 armed 清成 False（fail-closed）。
        protection_detected = False
        last_progress = 0.0
        baseline = None
        baseline_points = 3
        compression_type = f"{compression_value.db:g}dB"
        protection_info: dict[str, Any] | None = None
        # 在保护监测的 RF 扫描（rf_output_on）之前显式持久化 armed；写失败即阻止本次扫描
        # （非 best-effort），确保触发后即便事实/中止轮写入失败仍 fail-closed。
        self._arm_protection_guard()
        try:
            self._check_cancelled()
            self.inst_ctrl.rf_output_on()
            for index, (dut_target, sg_set, driver_output) in enumerate(planned_points):
                self._check_cancelled()
                # 无驱动模式记录的 DUT 输入就是目标点本身（不再二次扣减线损），
                # 源功率是反算后实际下发的设定值；驱动模式的源功率与 DUT 输入
                # 都来自已完成的目标映射。
                sg_power = sg_set
                dut_input = driver_output if driver_output is not None else dut_target
                if dut_input.dbm > maximum:
                    # 先置“保护已检测/频点未确认不可清除”，再执行任何会抛异常的回调或
                    # 事件发布；这样 MessageEvent/StoppedEvent sink 抛异常时，finally 仍
                    # 保持 armed=True 而不 disarm，恢复侧解析为 unknown。
                    protection_detected = True
                    frequency_complete = False
                    reason_text = (
                        f"DUT 输入保护触发: {frequency} GHz, {dut_input.dbm:.2f} dBm > {maximum:.2f} dBm"
                    )
                    self._message(reason_text)
                    _publish(
                        self.event_sink,
                        StoppedEvent(self.run_id, reason="DUT 输入功率保护", emergency=True),
                    )
                    trigger_point = self._protection_trigger_identity(
                        frequency, dut_target, round_number
                    )
                    protection_info = {
                        "trigger_reason": reason_text,
                        "reason_code": "dut_input_power_protection",
                        "frequency_ghz": frequency,
                        "triggered_index": index,
                        "target_input_power_dbm": dut_target.dbm,
                        "driver_output_power_dbm": driver_output.dbm if driver_output is not None else None,
                        "estimated_dut_input_power_dbm": dut_input.dbm,
                        "max_dut_input_power_dbm": maximum,
                        "power_dbm": dut_target.dbm,
                        "scan_round": round_number,
                        "triggered_point": trigger_point,
                        "logged": False,
                    }
                    if (
                        self._resume_store is not None
                        and self._stage_task_id is not None
                        and round_number is not None
                        and trigger_point is not None
                    ):
                        protection_info = self._persist_protection_event(
                            protection_info,
                            round_number=round_number,
                            started_at=round_started_at,
                            trigger_identity=trigger_point,
                            scanned_frequency=frequency,
                        )
                    self._last_protection_payload = self._build_protection_sweep_payload(
                        compression_type=compression_type,
                        data=data,
                        protection_info=protection_info,
                    )
                    break
                self.inst_ctrl.set_power(sg_power.dbm)
                self._wait_or_cancel(self.settle_delay_s)
                raw = self.inst_ctrl.measure_power_with_average()
                output = compensate_amplifier_output_power(
                    PowerDbm(raw),
                    frequency_value,
                    self.loss_table,
                    attenuator_value,
                )
                voltage, current = {}, {}
                drain_power: dict[SupplyChannel, float] = {}
                for supply_id, channels in supplies.items():
                    for channel in channels:
                        route = SupplyChannel(supply_id=supply_id, channel=channel)
                        measured_voltage = self.inst_ctrl.read_voltage(supply_id, channel)
                        measured_current = self.inst_ctrl.read_current(supply_id, channel)
                        # 结果键沿用历史 ``supply_id_channel`` 拼接格式（结果兼容）；
                        # 但物理路由选择只比较 SupplyChannel：路由两段都允许下划线，
                        # 不同路由可能拼出同一个键，绝不能用键反推漏极。
                        key = f"{supply_id}_{channel}"
                        voltage[key] = measured_voltage
                        current[key] = measured_current
                        if route in drain_routes:
                            drain_power[route] = measured_voltage * measured_current
                # dc_power 的语义是「全部漏极的直流功率之和」：其余通道只进结果列。
                missing = drain_routes.difference(drain_power)
                if missing:
                    tokens = "、".join(sorted(route.token for route in missing))
                    raise AmplifierInputError(
                        "漏极通道 {routes} 不在此次 DUT 采样通道中，无法计算效率".format(
                            routes=tokens
                        )
                    )
                dc_power = sum(drain_power.values())
                gain = calculate_gain(output, dut_input)
                efficiency = calculate_efficiency(output, PowerWatt(dc_power))
                data["sg_power"].append(sg_power.dbm)
                data["input_power_dut"].append(dut_input.dbm)
                data["output_power_dut"].append(output.dbm)
                data["gain"].append(gain.db)
                data["voltages"].append(voltage); data["currents"].append(current)
                data["dc_power"].append(dc_power); data["efficiency"].append(efficiency.percent)
                if len(data["gain"]) == baseline_points:
                    baseline = calculate_small_signal_gain(map(Decibels, data["gain"]), baseline_points)
                compression_reached = (
                    baseline is not None
                    and index >= baseline_points
                    and (baseline - gain).db >= compression_value.db
                )
                realtime_payload = {
                    "frequency": frequency,
                    "sweep_data": {key: list(value) for key, value in data.items()},
                    "compression_type": compression_type,
                    "small_signal_gain_db": baseline.db if baseline is not None else None,
                    "current_point": {"sg_power": sg_power.dbm, "dut_input_power": dut_input.dbm,
                                      "output_power": output.dbm, "gain": gain.db,
                                      "efficiency": data["efficiency"][-1],
                                      "dc_power": dc_power},
                }
                last_progress = (
                    frequency_index + (index + 1) / point_count
                ) / frequency_count
                if compression_reached:
                    frequency_complete = True

                committed_via_store = False
                if self.checkpoint is not None and round_number is not None and self._stage_task_id is not None:
                    point_values = {
                        "target_input_power_dbm": float(dut_target.dbm),
                        "input_power_dut_dbm": float(dut_input.dbm),
                        "sg_power_dbm": float(sg_power.dbm),
                        "output_power_dut_dbm": float(output.dbm),
                        "gain_db": float(gain.db),
                        "dc_power_w": float(dc_power),
                        "efficiency_percent": float(efficiency.percent),
                        "voltages": dict(voltage),
                        "currents": dict(current),
                        "compression_db": float(compression_value.db),
                        "compression_reached": bool(compression_reached),
                    }
                    point = CommittedPoint(
                        point=LogicalPointIdentity(
                            stage_task_id=self._stage_task_id,
                            measurement_type=STAGE_SPECS[STAGE_AMPLIFIER].measurement_type,
                            scan_round=round_number,
                            frequency_ghz=float(frequency),
                            power_dbm=float(dut_target.dbm),
                            kind=POINT_KIND_TARGET,
                        ),
                        values=point_values,
                        valid=True,
                        complete=True,
                    )
                    local_round_points.append(point)
                    closes_frequency = self._is_frequency_closure_satisfied(
                        frequency, round_number, prior_round_points, local_round_points
                    )
                    committed_freqs_this_round.update(prior_closed_in_round)
                    if closes_frequency:
                        committed_freqs_this_round.add(frequency)
                    markers = self._markers_for_round(
                        round_number, committed_freqs_this_round
                    )
                    scan_round = self._build_scan_round_for_commit(
                        round_number,
                        round_started_at,
                        close_frequency=closes_frequency,
                    )
                    self._commit_amplifier_point(
                        point,
                        markers=markers,
                        scan_round=scan_round,
                        realtime_data=realtime_payload,
                        publish_progress=True,
                    )
                    committed_via_store = True
                if not committed_via_store:
                    _publish(
                        self.event_sink,
                        RealtimeDataEvent(
                            self.run_id,
                            measurement=self.measurement_type,
                            data=realtime_payload,
                        ),
                    )
                    self._progress(last_progress, "scan")
                if compression_reached:
                    break
            # 无提交适配器的 legacy 路径保留本频点本地边界进度补发（避免下一频点回退）。
            # 提交模式（含 checkpoint-only 适配器）进度只反映持久化真实有效已采样点的
            # 并集比例，由提交适配器在 commit_point 成功后发出；压缩早停不补写未采样点，
            # 也不为满足视觉边界伪造 1.0 进度事件。
            if frequency_complete and self.checkpoint is None:
                boundary = (frequency_index + 1) / frequency_count
                if last_progress < boundary:
                    self._progress(boundary, "scan")
        finally:
            finish_local_action(
                self.inst_ctrl.rf_output_off,
                check_cancelled=self._check_cancelled,
                label="扫频后的 RF 关闭",
                defer_successful_cancellation=True,
            )
            # 仅当本次频点已确认未触发保护（frequency_complete 为真且未检测到保护）
            # 才复位 armed；保护触发或未确认（含回调异常）时保持 armed 事实。
            if frequency_complete and not protection_detected:
                self._disarm_protection_guard()
        if not frequency_complete:
            payload = self._build_protection_sweep_payload(
                compression_type=compression_type,
                data=data,
                protection_info=protection_info,
            )
            self._last_protection_payload = payload
            return payload
        result = calculate_compression_result(
            [Decibels(value) for value in data["gain"]],
            [PowerDbm(value) for value in data["input_power_dut"]],
            [PowerDbm(value) for value in data["output_power_dut"]],
            [Percent(value) for value in data["efficiency"]],
            [PowerDbm(value) for value in data["sg_power"]],
            compression_value,
            small_gain_points=baseline_points,
        )
        return {"compression_type": compression_type,
                "status": "completed",
                "frequency_complete": True,
                "protection_triggered": False,
                "compression_point": result.compression_point.to_mapping(),
                "small_signal_gain": result.small_signal_gain.db, "sweep_data": data,
                "compression_achieved": result.compression_achieved}

    @staticmethod
    def _build_protection_sweep_payload(
        *,
        compression_type: str,
        data: Mapping[str, Any],
        protection_info: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        info = dict(protection_info or {})
        info.pop("triggered_point", None)
        return {
            "status": "protection_aborted",
            "complete": False,
            "frequency_complete": False,
            "protection_triggered": True,
            "protection": info,
            "trigger_reason": info.get("trigger_reason", "DUT 输入功率保护"),
            "reason_code": info.get("reason_code", "dut_input_power_protection"),
            "compression_type": compression_type,
            "compression_point": None,
            "small_signal_gain": None,
            "compression_achieved": False,
            "sweep_data": {key: list(values) for key, values in data.items()},
        }

    def _protection_trigger_identity(
        self, frequency: float, dut_target: PowerDbm, round_number: int | None
    ) -> LogicalPointIdentity | None:
        if self._stage_task_id is None:
            return None
        return LogicalPointIdentity(
            stage_task_id=self._stage_task_id,
            measurement_type=STAGE_SPECS[STAGE_AMPLIFIER].measurement_type,
            scan_round=int(round_number or 1),
            frequency_ghz=float(frequency),
            power_dbm=float(dut_target.dbm),
            kind=POINT_KIND_TARGET,
        )

    def _can_persist_points(self) -> bool:
        return self.checkpoint is not None and self._stage_task_id is not None

    def _load_detail(self) -> Any:
        if self._resume_store is None or self._stage_task_id is None:
            raise MeasurementError("主功放未注入续测存档，无法读取存档明细")
        return self._resume_store.load_task(self._stage_task_id)

    def _protection_resolution(self, summary: Any, detail: Any) -> Any:
        """用持久事实解析保护状态：保护行缺失/矛盾/无法确认时判为未知。"""
        return resolve_protection_state(
            summary.protection,
            stage=STAGE_AMPLIFIER,
            resume_state=summary.resume_state,
            rounds=getattr(detail, "rounds", ()),
            attempts=getattr(detail, "attempts", ()),
            last_interruption=getattr(summary, "last_interruption", None),
        )

    def _reject_unknown_protection(self, resolution: Any) -> None:
        """保护状态无法确认：保留存档、阻止开测、端口/仪器零调用。"""
        if resolution.status == PROTECTION_STATE_UNKNOWN:
            raise AmplifierProtectionError(
                "保护状态无法确认（保护记录缺失或与持久事实矛盾），"
                "已保留存档并阻止主功放开测",
                reason_code="protection_state_unknown",
            )

    def _arm_protection_guard(self) -> bool:
        """在保护监测的 RF 扫描（``rf_output_on``）之前显式持久化 ``armed=True``。

        该写发生在保护监测开始之前（可能晚于低功率/频率/上电等准备动作，但一定早于
        RF 输出）且不是 best-effort：写失败会阻止本次扫描，因此保护触发后即便触发
        记录/中止轮的写入失败，存档仍保留 ``armed`` 事实，恢复侧 fail-closed。
        返回是否实际写入（未启用续测存档时返回 ``False``）。
        """
        store = self._resume_store
        if store is None or self._stage_task_id is None:
            return False
        summary = store.read_summary(self._stage_task_id)
        protection = summary.protection
        if protection is not None and protection.armed:
            return False
        if protection is None:
            protection = ProtectionRecord(
                stage_task_id=self._stage_task_id,
                triggered=False,
                active=False,
                operator_cleared=False,
            )
        store.save_protection(self._stage_task_id, replace(protection, armed=True))
        persisted = store.read_summary(self._stage_task_id).protection
        if persisted is None or not persisted.armed:
            # 存档无法持久化 armed（例如旧档缺列）：绝不在保护状态不可确认时开测。
            raise ResumeStoreError(
                "保护风险窗口标记 armed 未能持久化，拒绝在保护状态不可确认时开测",
                stage_task_id=self._stage_task_id,
                operation="save_protection",
            )
        return True

    def _disarm_protection_guard(self) -> None:
        """确认本次未触发保护的安全结束后复位 ``armed=False``。

        只在本次扫描已确认未触发保护（``frequency_complete`` 为真）时调用，绝不覆盖
        触发/清除中的保护事实；复位失败保持 ``armed=True``（保守 fail-closed）。
        """
        store = self._resume_store
        if store is None or self._stage_task_id is None:
            return
        try:
            summary = store.read_summary(self._stage_task_id)
            protection = summary.protection
            if protection is None or not protection.armed:
                return
            store.save_protection(
                self._stage_task_id, replace(protection, armed=False)
            )
        except ResumeStoreError:
            return

    def _prior_closed_markers_for(self, round_number: int) -> set[float]:
        """仅通过冻结端口 ``read_progress`` 读取当前进度轮的已闭合频点标记。"""
        if (
            not self._resume_enabled
            or self._resume_store is None
            or self._stage_task_id is None
        ):
            return set()
        progress = self._resume_store.read_progress(self._stage_task_id)
        if progress.scan_round != round_number:
            return set()
        return set(progress.markers.completed_frequencies)

    def _next_scan_round_number(self, detail: Any | None = None) -> int:
        if self._stage_task_id is None or self._resume_store is None:
            raise MeasurementError("缺少续测 stage_task_id 或 resume_store，无法分配新轮次")
        loaded = detail if detail is not None else self._load_detail()
        progress_round = self._resume_store.read_progress(self._stage_task_id).scan_round
        protection = self._resume_store.read_summary(self._stage_task_id).protection
        protection_rounds: list[int] = []
        if protection is not None and protection.triggered:
            if protection.triggered_round is not None:
                protection_rounds.append(int(protection.triggered_round))
            if protection.triggered_point is not None:
                protection_rounds.append(int(protection.triggered_point.scan_round))
        maximum = max(
            [int(item.scan_round) for item in loaded.rounds]
            + [int(item.point.scan_round) for item in loaded.points]
            + [int(progress_round)]
            + list(self._allocated_rounds)
            + protection_rounds
            + [0]
        )
        candidate = maximum + 1
        self._allocated_rounds.add(candidate)
        return candidate

    def _markers_for_round(
        self, round_number: int, completed_frequencies: set[float]
    ) -> CompletionMarkers:
        assert self._stage_task_id is not None
        ordered = tuple(
            frequency
            for frequency in (self._grid.frequencies if self._grid is not None else ())
            if frequency in completed_frequencies
        )
        extra = tuple(
            sorted(f for f in completed_frequencies if f not in set(ordered))
        )
        return CompletionMarkers(
            stage_task_id=self._stage_task_id,
            scan_round=round_number,
            completed_frequencies=ordered + extra,
        )

    def _build_scan_round_for_commit(
        self,
        round_number: int,
        started_at: str,
        *,
        close_frequency: bool,
    ) -> ScanRound:
        assert self._stage_task_id is not None
        started = self._round_start_times.get(round_number, started_at)
        ended: str | None = None
        if close_frequency:
            ended = max(_utc_now_text(), started)
        return ScanRound(
            stage_task_id=self._stage_task_id,
            scan_round=round_number,
            status=(
                ScanRoundStatus.COMPLETED if close_frequency else ScanRoundStatus.IN_PROGRESS
            ),
            started_at=started,
            ended_at=ended,
            protection_triggered=False,
        )

    def _is_frequency_closure_satisfied(
        self,
        frequency: float,
        round_number: int,
        prior_round_points: tuple[CommittedPoint, ...],
        local_round_points: list[CommittedPoint],
    ) -> bool:
        """用领域闭合判据复核本频点已采样点集（含当前点）能否闭合。

        与 ``evaluate_measurement_completion`` / SQLite 发布守卫共用同一函数，
        因此只有满足真实闭合（短网格扫满、或连续前缀压缩早停）才传 COMPLETED
        与 ``completed_frequencies`` 标记；中途停止/保护/非闭合早停保持未闭合。
        """
        if self._grid is None or self._stage_task_id is None:
            return False
        merged = {
            item.point.power_dbm: item
            for item in prior_round_points
            if abs(item.point.frequency_ghz - frequency) <= 1e-9
        }
        for item in local_round_points:
            merged[item.point.power_dbm] = item
        return amplifier_frequency_round_closure_valid(
            tuple(merged.values()),
            frequency_ghz=float(frequency),
            scan_round=round_number,
            grid=self._grid,
            closed=True,
            protected=False,
        )

    def _commit_amplifier_point(
        self,
        point: CommittedPoint,
        *,
        markers: CompletionMarkers,
        scan_round: ScanRound,
        realtime_data: Mapping[str, Any],
        publish_progress: bool,
    ) -> Any | None:
        try:
            return self._commit_checkpoint(
                point,
                markers=markers,
                scan_round=scan_round,
                realtime_data=realtime_data,
                progress_stage="scan",
                measurement=self.measurement_type,
                publish_realtime=True,
                publish_progress=publish_progress,
            )
        except ResumeStoreError as error:
            self._handle_storage_failure(error)
            raise

    def _handle_storage_failure(self, error: ResumeStoreError) -> None:
        failure = (
            None
            if self.checkpoint is None
            else getattr(self.checkpoint, "last_storage_failure", None)
        )
        already_reported = (
            failure is not None
            and getattr(failure, "error", None) is error
            and bool(getattr(self.checkpoint, "last_storage_failure_alarm_published", False))
        )
        if already_reported:
            try:
                self.request_safety_shutdown(error)
            except MeasurementError:
                pass
            return
        if any(item is error for item in self._reported_storage_errors):
            return
        self._reported_storage_errors.append(error)
        callback_errors: list[BaseException] = []
        PointCommitAdapter._attempt_safely(
            callback_errors, lambda: self.request_safety_shutdown(error)
        )
        if self.event_sink is not None:
            position = (
                None
                if self.checkpoint is None
                else getattr(self.checkpoint, "last_success_position", None)
            )
            PointCommitAdapter._attempt_safely(
                callback_errors,
                lambda: self.event_sink.publish(
                    MessageEvent(
                        self.run_id,
                        message=(
                            f"Resume storage failed: {error}; "
                            f"last committed position: {position or 'none'}"
                        ),
                        level="error",
                    )
                ),
            )
        for callback_error in callback_errors:
            error.add_note(
                f"主功放续测存档失败通知回调异常 ({type(callback_error).__name__}): {callback_error}"
            )

    def _persist_protection_event(
        self,
        protection_info: Mapping[str, Any],
        *,
        round_number: int,
        started_at: str,
        trigger_identity: LogicalPointIdentity,
        scanned_frequency: float,
    ) -> dict[str, Any]:
        """持久化保护事实与 ``PROTECTION_ABORTED`` 轮次（主控 S3.1/S3.2 边界裁决）。

        S2.4 服务不自行调用 ``save_attempt``/``save_recovery`` 写入或关闭任何测量
        尝试、不推进生命周期：测量尝试的开闭由同一 ``ResumeSessionLease`` 持有者负责。
        由于 ``active=True`` 的保护记录本身使生命周期为 ``PROTECTION_BLOCKED``
        （``summary.protection.blocks_resume``），保护阻断在租约收尾 ACTIVE 尝试前后均保持。
        保护事实写入失败时仍尽力落一条 ``PROTECTION_ABORTED`` 轮作为“保护确曾触发”的
        独立持久证据，并以 ``AmplifierProtectionError``（``protection_persist_failed``）
        上报，使保护状态无法确认时 fail-closed 而非被当作未触发；报警/停机/清理由
        ``_handle_storage_failure`` 与 ``finally`` 照常执行，且保护轮永不进入正式曲线。
        """
        store = self._resume_store
        assert store is not None and self._stage_task_id is not None
        info = dict(protection_info)
        try:
            summary = store.read_summary(self._stage_task_id)
            if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
                return info
            detail = store.load_task(self._stage_task_id)
            existing_round = next(
                (item for item in detail.rounds if item.scan_round == round_number),
                None,
            )
            now = max(_utc_now_text(), started_at)
            record = ProtectionRecord(
                stage_task_id=self._stage_task_id,
                triggered=True,
                active=True,
                operator_cleared=False,
                trigger_reason=str(info.get("trigger_reason") or "DUT 输入功率保护"),
                triggered_round=round_number,
                triggered_point=trigger_identity,
            )
            aborted_round = ScanRound(
                stage_task_id=self._stage_task_id,
                scan_round=round_number,
                status=ScanRoundStatus.PROTECTION_ABORTED,
                started_at=existing_round.started_at if existing_round is not None else started_at,
                ended_at=now,
                protection_triggered=True,
            )
            # 先写保护事实再结束当前轮：即便后续轮状态写入失败，保护事实也已落库阻断。
            try:
                store.save_protection(self._stage_task_id, record)
            except ResumeStoreError as protection_error:
                # 保护事实写入失败（含触发后落库前被中断）：仍尽力落一条
                # ``PROTECTION_ABORTED`` 轮作为“保护确曾触发”的独立持久证据，使恢复时
                # 无法把缺失的保护行当作未触发/已清除；随后以保护类型错误上报（保护确已
                # 触发），让租约持有方把本次尝试收尾为 PROTECTION_ABORTED。
                try:
                    store.save_scan_round(self._stage_task_id, aborted_round)
                except ResumeStoreError:
                    pass
                self._handle_storage_failure(protection_error)
                raise AmplifierProtectionError(
                    "保护事实写入失败，已保留存档并阻止后续续测: " f"{protection_error}",
                    reason_code="protection_persist_failed",
                    protection_result=info,
                ) from protection_error
            # 保护事实已落库后再结束当前轮。
            store.save_scan_round(self._stage_task_id, aborted_round)
            info["logged"] = True
            info["frequency_ghz"] = float(scanned_frequency)
        except ResumeStoreError as error:
            self._handle_storage_failure(error)
            raise
        return info

    def _sweep_with_recovery(
        self, frequency, *, frequency_index, frequency_count, scan_points=None,
        scan_round_number: int | None = None, _internal_token: object | None = None,
    ):
        """执行单频点扫描；通信故障恢复后整频点新建扫描轮次重扫。

        恢复成功后通过 ``on_before_retry`` 把上一轮（若仍 ``IN_PROGRESS``）标记为
        ``INTERRUPTED``（只读保留），随后下一次 ``perform_power_sweep`` 以
        ``scan_round_number=None`` 自动分配 ``max(库内轮次, 已分配轮次)+1`` 的新轮次。
        ``_internal_token`` 仅由对象内部 ``run`` 路径传入实例私有令牌；未持有效令牌
        的外部调用一律回落到受门禁保护的公开 ``perform_power_sweep``。
        """
        resumable_round_tracking = (
            self._resume_store is not None and self._stage_task_id is not None
        )

        def mark_interrupted_before_retry() -> None:
            if self._resume_store is None or self._stage_task_id is None:
                return
            try:
                detail = self._load_detail()
                now = _utc_now_text()
                for rnd in detail.rounds:
                    if rnd.status is not ScanRoundStatus.IN_PROGRESS:
                        continue
                    ended = max(now, rnd.started_at)
                    self._resume_store.save_scan_round(
                        self._stage_task_id,
                        ScanRound(
                            stage_task_id=self._stage_task_id,
                            scan_round=rnd.scan_round,
                            status=ScanRoundStatus.INTERRUPTED,
                            started_at=rnd.started_at,
                            ended_at=ended,
                            protection_triggered=False,
                        ),
                    )
            except ResumeStoreError as error:
                self._handle_storage_failure(error)
                raise

        def run_once() -> dict[str, Any]:
            effective_round = (
                scan_round_number if not retry_started[0] else None
            )
            if not resumable_round_tracking and scan_round_number is None and self.checkpoint is None:
                effective_round = None
            if _internal_token is self._internal_sweep_token:
                return self._perform_power_sweep_authorized(
                    frequency.ghz,
                    frequency_index=frequency_index,
                    frequency_count=frequency_count,
                    scan_points=scan_points,
                    scan_round_number=effective_round,
                )
            return self.perform_power_sweep(
                frequency.ghz,
                frequency_index=frequency_index,
                frequency_count=frequency_count,
                scan_points=scan_points,
                scan_round_number=effective_round,
            )

        retry_started = [False]

        def on_retry() -> None:
            retry_started[0] = True
            if resumable_round_tracking:
                mark_interrupted_before_retry()

        return self.recovery.sweep_with_recovery(
            run_once,
            frequency=frequency,
            on_before_retry=on_retry,
        )

    def _power_off_with_recovery(self, power_off: Callable[[], None]) -> None:
        """安全下电的通信故障恢复由恢复编排负责。"""
        self.recovery.power_off_with_recovery(power_off)

    def run(self) -> dict[str, Any]:
        if self._resume_enabled:
            return self._run_resumable()
        return self._run_legacy()

    def _run_legacy(self) -> dict[str, Any]:
        results = self._results
        protection_payload: dict[str, Any] | None = None
        try:
            self._check_cancelled()
            # 整次运行的扫描点必须在任何设备动作前确定：多频点配置里后一个频点的
            # 目标表或源功率问题，不能等前一个频点已经上电扫完才暴露。
            plans = plan_amplifier_run_points(
                self.inputs,
                loss_table=self.loss_table,
                driver_targets=self._driver_targets,
            )
            startup_settled = self._start_main_amplifier_power()
            if not startup_settled:
                self._wait_or_cancel(2)
            self._verify_main_amplifier_power()
            frequencies = tuple(self.inputs.frequencies)
            for frequency_index, frequency in enumerate(frequencies):
                self._check_cancelled()
                sweep = self._sweep_with_recovery(
                    frequency,
                    frequency_index=frequency_index,
                    frequency_count=len(frequencies),
                    scan_points=plans[frequency],
                    _internal_token=self._internal_sweep_token,
                )
                if _is_protection_payload(sweep):
                    # 保护频点不登记到正式 results，也不继续扫后续频点。
                    protection_payload = {
                        "status": "protection_aborted",
                        "complete": False,
                        "frequency_complete": False,
                        "protection_triggered": True,
                        "reason_code": sweep.get("reason_code", "dut_input_power_protection"),
                        "protection": sweep.get("protection", {}),
                        "trigger_reason": sweep.get("trigger_reason", "DUT 输入功率保护"),
                        "failed_frequency": frequency.key,
                        "results": dict(results),
                        "configuration_snapshot": dict(self.configuration_snapshot),
                    }
                    break
                results[frequency.key] = sweep
            if protection_payload is not None:
                result = protection_payload
            else:
                self._last_run_complete = True
                result = {
                    "status": "completed",
                    "complete": True,
                    "protection_triggered": False,
                    "results": results,
                    "configuration_snapshot": self.configuration_snapshot,
                }
        finally:
            self._cleanup_after_run()
        self._check_cancelled()
        if protection_payload is None:
            self._save(result)
        return result

    def _cleanup_after_run(self) -> None:
        """所有主功放运行路径共用的唯一安全清理入口（保持清理能力调用单点收敛）。"""
        self._finish_action(
            lambda: self._cleanup_amplifier(self.inst_ctrl.power_off_sequence),
            "主功放安全清理",
        )

    def _start_main_amplifier_power(self) -> bool:
        """建立主功放完整供电；返回是否已由安全门完成稳定等待。

        统一流程（:class:`MainAmplifierPowerPort`）先 RF OFF 回读、全量配置/保护准备，
        再依 DUT 后 Driver 顺序开启。已授权续测通过一次性 handoff 复用门内完成的
        供电和稳定等待。
        """
        inst = self.inst_ctrl
        if not isinstance(inst, MainAmplifierPowerPort):
            raise MeasurementError("主功放必须使用统一供电端口，拒绝降级为旧分组上电")
        channels = inst.main_amplifier_power_plan()
        handoff = self._power_ready_handoff
        if handoff is not None:
            handoff.consume(
                session=inst,
                stage_task_id=self._stage_task_id or self.run_id,
                channels=channels,
            )
            return True
        inst.power_on_main_amplifier(check_cancelled=self._check_cancelled)
        return False

    def _verify_main_amplifier_power(self) -> None:
        """首路 RF 前按完整应开范围核验供电。"""
        self.inst_ctrl.verify_main_amplifier_power(check_cancelled=self._check_cancelled)

    def _run_resumable(self) -> dict[str, Any]:
        protection_payload: dict[str, Any] | None = None
        try:
            plan = self._plan_resume()
            self._check_cancelled()
            if plan.mode == "complete_existing":
                self._last_run_complete = True
                return self._build_formal_payload_from_detail(self._load_detail())
            if plan.mode == "finalize_existing":
                result = self._try_finalize_completed_storage()
                self._last_run_complete = True
                return result

            plans = plan_amplifier_run_points(
                self.inputs,
                loss_table=self.loss_table,
                driver_targets=self._driver_targets,
            )
            startup_settled = self._start_main_amplifier_power()
            if not startup_settled:
                self._wait_or_cancel(2)
            self._verify_main_amplifier_power()
            total_frequencies = max(len(self.inputs.frequencies), 1)
            for position, frequency in enumerate(plan.pending_frequencies):
                self._check_cancelled()
                # 每扫一个频点前纯读复核保护阻断：若外部在运行中重新触发保护，
                # 立即抛保护异常停止后续扫描，绝不绕过保护状态。
                latest_summary = self._resume_store.read_summary(self._stage_task_id)
                if latest_summary.protection is not None and latest_summary.protection.blocks_resume:
                    raise AmplifierProtectionError(
                        "主功放运行中出现未清除的活动保护，禁止继续扫描",
                        reason_code="protection_active",
                    )
                frequency_index = next(
                    (
                        index for index, item in enumerate(self.inputs.frequencies)
                        if item.key == frequency.key
                    ),
                    position,
                )
                sweep = self._sweep_with_recovery(
                    frequency,
                    frequency_index=frequency_index,
                    frequency_count=total_frequencies,
                    scan_points=plans[frequency],
                    scan_round_number=None,
                    _internal_token=self._internal_sweep_token,
                )
                if _is_protection_payload(sweep):
                    protection_payload = {
                        "status": "protection_aborted",
                        "complete": False,
                        "frequency_complete": False,
                        "protection_triggered": True,
                        "reason_code": sweep.get("reason_code", "dut_input_power_protection"),
                        "protection": sweep.get("protection", {}),
                        "trigger_reason": sweep.get("trigger_reason", "DUT 输入功率保护"),
                        "failed_frequency": frequency.key,
                        "results": self._completed_formal_results_for_resume(),
                        "configuration_snapshot": dict(self.configuration_snapshot),
                    }
                    break
            if protection_payload is not None:
                self._last_run_complete = False
                result = protection_payload
            else:
                self._check_cancelled()
                result = self._try_finalize_completed_storage()
                self._last_run_complete = True
        except ResumeStoreError as error:
            self._handle_storage_failure(error)
            raise
        finally:
            self._cleanup_after_run()
        self._check_cancelled()
        return result

    def is_formal_result_complete(self) -> bool:
        """持久事实是否满足统一测量完成判据且无活动保护（仅使用冻结端口）。"""
        if not self._resume_enabled or self._grid is None or self._resume_store is None:
            return False
        try:
            detail = self._load_detail()
            if not self._all_frequencies_complete(detail):
                return False
            self._select_formal_rounds(detail)
        except ResumeStoreError as error:
            self._handle_storage_failure(error)
            raise
        except (MeasurementError, ValueError, ResumeContractError):
            return False
        return True

    def _load_progress(self) -> Any:
        if self._resume_store is None or self._stage_task_id is None:
            raise MeasurementError("主功放未注入续测存档，无法读取进度快照")
        return self._resume_store.read_progress(self._stage_task_id)

    def _progress_closed_frequencies(self, detail: Any) -> tuple[float, ...]:
        """持久进度快照 ``read_progress`` 的权威闭合频点集合（与存储发布判据同源）。

        SQLite ``_amplifier_union_progress`` 计算 ``valid_frequencies`` 时已强制要求
        最新进度选中轮为有效 ``COMPLETED`` 非保护轮、具备 ``CompletionMarkers`` 且
        正文闭合；缺 marker、缺点或非法轮次不会出现在其中，因此必入 ``pending`` 重扫。
        服务不再用 ``require_markers=False`` 自算另一套闭合集造成口径分裂。
        """
        del detail
        if self._resume_store is None or self._stage_task_id is None:
            return ()
        progress = self._load_progress()
        valid_freqs = tuple(float(value) for value in progress.valid_frequencies)
        if self._grid is None:
            return valid_freqs
        grid_freqs = {float(value) for value in self._grid.frequencies}
        return tuple(value for value in valid_freqs if value in grid_freqs)

    def _select_formal_rounds(self, detail: Any) -> dict[float, ScanRound]:
        """仅用端口 ``load_task`` 的轮次/点事实与 ``read_summary`` 保护事实选正式轮。"""
        assert self._grid is not None
        summary = detail.summary
        return select_amplifier_formal_rounds(
            detail.rounds,
            detail.points,
            self._grid,
            markers_by_round=None,
            require_all_frequencies=True,
            require_markers=False,
            protection=summary.protection,
        )

    def _completion_assessment(self, detail: Any) -> Any | None:
        """与存储/领域一致的测量完成判据（仅用端口事实，不传具体类标记扩展）。"""
        if self._grid is None:
            return None
        progress = self._load_progress()
        return evaluate_measurement_completion(
            markers=progress.markers,
            grid=self._grid,
            progress=progress,
            rounds=detail.rounds,
            protection=detail.summary.protection,
            points=detail.points,
        )

    def _all_frequencies_complete(self, detail: Any) -> bool:
        """全阶段完成口径：最新进度选中轮闭合、正式选轮覆盖全网格且无活动保护。"""
        assert self._grid is not None and self._resume_store is not None
        try:
            assessment = self._completion_assessment(detail)
            if assessment is None or not assessment.measurement_complete:
                return False
            self._select_formal_rounds(detail)
        except (ResumeContractError, ResumeStoreError, ValueError, TypeError):
            return False
        return True

    @staticmethod
    def _derive_resume_lifecycle(
        protection: ProtectionRecord | None,
        attempts: Any,
    ) -> ResumeLifecycleState:
        """按存储同一推导规则计算尝试序列对应的生命周期状态（纯函数）。"""
        if protection is not None and protection.blocks_resume:
            return ResumeLifecycleState.PROTECTION_BLOCKED
        ordered = sorted(attempts, key=lambda item: item.attempt_id)
        if not ordered:
            return ResumeLifecycleState.MEASURING
        latest = ordered[-1].outcome
        if latest is AttemptOutcome.ACTIVE:
            return ResumeLifecycleState.MEASURING
        if latest is AttemptOutcome.STOPPED:
            return ResumeLifecycleState.STOPPED
        if latest is AttemptOutcome.INTERRUPTED:
            return ResumeLifecycleState.INTERRUPTED
        if latest.value == "protection_aborted":
            return ResumeLifecycleState.PROTECTION_BLOCKED
        return ResumeLifecycleState.MEASUREMENT_COMPLETE

    def _lease_authorized_resume(
        self, detail: Any, summary: Any
    ) -> tuple[ResumeStartPosition, ResumeLifecycleState] | None:
        """识别同一租约内由外部开测方登记的已授权恢复握手（服务本身不写尝试/恢复）。

        S3.2 顺序为：同一 ``ResumeSessionLease`` 内 ``resume_in_active_lease`` →
        ``lease.start_attempt(sid)`` → 以该 ``attempt_id`` 持久化 ``RecoveryRecord``。
        服务据此核验端口 ``load_task`` 暴露的 ``ACTIVE`` 尝试与 ``RecoveryRecord``，
        重放该 ACTIVE 尝试登记之前的纯状态机 ``CONTINUE`` 门禁，确认：
        - 用户显式继续且安全检查通过（同时尊重服务构造参数上的 False 覆盖）；
        - 保护已清除、``ProtectionRecord.active=False``；
        - 保护重扫起点为触发频点首个计划功率点且为新扫描轮次。
        """
        assert self._grid is not None and self._stage_task_id is not None
        # 纵深防御：租约握手路径也不得把无法确认的保护状态当作已清除。
        self._reject_unknown_protection(self._protection_resolution(summary, detail))
        active_attempts = [
            item for item in detail.attempts if item.outcome is AttemptOutcome.ACTIVE
        ]
        if not active_attempts:
            return None
        current_attempt = max(active_attempts, key=lambda item: item.attempt_id)
        recoveries = [
            item
            for item in detail.recoveries
            if item.attempt_id == current_attempt.attempt_id
        ]
        if not recoveries:
            return None
        recovery = max(recoveries, key=lambda item: item.resumed_at)
        if not recovery.explicit_continue or not str(recovery.safety_check_id).strip():
            return None
        if not self._resume_explicit_continue or not self._resume_safety_check_passed:
            raise AmplifierProtectionError(
                "租约恢复握手存在，但服务显式继续/安全检查参数显式关闭，拒绝开测",
                reason_code="protection_continue_disabled",
            )

        protection = summary.protection
        start = recovery.start_position
        is_protection_rescan = (
            recovery.protection_rescan or start.reason == "protection_rescan"
        )
        if is_protection_rescan:
            if protection is None or not protection.triggered or protection.triggered_point is None:
                raise AmplifierProtectionError(
                    "恢复记录声明保护重扫，但库内无对应保护触发事实",
                    reason_code="protection_rescan_record_mismatch",
                )
            if protection.blocks_resume or not protection.operator_cleared or protection.active:
                raise AmplifierProtectionError(
                    "保护尚未由操作者排除，禁止按恢复记录开测",
                    reason_code="protection_active",
                )
            if protection.cleared_at is not None and recovery.resumed_at < protection.cleared_at:
                raise AmplifierProtectionError(
                    "恢复记录早于本次保护清除时间，属于过期授权，拒绝开测",
                    reason_code="stale_protection_recovery",
                )
            triggered = protection.triggered_point
            if (
                abs(float(start.frequency_ghz) - float(triggered.frequency_ghz)) > 1e-9
                or start.power_dbm is None
                or abs(float(start.power_dbm) - float(self._grid.power_points_dbm[0])) > 1e-9
                or start.scan_round <= int(triggered.scan_round)
            ):
                raise AmplifierProtectionError(
                    "保护重扫起点必须指向触发频点首个计划功率点的新扫描轮次",
                    reason_code="protection_rescan_wrong_start",
                )

        prior_attempts = tuple(
            item for item in detail.attempts if item.attempt_id != current_attempt.attempt_id
        )
        prior_state = self._derive_resume_lifecycle(protection, prior_attempts)
        protection_rescan_pending = self._protection_still_requires_priority_rescan(
            detail,
            protection,
            set(self._progress_closed_frequencies(detail)),
        )
        facts = ResumeFacts(
            explicit_user_continue=bool(recovery.explicit_continue),
            safety_check_passed=True,
            protection_cleared=(
                protection is None
                or (not protection.active and (not protection.triggered or protection.operator_cleared))
            ),
            protection_active=bool(protection is not None and protection.active),
            protection_triggered_point=(
                protection.triggered_point
                if protection is not None and protection.triggered
                else None
            ),
            resume_start_position=start,
            protection_rescan_required=protection_rescan_pending,
        )
        if prior_state in (
            ResumeLifecycleState.STOPPED,
            ResumeLifecycleState.INTERRUPTED,
            ResumeLifecycleState.PROTECTION_BLOCKED,
        ):
            decision = evaluate_resume_transition(
                prior_state,
                ResumeEvent.CONTINUE,
                facts,
                stage_task_id=self._stage_task_id,
            )
            if not decision.allowed:
                raise AmplifierProtectionError(
                    f"租约恢复起点未通过状态机 CONTINUE 复核: {decision.reason_code}",
                    reason_code=decision.reason_code or "continue_rejected",
                )
        return start, prior_state

    def _protection_still_requires_priority_rescan(
        self, detail: Any, protection: ProtectionRecord | None, closed_progress: set[float]
    ) -> bool:
        """保护触发频点是否仍需从首计划功率点优先重扫。

        不能仅凭触发轮之后出现闭合轮或更大轮号就判定已重扫：闭合轮还必须落在
        有效租约 ``RecoveryRecord``（保护重扫起点、晚于本次保护清除、对应真实尝试）
        授权的轮次范围内。非授权 ``commit_point`` 闭合轮或外部扫频轮不能豁免重扫。
        """
        assert self._grid is not None
        assert self._stage_task_id is not None and self._resume_store is not None
        detail = self._load_detail()
        return amplifier_protection_rescan_required(
            detail.rounds,
            detail.points,
            detail.attempts,
            detail.recoveries,
            self._grid,
            protection=protection,
            closed_frequencies=closed_progress,
        )

    def _round_closed_for_frequency(self, detail: Any, scan_round: int, frequency: float) -> bool:
        assert self._grid is not None
        round_obj = next(
            (item for item in detail.rounds if item.scan_round == scan_round), None
        )
        if round_obj is None or not round_obj.is_valid_completed or round_obj.protection_triggered:
            return False
        return amplifier_frequency_round_closure_valid(
            detail.points,
            frequency_ghz=float(frequency),
            scan_round=int(scan_round),
            grid=self._grid,
            closed=True,
            protected=False,
        )

    def _plan_resume(self) -> _AmplifierResumePlan:
        """纯规划续测执行：在任何硬件动作和 DB 写入前完成状态/保护/起点校验。

        主控 S2.4/S3.2 边界裁决：
        - 保护未由操作者排除（``protection.blocks_resume``）：一律拒绝；
        - 生命周期为 ``PROTECTION_BLOCKED``、处于 ``STOPPED``/``INTERRUPTED``，或保护触发后
          尚未在已授权租约尝试下完成重扫：无 S3.2 租约握手（``ACTIVE`` 尝试 + 同次
          ``RecoveryRecord``）时服务拒绝直接开测，绝不写 ``save_attempt``/``save_recovery``
          推进生命周期，也不依据“存在更大轮号行”跳过门禁；
        - 有合法租约握手时消费其已授权 ``ResumeStartPosition``，触发频点未完成重扫前
          优先从首计划功率点重扫；
        - 待测频点只跳过“当前最新进度选中轮已有效闭合”的频点，旧 ``COMPLETED`` 轮
          不能掩盖其后新的 ``IN_PROGRESS``/``INTERRUPTED`` 轮。
        """
        assert self._resume_store is not None and self._stage_task_id is not None and self._grid is not None
        summary = self._resume_store.read_summary(self._stage_task_id)
        protection = summary.protection
        if protection is not None and protection.blocks_resume:
            raise AmplifierProtectionError(
                "DUT 输入功率保护尚未由操作者排除，禁止直接续测主功放任务",
                reason_code="protection_active",
            )
        detail = self._load_detail()
        resolution = self._protection_resolution(summary, detail)
        # 保护状态无法确认（保护行缺失/写失败/触发后未持久化/状态矛盾）一律 fail-closed。
        self._reject_unknown_protection(resolution)
        closed_progress = set(self._progress_closed_frequencies(detail))
        all_complete = self._all_frequencies_complete(detail)

        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            if summary.delivery_status is TaskDeliveryStatus.PENDING_PUBLISH and all_complete:
                return _AmplifierResumePlan("complete_existing")
            raise MeasurementError(
                f"主功放存档交付状态为 {summary.delivery_status.value}，不允许直接续测写入"
            )
        if self._store_is_read_only(self._resume_store):
            raise MeasurementError("只读续测存档不允许启动主功放续测写入")

        handshake = self._lease_authorized_resume(detail, summary)
        protection_needs_rescan = self._protection_still_requires_priority_rescan(
            detail, protection, closed_progress
        )
        protection_history = protection is not None and protection.triggered

        if (
            summary.resume_state is ResumeLifecycleState.PROTECTION_BLOCKED
            or protection_history
        ):
            # 保护曾触发或生命周期处于保护阻断：无合法租约握手一律拒绝开测/finalize，
            # 不能因非授权闭合轮、轮次行或 resume_state 回到 MEASURING 而放行。
            if handshake is None:
                self._reject_direct_protection_resume(summary, protection, detail)
            if protection_needs_rescan and (
                handshake is None or handshake[0].reason != "protection_rescan"
            ):
                raise AmplifierProtectionError(
                    "保护触发频点尚未完成授权重扫，租约恢复起点必须为 protection_rescan",
                    reason_code="protection_rescan_start_required",
                )

        plan = plan_amplifier_resume(
            detail.rounds,
            detail.points,
            self._grid,
            progress_scan_round=summary.progress.scan_round,
            closed_frequencies=closed_progress,
            protection=protection,
            attempts=detail.attempts,
            recoveries=detail.recoveries,
            allocated_rounds=self._allocated_rounds,
        )
        pending = tuple(
            Frequency.from_ghz(float(value)) for value in plan.pending_frequencies
        )
        if not pending and not all_complete:
            # 缺 marker 已并入 closed_progress 差集，正常不会走到空 pending 且未完成；
            # 对进度快照与领域点闭合仍不一致的频点兜底重扫，绝不以空 pending 死锁。
            _union, domain_closed = amplifier_progress_summary(
                detail.rounds,
                detail.points,
                self._grid,
                markers_by_round=None,
                require_markers=False,
            )
            effective_closed = closed_progress & {float(v) for v in domain_closed}
            fallback_plan = plan_amplifier_resume(
                detail.rounds,
                detail.points,
                self._grid,
                progress_scan_round=summary.progress.scan_round,
                closed_frequencies=effective_closed,
                protection=protection,
                attempts=detail.attempts,
                recoveries=detail.recoveries,
                allocated_rounds=self._allocated_rounds,
            )
            pending = tuple(
                Frequency.from_ghz(float(value))
                for value in fallback_plan.pending_frequencies
            )
            plan = fallback_plan
            if not pending:
                pending = tuple(
                    Frequency.from_ghz(float(value)) for value in self._grid.frequencies
                )

        if handshake is not None and plan.pending_frequencies:
            handshake_start = handshake[0]
            expected_reason = (
                "protection_rescan"
                if plan.protection_rescan
                else "unfinished_frequency"
            )
            mismatched = (
                abs(
                    float(handshake_start.frequency_ghz)
                    - float(plan.pending_frequencies[0])
                )
                > 1e-9
                or handshake_start.reason != expected_reason
                or handshake_start.power_dbm is None
                or abs(
                    float(handshake_start.power_dbm)
                    - float(self._grid.power_points_dbm[0])
                )
                > 1e-9
                or int(handshake_start.scan_round) != int(plan.next_scan_round)
            )
            if mismatched:
                # 同一次已授权尝试可能先通过公开 sweep 闭合起点频点，再由 run() 续扫剩余
                # 频点；此时 RecoveryRecord 仍是本尝试的原始起点，只有起点轮在本尝试内已
                # 有效闭合才允许继续，旧轮/未闭合轮一律按起点不一致拒绝。
                start_round = int(handshake_start.scan_round)
                start_frequency = float(handshake_start.frequency_ghz)
                consumed_round = next(
                    (
                        item
                        for item in detail.rounds
                        if item.scan_round == start_round
                    ),
                    None,
                )
                consumed = bool(
                    consumed_round is not None
                    and consumed_round.is_valid_completed
                    and not consumed_round.protection_triggered
                    and start_frequency in closed_progress
                    and amplifier_frequency_round_closure_valid(
                        detail.points,
                        frequency_ghz=start_frequency,
                        scan_round=start_round,
                        grid=self._grid,
                        closed=True,
                        protected=False,
                    )
                )
                if not consumed:
                    raise AmplifierProtectionError(
                        "租约恢复起点与服务实际首测频点/功率/轮次不一致，拒绝开测并保留存档",
                        reason_code="resume_start_mismatch",
                    )

        if all_complete and not plan.protection_rescan:
            return _AmplifierResumePlan("finalize_existing")
        return _AmplifierResumePlan(
            "run",
            tuple(pending),
            protection_rescan=plan.protection_rescan,
        )

    def _reject_direct_protection_resume(
        self, summary: Any, protection: ProtectionRecord | None, detail: Any
    ) -> None:
        """对无租约握手的保护态/保护后未授权直接续测执行纯状态机门禁复核并拒绝。"""
        assert self._grid is not None and self._stage_task_id is not None
        protection_frequency = (
            float(protection.triggered_point.frequency_ghz)
            if protection is not None and protection.triggered_point is not None
            else float(self._grid.frequencies[0])
        )
        next_round = max(
            max((item.scan_round for item in detail.rounds), default=0),
            int(protection.triggered_round or 0) + 1 if protection is not None else 1,
            self._resume_store.read_progress(self._stage_task_id).scan_round + 1
            if self._resume_store is not None else 1,
            max(self._allocated_rounds, default=0) + 1,
        )
        start_position = ResumeStartPosition(
            stage_task_id=self._stage_task_id,
            stage=STAGE_AMPLIFIER,
            scan_round=next_round,
            path=None,
            frequency_ghz=protection_frequency,
            power_dbm=float(self._grid.power_points_dbm[0]),
            target_input_dbm=None,
            reason="protection_rescan",
        )
        facts = ResumeFacts(
            explicit_user_continue=self._resume_explicit_continue,
            safety_check_passed=self._resume_safety_check_passed,
            protection_cleared=not (protection is not None and protection.blocks_resume),
            protection_active=bool(protection is not None and protection.active),
            protection_triggered_point=(
                protection.triggered_point
                if protection is not None and protection.triggered
                else None
            ),
            resume_start_position=start_position,
        )
        decision = evaluate_resume_transition(
            summary.resume_state,
            ResumeEvent.CONTINUE,
            facts,
            stage_task_id=self._stage_task_id,
        )
        reason_code = (
            decision.reason_code
            if not decision.allowed and decision.reason_code
            else "protection_continue_requires_lease_handshake"
        )
        raise AmplifierProtectionError(
            "S2.4 保护阻断或保护后未授权状态禁止服务直接开测；"
            "须在 S3.2 同一 ResumeSessionLease 安全门握手后开测"
            f"（状态机判定原因: {reason_code}）",
            reason_code=reason_code,
        )

    def _try_finalize_completed_storage(self) -> dict[str, Any]:
        """先基于持久明细构建并校验完整正式 payload，再迁移到 ``PENDING_PUBLISH``。

        纵深防御：即便正文闭合判据之外仍出现正式结果重建失败，任务也保持
        ``MEASURING`` 而不进入不可逆的 ``PENDING_PUBLISH``；成功迁移后直接返回已
        构建的正式 payload，避免重复加载明细与重复重建。
        """
        if self._resume_store is None or self._stage_task_id is None or self._grid is None:
            raise MeasurementError("主功放未启用持久存档，无法完成迁移")
        summary = self._resume_store.read_summary(self._stage_task_id)
        if (
            summary.delivery_status is not TaskDeliveryStatus.MEASURING
            or self._store_is_read_only(self._resume_store)
        ):
            return self._build_formal_payload_from_detail(self._load_detail())
        detail = self._load_detail()
        if not self._all_frequencies_complete(detail):
            raise MeasurementError("主功放最新进度选中轮次尚未闭合全部冻结频点，拒绝迁移 PENDING_PUBLISH")
        assessment = self._completion_assessment(detail)
        if assessment is None or not assessment.measurement_complete:
            reasons = assessment.reasons if assessment is not None else ("incomplete",)
            raise MeasurementError(
                "主功放持久完成判据未满足: " + ", ".join(reasons)
            )
        payload = self._build_formal_payload_from_detail(detail)
        decision = self._resume_store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=self._stage_task_id,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=assessment.as_delivery_facts(),
            )
        )
        if not decision.allowed:
            raise ResumeStoreError(
                f"主功放完成后迁移 PENDING_PUBLISH 被拒绝: {decision.reason_code}",
                stage_task_id=self._stage_task_id,
                operation="transition_delivery_status",
            )
        return payload

    def _completed_formal_results_for_resume(self) -> dict[str, Any]:
        if self._grid is None or self._resume_store is None:
            return {}
        detail = self._load_detail()
        selected = select_amplifier_formal_rounds(
            detail.rounds,
            detail.points,
            self._grid,
            markers_by_round=None,
            require_all_frequencies=False,
            require_markers=False,
        )
        results: dict[str, Any] = {}
        for frequency in self._grid.frequencies:
            rnd = selected.get(float(frequency))
            if rnd is None:
                continue
            try:
                results[Frequency.from_ghz(float(frequency)).key] = self._rebuild_frequency_result(
                    detail.points, float(frequency), rnd.scan_round
                )
            except MeasurementError:
                continue
        return results

    def _rebuild_frequency_result(
        self, points: Any, frequency: float, scan_round: int
    ) -> dict[str, Any]:
        """从同一选中轮次的持久有效点重建该频点正式结果（不跨轮拼点、不补点）。"""
        assert self._grid is not None
        by_power: dict[float, Any] = {}
        for item in points:
            identity = item.point
            if (
                identity.kind != POINT_KIND_TARGET
                or identity.scan_round != scan_round
                or abs(identity.frequency_ghz - frequency) > 1e-9
                or not item.is_counted_valid_point
            ):
                continue
            matched = next(
                (
                    power
                    for power in self._grid.power_points_dbm
                    if abs(power - float(identity.power_dbm)) <= 1e-9
                ),
                None,
            )
            if matched is not None:
                by_power[matched] = item
        ordered_powers = [power for power in self._grid.power_points_dbm if power in by_power]
        if not ordered_powers:
            raise MeasurementError(f"{frequency:g} GHz 选中轮次没有有效功率点")
        ordered_values = [by_power[power].values for power in ordered_powers]
        data: dict[str, list[Any]] = {
            "input_power_dut": [self._value(values, "input_power_dut_dbm", "target_input_power_dbm") for values in ordered_values],
            "output_power_dut": [self._value(values, "output_power_dut_dbm") for values in ordered_values],
            "gain": [self._value(values, "gain_db") for values in ordered_values],
            "sg_power": [self._value(values, "sg_power_dbm", "target_input_power_dbm") for values in ordered_values],
            "voltages": [dict(values.get("voltages") or {}) for values in ordered_values],
            "currents": [dict(values.get("currents") or {}) for values in ordered_values],
            "dc_power": [self._value(values, "dc_power_w", default=0.0) for values in ordered_values],
            "efficiency": [self._value(values, "efficiency_percent", default=0.0) for values in ordered_values],
        }
        result = calculate_compression_result(
            [Decibels(value) for value in data["gain"]],
            [PowerDbm(value) for value in data["input_power_dut"]],
            [PowerDbm(value) for value in data["output_power_dut"]],
            [Percent(value) for value in data["efficiency"]],
            [PowerDbm(value) for value in data["sg_power"]],
            self.compression_value,
            small_gain_points=3,
        )
        return {
            "compression_type": f"{self.compression_value.db:g}dB",
            "status": "completed",
            "frequency_complete": True,
            "protection_triggered": False,
            "compression_point": result.compression_point.to_mapping(),
            "small_signal_gain": result.small_signal_gain.db,
            "sweep_data": data,
            "compression_achieved": result.compression_achieved,
        }

    @staticmethod
    def _value(values: Mapping[str, Any], *keys: str, default: float | None = None) -> float:
        for key in keys:
            if key in values and values[key] is not None:
                value = values[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise MeasurementError(f"主功放持久字段 {key} 必须是数值")
                return float(value)
        if default is not None:
            return default
        raise MeasurementError(f"主功放持久正文缺少字段 {keys[0]}")

    def _build_formal_payload_from_detail(self, detail: Any) -> dict[str, Any]:
        assert self._grid is not None and self._resume_store is not None
        if not self._all_frequencies_complete(detail):
            raise MeasurementError(
                "主功放冻结频点尚未被当前最新有效闭合轮覆盖，拒绝形成正式结果"
            )
        try:
            selected = self._select_formal_rounds(detail)
        except ResumeContractError as error:
            raise MeasurementError(
                f"主功放冻结频点尚未被有效闭合轮覆盖，拒绝形成正式结果: {error}"
            ) from error
        results = {
            Frequency.from_ghz(float(frequency)).key: self._rebuild_frequency_result(
                detail.points, float(frequency), selected[float(frequency)].scan_round
            )
            for frequency in self._grid.frequencies
        }
        return {
            "status": "completed",
            "complete": True,
            "protection_triggered": False,
            "results": results,
            "configuration_snapshot": dict(self.configuration_snapshot),
            "formal_result_rounds": {
                frequency: rnd.scan_round for frequency, rnd in selected.items()
            },
        }

    def _cleanup_amplifier(self, power_off: Callable[[], None]) -> CleanupRecord:
        # 生产端口提供统一关断时优先使用（RF OFF -> Driver 逆序 -> DUT 安全规则）；
        # 最小仪器替身保持传入的单组关断，维持既有单测语义。
        inst = self.inst_ctrl
        actual = (
            inst.power_off_main_amplifier
            if isinstance(inst, MainAmplifierPowerPort)
            else power_off
        )
        return super()._cleanup(lambda: self._power_off_with_recovery(actual))

    def _finish_action(
        self, action: Callable[[], CleanupRecord], description: str
    ) -> None:
        primary = sys.exception()
        if primary is not None and not isinstance(primary, MeasurementCancelled):
            logger.error("主功放测量异常 run_id=%s", self.run_id, exc_info=primary)
        try:
            finish_cleanup_with_events(
                action,
                events=self.cleanup_events,
                run_id=self.run_id,
                stage="amplifier",
                operation_id=self.cleanup_operation_id,
                reason="amplifier_cleanup",
                additional_failures=self.recovered_cleanup_failures,
                primary=primary,
            )
        except Exception:
            logger.exception("%s失败 run_id=%s", description, self.run_id)
            raise


__all__ = ["AmplifierMeasurementService", "AmplifierProtectionError"]
