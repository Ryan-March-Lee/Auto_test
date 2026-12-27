"""线损测量服务：0 dBm 无源链路的两条路径读数、有效性边界与逐点续测接入。

PG-04 E5 把这套硬件动作从通用 ``services.py`` 迁到独立模块；服务基类（能力校验、
取消等待、事件与清理记录）仍由 :mod:`application.measurements.service_base`
提供，纯线损计算继续留在 :mod:`domain.measurement.calculations`。

S2.2 新增可选断点续测接入（缺省不注入 ``checkpoint``/``resume_store``/``stage_task_id``/
``grid`` 时完全走旧逻辑，兼容既有调用）：

- 每个路径（``path1``/``path2``）的每个有效频点读数立即经 ``PointCommitAdapter``
  提交 ``(stage_task_id, cable_loss, path, frequency, round)`` 逻辑点，路径 1 独立保存，
  不要求路径 2 同时完成；
- 完成标记使用 S1.1 冻结的线损字段 ``completed_path_frequencies``（单路径频点有效点事实，
  供 ``determine_resume_start`` 精确定位该路径首个未完成频点）与 ``completed_paths``
  （仅当该路径全部计划频点有效完成时置位）；线损禁止设置 ``completed_frequencies`` /
  ``completed_target_points``（S1.1 ``CompletionMarkers.__post_init__`` 冻结禁止）；
- 同一普通续测在当前 ``scan_round`` 内累计提交；全部路径×频点有效完成的最后一笔
  ``commit_point`` 在同一事务闭合该 ``ScanRound`` 为 ``COMPLETED``，随后经存储唯一写者把
  ``TaskDeliveryStatus`` 从 ``MEASURING`` 原子迁移到 ``PENDING_PUBLISH``，并从持久
  完整双路径点重建正式结果；部分/未完成存档绝不生成正式结果；
- 接线确认属于当前尝试状态：重启后新建实例 ``attempt_path2_confirmed`` 一律为 ``False``，
  绝不从持久化字段自动恢复为已确认。路径 2 部分完成后的续测必须经操作者显式确认
  （``confirmed_path='path2'``、显式 ``path2_confirmed=True`` 或本尝试 ``confirm_wiring``）；
  部分完成的路径 1 在重启后也必须显式确认路径 1 接线（或显式只跑路径 1 的
  ``path2_confirmed=False``）才继续测量。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from application.dto.measurement_events import CheckpointEvent, RealtimeDataEvent
from application.dto.resume import DeliveryTransitionRequest
from application.errors import MeasurementError
from application.ports.measurement_instrument import MeasurementInstrumentPort
from application.ports.measurement_session import CleanupRecord
from application.ports.resume_store import ResumeStoreError
from application.measurements.cleanup import (
    finish_cleanup_with_events,
    finish_local_action,
)
from application.measurements.service_base import (
    DEFAULT_MEASUREMENT_SPAN_MHZ,
    _Service,
    _mapping_config,
    _publish,
)
from application.measurements.timing import DEFAULT_CABLE_LOSS_SETTLE_DELAY_S
from application.resume.checkpoint import PointCommitAdapter
from domain.measurement.calculations import (
    calculate_cable_losses,
    calculate_path1_cable_losses,
)
from domain.measurement.values import (
    CableLossProfile,
    CableLossTable,
    Decibels,
    Frequency,
)
from domain.resume.models import (
    STAGE_CABLE_LOSS,
    CommittedPoint,
    CompletionMarkers,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ProgressSnapshot,
    RecoveryPosition,
    ResumeLifecycleState,
    ResumeStartPosition,
    ScanRound,
    ScanRoundStatus,
    TaskDeliveryStatus,
    build_stage_task_id,
    determine_resume_start,
    evaluate_measurement_completion,
    parse_stage_task_id,
)


# 线损逐路径逐频点持久化正文键（所有值均为有限数值，供 S4.1 raw_measurement_values 消费）。
VALUE_LOSS_DB = "loss_db"
VALUE_RAW_DBM = "raw_dbm"
VALUE_SOURCE_POWER_DBM = "source_power_dbm"
VALUE_FREQUENCY_GHZ = "frequency_ghz"
VALUE_PATH_INDEX = "path_index"
VALUE_PATH2_CONFIRMED = "path2_confirmed"
VALUE_PATH1_COMPLETED = "path1_completed"
VALUE_PATH2_COMPLETED = "path2_completed"
VALUE_PENDING_PATH_INDEX = "pending_path_index"


def _utc_now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _coerce_confirmed_path(value: str | int) -> str:
    if isinstance(value, bool):
        raise ValueError(f"确认路径必须是 path1/path2（或 1/2），收到 {value!r}")
    if isinstance(value, int) and value in (1, 2):
        return f"path{value}"
    if isinstance(value, str) and value in ("path1", "path2"):
        return value
    raise ValueError(f"确认路径必须是 path1/path2（或 1/2），收到 {value!r}")


@dataclass(frozen=True)
class CableLossResumeState:
    """线损阶段存档的只读恢复视图（不触发仪器或任何写操作）。

    ``saved_position`` 是库内最后一次成功提交的位置，``next_position`` 是确认当前
    接线对应 ``pending_path`` 后即将开始测量的位置；两者按 Spec 明确区分。
    """

    stage_task_id: str
    pending_path: str | None
    next_frequency_ghz: float | None
    next_position: ResumeStartPosition | None
    saved_position: RecoveryPosition | None
    path1_losses: Mapping[float, float]
    path2_losses: Mapping[float, float]
    committed_valid_points: int
    planned_points_total: int
    progress_fraction: float
    attempt_path2_confirmed: bool
    attempt_confirmed_path: str | None
    completed_path_frequencies: tuple[tuple[str, float], ...]
    completed_paths: tuple[str, ...]
    grid_complete: bool
    measurement_complete: bool
    delivery_status: TaskDeliveryStatus
    resume_state: ResumeLifecycleState


@dataclass(frozen=True)
class _CableLossRunPlan:
    target_path: str | None
    confirmed_path_for_call: str | None
    confirm_all_for_call: bool
    fresh_start: bool
    already_completed_delivery: bool
    grid_complete: bool
    mode: str  # "complete_existing" | "run" | "wait_path2"


# 线损阶段的读数有效性边界（dB）。
#
# 线损阶段固定以 0 dBm 驱动无源链路：路径损耗只可能让读数下降。读数高于
# ``+CABLE_LOSS_GAIN_TOLERANCE_DB`` 说明链路里出现了增益（接线错误、仪器内部
# 前置放大等），低于 ``-CABLE_LOSS_MAX_LOSS_DB`` 说明根本没有信号（噪声地板，
# 现场实测 -85…-102 dBm）。两种情形都不再按“损耗”计算，直接报错。
CABLE_LOSS_GAIN_TOLERANCE_DB = 1.0
CABLE_LOSS_MAX_LOSS_DB = 80.0


def _cable_loss_from_reading(raw: float, frequency: float) -> float:
    """把 0 dBm 激励下的频谱仪读数换算成该频点的路径损耗（dB）。

    线损阶段是**无源**拓扑，读数合法性由两条边界表达：

    - 低于 ``-CABLE_LOSS_MAX_LOSS_DB``：链路已经没有可确认的信号（噪声地板、
      RF 未真正打开、频谱仪停在上一条旧轨迹），不能当成一个巨大的损耗；
    - 高于 ``+CABLE_LOSS_GAIN_TOLERANCE_DB``：链路出现了增益，说明接线或仪器配置
      与无源假设不符。

    两种情况都抛 :class:`MeasurementError`，错误文本带上频点、原始读数与判据，
    现场据此检查接线或 RF 通路；不再用 ``abs(0 - value)`` 把任意读数伪装成损耗。
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise MeasurementError(f"线损读数必须是数值，收到 {type(raw).__name__}")
    value = float(raw)
    if not math.isfinite(value):
        raise MeasurementError(f"线损读数必须是有限数值，收到 {raw!r}")
    loss = 0.0 - value
    if loss > CABLE_LOSS_MAX_LOSS_DB:
        raise MeasurementError(
            f"{frequency:g} GHz 线损读数 {value:g} dBm 低于有效下限："
            f"路径损耗 {loss:g} dB 超过 {CABLE_LOSS_MAX_LOSS_DB:g} dB 上限；"
            "该频点没有可确认的信号（请检查信号源 RF 输出、频谱仪扫描状态与接线）"
        )
    if loss < -CABLE_LOSS_GAIN_TOLERANCE_DB:
        raise MeasurementError(
            f"{frequency:g} GHz 线损读数 {value:g} dBm 高于 0 dBm 激励："
            f"链路出现 {(-loss):g} dB 增益；线损阶段要求无源链路，"
            "请检查接线与频谱仪内部前置放大"
        )
    return loss


def _valid_loss_value(loss: Any, frequency: float) -> float:
    """校验已换算线损（dB）在有限数值与 [-1, +80] dB（对应读数 -80~+1 dBm）内。"""
    if isinstance(loss, bool) or not isinstance(loss, (int, float)):
        raise MeasurementError(f"{frequency:g} GHz 线损值必须是数值，收到 {loss!r}")
    value = float(loss)
    if not math.isfinite(value) or not (
        -CABLE_LOSS_GAIN_TOLERANCE_DB - 1e-9 <= value <= CABLE_LOSS_MAX_LOSS_DB + 1e-9
    ):
        raise MeasurementError(
            f"{frequency:g} GHz 线损耗 {loss!r} 超出有限值或有效边界"
            f"（读数须在 -{CABLE_LOSS_MAX_LOSS_DB:g}~+{CABLE_LOSS_GAIN_TOLERANCE_DB:g} dBm 内）"
        )
    return value


class CableLossService(_Service):
    """Measure both cable paths and apply the single cable-loss calculation.

    线损读数的两个前提：

    - **时序**：先把频谱仪配置到本次频点，再打开信号源 RF。连续扫描模式下，中心
      频率/span 的写入会在仪器内部触发新一轮扫描；若 RF 已经打开而轨迹还在旧频点，
      marker 会先在旧轨迹上搜峰值，读到的是噪声地板而不是本次频点的信号。
    - **有效性**：源功率固定为 0 dBm、链路是无源拓扑，因此读数必须落在
      ``[-CABLE_LOSS_MAX_LOSS_DB, +CABLE_LOSS_GAIN_TOLERANCE_DB]`` dBm 内。超出
      该范围说明没有信号或不满足无源假设，直接报错，不再用 ``abs()`` 把任意读数
      伪装成一个正的“损耗”。

    RF 打开到读数之间的等待由 ``settle_delay_s`` 决定（默认 1 s，可由配置的
    ``other_parameters.settle_delay_s`` 覆盖）。
    """

    measurement_type = "cable_loss"

    #: 没有配置时每个频点在 RF 打开后、读数之前的稳定时间（秒）。
    default_settle_delay_s = DEFAULT_CABLE_LOSS_SETTLE_DELAY_S

    def __init__(
        self,
        config: Mapping[str, Any],
        instrument: MeasurementInstrumentPort,
        *,
        stage_task_id: str | None = None,
        resume_store: Any | None = None,
        grid: PlannedMeasurementGrid | None = None,
        **kwargs: Any,
    ):
        kwargs.setdefault("settle_delay_s", self.default_settle_delay_s)
        super().__init__(_mapping_config(config), instrument, **kwargs)
        # 旧的直接调用只传频点，保留原四线算法。
        self._driver_enabled = self.config.get("driver_enabled", True)
        self._path1_losses: dict[float, float] = {}
        self._path2_losses: dict[float, float] = {}

        self._resume_store = resume_store
        self._stage_task_id: str | None = None
        self._grid: PlannedMeasurementGrid | None = None
        self._resume_enabled = False
        # 尝试内接线确认状态：新实例（跨重启）一律从 None/False 开始，绝不自动继承。
        self._attempt_confirmed_path: str | None = None
        self._attempt_path2_confirmed = False
        self._round_started_at = _utc_now_text()

        checkpoint = self.checkpoint
        adapter_stage_id = (
            getattr(checkpoint, "stage_task_id", None)
            if checkpoint is not None
            else None
        )
        resolved_stage_id = stage_task_id or adapter_stage_id
        if stage_task_id is not None:
            self._validate_stage_id(stage_task_id)
            run_id_part, _ = parse_stage_task_id(stage_task_id)
            if run_id_part != self.run_id:
                raise ValueError(
                    f"stage_task_id 的运行容器 {run_id_part!r} 与服务 run_id {self.run_id!r} 不一致"
                )
            if adapter_stage_id is not None and adapter_stage_id != stage_task_id:
                raise ValueError(
                    f"checkpoint 固定 stage_task_id {adapter_stage_id!r} 与 {stage_task_id!r} 不一致"
                )
        elif adapter_stage_id is not None:
            self._validate_stage_id(adapter_stage_id)
            run_id_part, _ = parse_stage_task_id(adapter_stage_id)
            if run_id_part != self.run_id:
                raise ValueError(
                    f"checkpoint 固定 stage_task_id {adapter_stage_id!r} 不属于本运行 {self.run_id!r}"
                )
        elif resume_store is not None or grid is not None:
            resolved_stage_id = build_stage_task_id(self.run_id, STAGE_CABLE_LOSS)

        if resolved_stage_id is not None:
            self._validate_stage_id(resolved_stage_id)
            self._stage_task_id = resolved_stage_id
            configured_freqs = tuple(
                float(value) for value in self.config["test_frequencies"]
            )
            if grid is not None:
                if not isinstance(grid, PlannedMeasurementGrid):
                    raise TypeError("grid 必须是 PlannedMeasurementGrid")
                if grid.stage_task_id != resolved_stage_id or grid.stage != STAGE_CABLE_LOSS:
                    raise ValueError("grid 必须属于本线损阶段任务")
                if "path1" not in grid.paths or "path2" not in grid.paths:
                    raise ValueError("线损正式测量网格必须同时包含 path1 与 path2")
                if tuple(grid.frequencies) != configured_freqs:
                    raise ValueError("冻结网格频率计划与服务配置 test_frequencies 不一致")
                self._grid = grid
            else:
                self._grid = PlannedMeasurementGrid(
                    stage_task_id=resolved_stage_id,
                    stage=STAGE_CABLE_LOSS,
                    frequencies=configured_freqs,
                    paths=("path1", "path2"),
                )

            if checkpoint is None and resume_store is not None and not self._store_is_read_only(resume_store):
                if callable(getattr(resume_store, "commit_point", None)):
                    checkpoint = PointCommitAdapter(
                        resume_store,
                        stage_task_id=resolved_stage_id,
                        event_sink=self.event_sink,
                        request_safety_shutdown=self.request_safety_shutdown,
                        cancellation_token=self.cancellation_token,
                    )
                    self.checkpoint = checkpoint

            if self._resume_store is None and checkpoint is not None:
                candidate_store = getattr(checkpoint, "_store", None)
                if callable(getattr(candidate_store, "read_summary", None)) and callable(
                    getattr(candidate_store, "read_progress", None)
                ):
                    self._resume_store = candidate_store

            if self._resume_store is not None and callable(
                getattr(self._resume_store, "read_summary", None)
            ):
                summary = self._resume_store.read_summary(self._stage_task_id)
                if summary.identity.run_id != self.run_id or summary.stage != STAGE_CABLE_LOSS:
                    raise ValueError("存档阶段任务身份与当前服务 run_id/stage 不一致")
                if summary.progress.planned_points_total != self._grid.planned_points_total:
                    raise ValueError("冻结网格计划点数与存档进度计划总数不一致")

            self._resume_enabled = (
                self.checkpoint is not None
                and self._resume_store is not None
                and callable(getattr(self._resume_store, "read_progress", None))
                and callable(getattr(self._resume_store, "load_task", None))
            )
            if self._resume_store is not None:
                self._refresh_losses_from_committed()

    @staticmethod
    def _store_is_read_only(store: Any) -> bool:
        flag = getattr(store, "read_only", False)
        value = flag() if callable(flag) else flag
        return bool(value)

    @staticmethod
    def _validate_stage_id(stage_task_id: Any) -> None:
        if not isinstance(stage_task_id, str) or not stage_task_id:
            raise ValueError("stage_task_id 必须是非空字符串")
        _run_id, stage = parse_stage_task_id(stage_task_id)
        if stage != STAGE_CABLE_LOSS:
            raise ValueError(f"stage_task_id 阶段必须是 cable_loss，收到 {stage!r}")

    @property
    def stage_task_id(self) -> str | None:
        return self._stage_task_id

    @property
    def grid(self) -> PlannedMeasurementGrid | None:
        return self._grid

    @property
    def resume_enabled(self) -> bool:
        return self._resume_enabled

    @property
    def path1_losses(self) -> dict[float, float]:
        """Return the path-1 measurements collected so far."""
        return dict(self._path1_losses)

    @property
    def path2_losses(self) -> dict[float, float]:
        """Return the path-2 measurements collected so far."""
        return dict(self._path2_losses)

    def confirm_wiring(self, confirmed_path: str | int) -> None:
        """在当前尝试内显式确认当前接线对应的路径（属于尝试状态，不跨重启继承）。"""
        self._check_cancelled()
        resolved = _coerce_confirmed_path(confirmed_path)
        self._attempt_confirmed_path = resolved
        self._attempt_path2_confirmed = resolved == "path2"

    def measure_path_loss(self, frequency: float) -> float:
        loss, _raw = self._measure_path_loss_with_raw(frequency)
        return loss

    def _measure_path_loss_with_raw(self, frequency: float) -> tuple[float, float]:
        """先配置频谱仪再开 RF，按有限数值与 -80~+1 dBm 边界验证读数并关 RF。"""
        self._check_cancelled()
        self.inst_ctrl.set_frequency(frequency)
        self.inst_ctrl.set_power(0)
        # 先配置频谱仪再开 RF：配置触发的重新扫描必须发生在信号到达之前。
        self.inst_ctrl.set_center_frequency(frequency)
        self.inst_ctrl.set_span(DEFAULT_MEASUREMENT_SPAN_MHZ)
        self.inst_ctrl.rf_output_on()
        try:
            self._wait_or_cancel(self.settle_delay_s)
            raw = self.inst_ctrl.measure_power_with_average()
            loss = _cable_loss_from_reading(raw, frequency)
            return loss, float(raw)
        finally:
            # 最后一次读数期间到达的停止请求也必须先于局部清理失败成为主异常。
            finish_local_action(
                self.inst_ctrl.rf_output_off,
                check_cancelled=self._check_cancelled,
                defer_successful_cancellation=True,
            )

    def _completed_profile(self, frequency: Frequency) -> CableLossProfile:
        return calculate_cable_losses(
            Decibels(self._path1_losses[frequency.ghz]),
            Decibels(self._path2_losses[frequency.ghz]),
            driver_enabled=self._driver_enabled,
        )

    def partial_payload(self) -> dict[str, Any]:
        """返回已经完整测完两条路径的频点（仅作部分查看，不产生正式结果）。

        线损只有在同一频点的路径 1 与路径 2 都完成后才有正式线缆损耗；停在
        路径 1 或路径 2 中途时，没有完整频点就返回空 ``cable_losses``。逐路径
        已测单点已独立持久化在阶段存档库中，不会因本视图只列完整频点而丢失。
        """
        if self._resume_enabled and self._resume_store is not None:
            self._refresh_losses_from_committed()
        frequencies = tuple(
            Frequency.from_ghz(value) for value in self.config["test_frequencies"]
        )
        losses = CableLossTable(
            {
                frequency: self._completed_profile(frequency)
                for frequency in frequencies
                if frequency.ghz in self._path1_losses
                and frequency.ghz in self._path2_losses
            }
        )
        return {
            "cable_losses": losses.to_document(),
        }

    def cleanup(self) -> CleanupRecord:
        """Expose the common safety cleanup boundary to application callers."""
        return self._cleanup()

    # ------------------------------------------------------------------
    # S2.2 逐路径逐频点提交、持久标记与恢复视图
    # ------------------------------------------------------------------

    def _read_progress(self) -> ProgressSnapshot:
        assert self._resume_store is not None and self._stage_task_id is not None
        return self._resume_store.read_progress(self._stage_task_id)

    def _committed_target_points(self, scan_round: int | None = None) -> tuple[CommittedPoint, ...]:
        if self._resume_store is None or self._stage_task_id is None:
            return ()
        detail = self._resume_store.load_task(self._stage_task_id)
        return tuple(
            item
            for item in detail.points
            if item.point.kind == "target"
            and item.is_counted_valid_point
            and (scan_round is None or item.point.scan_round == scan_round)
        )

    @staticmethod
    def _extract_loss_from_point(item: CommittedPoint) -> float | None:
        value = item.values.get(VALUE_LOSS_DB)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        loss = float(value)
        if not math.isfinite(loss) or not (
            -CABLE_LOSS_GAIN_TOLERANCE_DB - 1e-9 <= loss <= CABLE_LOSS_MAX_LOSS_DB + 1e-9
        ):
            return None
        return loss

    def _refresh_losses_from_committed(self) -> None:
        """用库内当前轮次已提交有效点重建内存路径视图（不从本地内存猜测进度）。"""
        if self._resume_store is None or self._stage_task_id is None or self._grid is None:
            return
        target_round = self._read_progress().scan_round
        path1: dict[float, float] = {}
        path2: dict[float, float] = {}
        grid_freqs = set(self._grid.frequencies)
        for item in self._committed_target_points(target_round):
            if item.point.frequency_ghz not in grid_freqs:
                continue
            loss = self._extract_loss_from_point(item)
            if loss is None:
                continue
            if item.point.path == "path1":
                path1[item.point.frequency_ghz] = loss
            elif item.point.path == "path2":
                path2[item.point.frequency_ghz] = loss
        self._path1_losses = path1
        self._path2_losses = path2

    def _completed_path_pairs(self) -> set[tuple[str, float]]:
        if self._grid is None:
            return set()
        pairs: set[tuple[str, float]] = set()
        for path, mapping in (("path1", self._path1_losses), ("path2", self._path2_losses)):
            for freq in self._grid.frequencies:
                if freq in mapping:
                    pairs.add((path, freq))
        return pairs

    def _build_markers(
        self,
        pairs: Any,
        scan_round: int,
    ) -> CompletionMarkers:
        assert self._stage_task_id is not None and self._grid is not None
        pair_set = {(str(path), float(freq)) for path, freq in pairs}
        ordered_pairs = tuple(
            (path, freq)
            for path in self._grid.paths
            for freq in self._grid.frequencies
            if (path, freq) in pair_set
        )
        completed_paths = tuple(
            path
            for path in self._grid.paths
            if all((path, freq) in pair_set for freq in self._grid.frequencies)
        )
        # 线损冻结契约：completed_frequencies / completed_target_points 恒为空；
        # 路径级频点事实在 completed_path_frequencies，整路径全完才记 completed_paths。
        return CompletionMarkers(
            stage_task_id=self._stage_task_id,
            scan_round=scan_round,
            completed_paths=completed_paths,
            completed_path_frequencies=ordered_pairs,
            completed_frequencies=(),
            completed_target_points=(),
        )

    def _current_round_number(self) -> int:
        if self._resume_store is not None and self._stage_task_id is not None:
            return self._read_progress().scan_round
        return 1

    def _current_scan_round(self, scan_round: int, *, completed: bool) -> ScanRound:
        assert self._stage_task_id is not None
        started_at = self._round_started_at
        if self._resume_store is not None:
            for item in self._resume_store.load_task(self._stage_task_id).rounds:
                if item.scan_round == scan_round:
                    started_at = item.started_at
                    break
        ended_at: str | None = None
        if completed:
            ended_at = _utc_now_text()
            if ended_at < started_at:
                ended_at = started_at
        return ScanRound(
            stage_task_id=self._stage_task_id,
            scan_round=scan_round,
            status=ScanRoundStatus.COMPLETED if completed else ScanRoundStatus.IN_PROGRESS,
            started_at=started_at,
            ended_at=ended_at,
        )

    def _build_committed_point(
        self,
        path: str,
        frequency: float,
        loss: float,
        *,
        raw_dbm: float | None = None,
        path2_confirmed: bool,
        scan_round: int | None = None,
    ) -> CommittedPoint:
        assert self._stage_task_id is not None and self._grid is not None
        if path not in ("path1", "path2"):
            raise ValueError(f"线损路径必须是 path1/path2，收到 {path!r}")
        freq_value = float(frequency)
        loss_value = _valid_loss_value(loss, freq_value)
        raw_value = float(-loss_value) if raw_dbm is None else float(raw_dbm)
        if not math.isfinite(raw_value):
            raise MeasurementError(f"{freq_value:g} GHz 原始读数必须有限，收到 {raw_dbm!r}")

        round_number = self._current_round_number() if scan_round is None else int(scan_round)
        planned_pairs = self._committed_pair_set(round_number)
        planned_pairs.add((path, freq_value))

        p1_done = all(("path1", f) in planned_pairs for f in self._grid.frequencies)
        p2_done = all(("path2", f) in planned_pairs for f in self._grid.frequencies)
        if p1_done and p2_done:
            pending_path = None
        elif not p1_done:
            pending_path = "path1"
        else:
            pending_path = "path2"

        values = {
            VALUE_LOSS_DB: loss_value,
            VALUE_RAW_DBM: raw_value,
            VALUE_SOURCE_POWER_DBM: 0.0,
            VALUE_FREQUENCY_GHZ: freq_value,
            VALUE_PATH_INDEX: 1.0 if path == "path1" else 2.0,
            VALUE_PATH2_CONFIRMED: 1.0 if path2_confirmed else 0.0,
            VALUE_PATH1_COMPLETED: 1.0 if p1_done else 0.0,
            VALUE_PATH2_COMPLETED: 1.0 if p2_done else 0.0,
            VALUE_PENDING_PATH_INDEX: (
                0.0 if pending_path is None else (1.0 if pending_path == "path1" else 2.0)
            ),
        }
        return CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=self._stage_task_id,
                measurement_type=self.measurement_type,
                scan_round=round_number,
                frequency_ghz=freq_value,
                path=path,
            ),
            values=values,
            valid=True,
            complete=True,
        )

    def _committed_pair_set(self, scan_round: int) -> set[tuple[str, float]]:
        grid_freqs = set(self._grid.frequencies) if self._grid is not None else set()
        pairs: set[tuple[str, float]] = set()
        for item in self._committed_target_points(scan_round):
            if item.point.path in ("path1", "path2") and item.point.frequency_ghz in grid_freqs:
                pairs.add((item.point.path, item.point.frequency_ghz))
        return pairs

    def commit_path_point(
        self,
        path: str,
        frequency: float,
        loss_db: float,
        *,
        raw_dbm: float | None = None,
        path2_confirmed: bool | None = None,
    ) -> Any | None:
        """立即提交一条有效路径读数（点/进度/标记/轮次同事务），同轮重试幂等。

        返回存储 ``PointCommitResult``；未启用 checkpoint 续测时不写库返回 ``None``，
        但同步更新内存路径视图。越界/非有限读数与存储失败都不会计入内存视图，
        也不产生实时/进度成功事件；存储失败触发本服务安全停机请求后原样抛出。
        """
        if not isinstance(path, str) or path not in ("path1", "path2"):
            raise ValueError(f"路径必须是 path1/path2，收到 {path!r}")
        if isinstance(frequency, bool) or not isinstance(frequency, (int, float)):
            raise MeasurementError(f"线损频点必须是数值，收到 {frequency!r}")
        freq_value = float(frequency)
        if not math.isfinite(freq_value):
            raise MeasurementError(f"线损频点必须是有限数值，收到 {frequency!r}")
        loss_value = _valid_loss_value(loss_db, freq_value)
        if self._grid is not None and freq_value not in set(self._grid.frequencies):
            raise ValueError(f"频点 {frequency} 不在冻结线损计划内")

        confirmed_flag = self._attempt_path2_confirmed if path2_confirmed is None else bool(path2_confirmed)

        if not self._resume_enabled or self.checkpoint is None or self._stage_task_id is None:
            self._record_local_loss(path, freq_value, loss_value)
            return None

        round_number = self._current_round_number()
        committed = self._build_committed_point(
            path,
            freq_value,
            loss_value,
            raw_dbm=raw_dbm,
            path2_confirmed=confirmed_flag,
            scan_round=round_number,
        )
        pairs = self._committed_pair_set(round_number)
        pairs.add((path, freq_value))
        markers = self._build_markers(pairs, round_number)
        grid_complete = markers.is_grid_complete(self._grid)

        summary = self._resume_store.read_summary(self._stage_task_id)
        if summary.protection is not None and summary.protection.blocks_resume:
            raise MeasurementError("功率保护尚未由操作者排除，禁止提交线损测量点")
        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            if (
                summary.delivery_status is TaskDeliveryStatus.PENDING_PUBLISH
                and summary.progress.all_planned_points_valid
            ):
                return None
            raise MeasurementError("存档已离开 MEASURING 状态，拒绝继续提交线损测量点")

        closed_round = self._current_scan_round(round_number, completed=grid_complete)
        realtime_data: dict[str, Any] = {
            "frequency": freq_value,
            "path": 1 if path == "path1" else 2,
            "loss_db": loss_value,
        }
        if path == "path1":
            realtime_data["path1_loss"] = loss_value
            realtime_data["cable_losses"] = calculate_path1_cable_losses(
                Decibels(loss_value)
            ).to_mapping()
        else:
            realtime_data["path2_loss"] = loss_value
            if freq_value in self._path1_losses:
                realtime_data["path1_loss"] = self._path1_losses[freq_value]
                realtime_data["cable_losses"] = calculate_cable_losses(
                    Decibels(self._path1_losses[freq_value]),
                    Decibels(loss_value),
                    driver_enabled=self._driver_enabled,
                ).to_mapping()

        try:
            result = self._commit_checkpoint(
                committed,
                stage_task_id=self._stage_task_id,
                markers=markers,
                scan_round=closed_round,
                realtime_data=realtime_data,
                progress_stage=path,
                measurement=self.measurement_type,
            )
        except ResumeStoreError:
            # 存储失败：不在内存计入本点，确保本服务安全停机令牌置位后原样上抛。
            self.request_safety_shutdown()
            raise

        if result is not None:
            # 点已在库内提交（首次或幂等重复）：同步内存视图；成功实时/进度事件由
            # PointCommitAdapter 仅在新提交（非 duplicate）时发布，天然不重复。
            self._record_local_loss(path, freq_value, loss_value)
            if grid_complete:
                self._finalize_completed_storage(self._read_progress())
        elif self.cancellation_token.is_cancelled:
            self._check_cancelled()
        return result

    def _record_local_loss(self, path: str, freq: float, loss: float) -> None:
        if path == "path1":
            self._path1_losses[freq] = loss
        else:
            self._path2_losses[freq] = loss

    def _finalize_completed_storage(self, progress: ProgressSnapshot) -> None:
        """整网格点/标记/COMPLETED 轮次已同事务提交后，迁移交付态到 PENDING_PUBLISH。"""
        if self._resume_store is None or self._stage_task_id is None or self._grid is None:
            return
        detail = self._resume_store.load_task(self._stage_task_id)
        summary = detail.summary
        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            return
        if self._store_is_read_only(self._resume_store):
            raise MeasurementError("只读续测存档不允许执行交付状态写入")

        if progress.markers.scan_round != progress.scan_round:
            raise MeasurementError("完成标记轮次与当前进度轮次不一致，拒绝闭合线损任务")
        if not progress.markers.is_grid_complete(self._grid):
            raise MeasurementError("完成标记未覆盖全部计划路径×频点，拒绝闭合线损任务")

        assessment = evaluate_measurement_completion(
            markers=progress.markers,
            grid=self._grid,
            progress=progress,
            rounds=detail.rounds,
            protection=summary.protection,
        )
        if not assessment.measurement_complete:
            raise MeasurementError(
                "线损点齐但持久完成判据未满足: " + ", ".join(assessment.reasons)
            )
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
                f"线损完成后迁移 PENDING_PUBLISH 被拒绝: {decision.reason_code}",
                stage_task_id=self._stage_task_id,
                operation="transition_delivery_status",
            )

    def resume_state(self) -> CableLossResumeState:
        """从阶段任务存档只读重建当前恢复视图（不触发仪器，不改任何行）。"""
        if self._grid is None:
            raise RuntimeError("当前服务未绑定线损网格，无法计算续测状态")

        progress: ProgressSnapshot | None = None
        detail = None
        summary = None
        path1: dict[float, float] = {}
        path2: dict[float, float] = {}
        if self._resume_store is not None and self._stage_task_id is not None:
            detail = self._resume_store.load_task(self._stage_task_id)
            summary = detail.summary
            progress = summary.progress
            markers = progress.markers
            marked_pairs = set(markers.completed_path_frequencies)
            grid_already_complete = markers.is_grid_complete(self._grid)
            for row in self._committed_target_points(progress.scan_round):
                loss = self._extract_loss_from_point(row)
                if loss is None:
                    continue
                pair = (row.point.path, row.point.frequency_ghz)
                if pair not in marked_pairs and not grid_already_complete:
                    continue
                if row.point.path == "path1":
                    path1[row.point.frequency_ghz] = loss
                elif row.point.path == "path2":
                    path2[row.point.frequency_ghz] = loss
            next_round = progress.scan_round
            committed_count = progress.committed_valid_points
            last_committed = progress.last_committed
            assessment = evaluate_measurement_completion(
                markers=markers,
                grid=self._grid,
                progress=progress,
                rounds=detail.rounds,
                protection=summary.protection,
            )
            measurement_complete = assessment.measurement_complete
            delivery_status = summary.delivery_status
            resume_lifecycle = summary.resume_state
            protection = summary.protection
        else:
            markers = self._build_markers(self._completed_path_pairs(), 1)
            path1 = dict(self._path1_losses)
            path2 = dict(self._path2_losses)
            next_round = 1
            committed_count = len(set(markers.completed_path_frequencies))
            last_committed = None
            measurement_complete = False
            delivery_status = TaskDeliveryStatus.MEASURING
            resume_lifecycle = ResumeLifecycleState.MEASURING
            protection = None

        grid_complete = markers.is_grid_complete(self._grid)
        next_position = (
            determine_resume_start(
                self._stage_task_id or build_stage_task_id(self.run_id, STAGE_CABLE_LOSS),
                self._grid,
                markers,
                next_scan_round=next_round,
            )
            if not (protection is not None and protection.blocks_resume) and not grid_complete
            else None
        )
        planned_total = self._grid.planned_points_total
        fraction = min(1.0, committed_count / planned_total) if planned_total > 0 else 0.0

        return CableLossResumeState(
            stage_task_id=self._stage_task_id or "",
            pending_path=next_position.path if next_position is not None else None,
            next_frequency_ghz=next_position.frequency_ghz if next_position is not None else None,
            next_position=next_position,
            saved_position=last_committed,
            path1_losses=path1,
            path2_losses=path2,
            committed_valid_points=committed_count,
            planned_points_total=planned_total,
            progress_fraction=fraction,
            attempt_path2_confirmed=self._attempt_path2_confirmed,
            attempt_confirmed_path=self._attempt_confirmed_path,
            completed_path_frequencies=markers.completed_path_frequencies,
            completed_paths=markers.completed_paths,
            grid_complete=grid_complete,
            measurement_complete=measurement_complete,
            delivery_status=delivery_status,
            resume_state=resume_lifecycle,
        )

    def is_formal_result_complete(self) -> bool:
        """持久事实是否满足完整两路径测量完成且可发布（供用例保存正式结果前核验）。"""
        if self._grid is None or self._resume_store is None:
            return self._is_full_plan_complete_in_memory()
        state = self.resume_state()
        return (
            state.measurement_complete
            and state.grid_complete
            and state.committed_valid_points == state.planned_points_total
            and state.delivery_status is TaskDeliveryStatus.PENDING_PUBLISH
        )

    # ------------------------------------------------------------------
    # 续测预检与运行
    # ------------------------------------------------------------------

    def preflight_resume(
        self,
        *,
        path2_confirmed: bool | None = None,
        confirmed_path: str | int | None = None,
    ) -> None:
        """只读预检续测接线确认与保护条件：不触发仪器、不写库、不改确认状态。"""
        self._plan_resume(path2_confirmed=path2_confirmed, confirmed_path=confirmed_path)

    def _plan_resume(
        self,
        *,
        path2_confirmed: bool | None,
        confirmed_path: str | int | None,
    ) -> _CableLossRunPlan:
        if self._grid is None or self._resume_store is None:
            raise RuntimeError("preflight_resume 仅在绑定续测存档与网格后可用")

        summary = self._resume_store.read_summary(self._stage_task_id)
        if summary.protection is not None and summary.protection.blocks_resume:
            raise MeasurementError("功率保护尚未由操作者排除，禁止直接续测线损任务")

        state = self.resume_state()
        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            if summary.delivery_status is TaskDeliveryStatus.PENDING_PUBLISH and state.grid_complete:
                return _CableLossRunPlan(
                    target_path=None,
                    confirmed_path_for_call=None,
                    confirm_all_for_call=False,
                    fresh_start=False,
                    already_completed_delivery=True,
                    grid_complete=True,
                    mode="complete_existing",
                )
            raise MeasurementError(
                f"存档交付状态为 {summary.delivery_status.value}，不允许直接续测写入"
            )

        if self._store_is_read_only(self._resume_store) and not state.grid_complete:
            raise MeasurementError("只读续测存档不允许启动续测写入")

        explicit_confirmed: str | None = None
        if confirmed_path is not None:
            explicit_confirmed = _coerce_confirmed_path(confirmed_path)

        target_path = state.pending_path
        fresh_start = state.committed_valid_points == 0 and not state.completed_path_frequencies

        if explicit_confirmed is not None and target_path is not None and explicit_confirmed != target_path:
            raise MeasurementError(
                f"当前接线确认路径 {explicit_confirmed} 与待测路径 {target_path} 不一致，拒绝开测"
            )

        if state.grid_complete or target_path is None:
            # 点已全部在库内，只差轮次闭合/交付态迁移。
            if self._store_is_read_only(self._resume_store):
                raise MeasurementError("只读续测存档不允许闭合写入")
            return _CableLossRunPlan(
                target_path=None,
                confirmed_path_for_call=None,
                confirm_all_for_call=False,
                fresh_start=False,
                already_completed_delivery=False,
                grid_complete=True,
                mode="finalize_existing",
            )

        # 情况 A：显式给出 confirmed_path -> 只确认这一条路径，测完该路径后停在下一确认点。
        if explicit_confirmed is not None:
            return _CableLossRunPlan(
                target_path=target_path,
                confirmed_path_for_call=explicit_confirmed,
                confirm_all_for_call=False,
                fresh_start=fresh_start,
                already_completed_delivery=False,
                grid_complete=False,
                mode="run",
            )

        # 情况 B：未给 confirmed_path，按 path2_confirmed 与实例内已确认状态判定。
        if fresh_start:
            # 全新任务首次开测：未传参（None）或 True 沿用旧 run() 一口气测两路径；False 先测路径 1。
            continuous = path2_confirmed is not False
            return _CableLossRunPlan(
                target_path=target_path,
                confirmed_path_for_call=target_path,
                confirm_all_for_call=continuous,
                fresh_start=True,
                already_completed_delivery=False,
                grid_complete=False,
                mode="run",
            )

        if target_path == "path2":
            allowed = (
                path2_confirmed is True
                or self._attempt_confirmed_path == "path2"
                or self._attempt_path2_confirmed
            )
            if allowed:
                return _CableLossRunPlan(
                    target_path="path2",
                    confirmed_path_for_call="path2",
                    confirm_all_for_call=False,
                    fresh_start=False,
                    already_completed_delivery=False,
                    grid_complete=False,
                    mode="run",
                )
            # 路径 2 未确认属于正常等待边界：发检查点并返回 waiting，不开测。
            return _CableLossRunPlan(
                target_path="path2",
                confirmed_path_for_call=None,
                confirm_all_for_call=False,
                fresh_start=False,
                already_completed_delivery=False,
                grid_complete=False,
                mode="wait_path2",
            )

        # target_path == "path1" 且已有持久部分进度：必须确认路径 1 接线才能续跑。
        if path2_confirmed is False or self._attempt_confirmed_path == "path1":
            return _CableLossRunPlan(
                target_path="path1",
                confirmed_path_for_call="path1",
                confirm_all_for_call=False,
                fresh_start=False,
                already_completed_delivery=False,
                grid_complete=False,
                mode="run",
            )
        raise MeasurementError("当前待测路径 1 接线尚未确认，拒绝自动开测")

    def run(
        self,
        *,
        path2_confirmed: bool | None = None,
        confirmed_path: str | int | None = None,
    ) -> dict[str, Any]:
        if not self._resume_enabled:
            legacy_p2 = True if path2_confirmed is None else bool(path2_confirmed)
            return self._run_legacy(path2_confirmed=legacy_p2)
        return self._run_resumable(
            path2_confirmed=path2_confirmed,
            confirmed_path=confirmed_path,
        )

    def _run_resumable(
        self,
        *,
        path2_confirmed: bool | None,
        confirmed_path: str | int | None,
    ) -> dict[str, Any]:
        assert self._grid is not None and self._resume_store is not None
        # 预检与已完成只读分支都在 try/cleanup 之前：失败零仪器动作，已完成零清理零写入。
        # S2.2-N3 契约论证：complete_existing 保持 S2.2 冻结的「零清理零写入」只读重入边界
        # （已完成实例重入 run 不重复触碰硬件/连接、不重复保存结果）；该边界成立的前提是
        # 下方所有「首次使双路径到达完整状态」的分支（含越序补齐守卫）绝不以 waiting 跳过
        # 各自 try/finally 中的 finish_cleanup_with_events 终结清理。
        plan = self._plan_resume(path2_confirmed=path2_confirmed, confirmed_path=confirmed_path)
        self._check_cancelled()

        if plan.mode == "complete_existing":
            self._refresh_losses_from_committed()
            if not self._is_full_plan_complete_in_memory():
                raise MeasurementError("存档已离开 MEASURING 但缺少完整两路径持久点")
            return self._build_complete_payload()

        keep_open_for_wait = False
        try:
            self._refresh_losses_from_committed()

            if plan.mode == "finalize_existing":
                progress = self._read_progress()
                self._finalize_completed_storage(progress)
                self._refresh_losses_from_committed()
                if not self.is_formal_result_complete():
                    raise MeasurementError("线损存档点齐但持久完成判据未满足")
                result = self._build_and_save_complete_result()
                self._progress(1.0, "complete")
                return result

            if plan.mode == "wait_path2":
                self._check_cancelled()
                _publish(
                    self.event_sink,
                    CheckpointEvent(self.run_id, checkpoint="path2", prompt="请连接路径2"),
                )
                keep_open_for_wait = True
                return {
                    "path1_losses": dict(self._path1_losses),
                    "path2_losses": dict(self._path2_losses),
                    "status": "waiting",
                }

            if plan.confirmed_path_for_call is not None:
                self.confirm_wiring(plan.confirmed_path_for_call)
            if plan.confirm_all_for_call:
                self._attempt_path2_confirmed = True

            paths_to_visit: tuple[str, ...]
            if plan.target_path == "path1":
                paths_to_visit = ("path1", "path2") if plan.confirm_all_for_call else ("path1",)
            else:
                paths_to_visit = ("path2",)

            for current_path in paths_to_visit:
                self._check_cancelled()
                path_map = self._path1_losses if current_path == "path1" else self._path2_losses
                pending_freqs = [
                    float(f) for f in self._grid.frequencies if float(f) not in path_map
                ]
                if not pending_freqs:
                    continue

                if current_path == "path2" and not self._attempt_path2_confirmed:
                    self._check_cancelled()
                    _publish(
                        self.event_sink,
                        CheckpointEvent(self.run_id, checkpoint="path2", prompt="请连接路径2"),
                    )
                    keep_open_for_wait = True
                    return {
                        "path1_losses": dict(self._path1_losses),
                        "path2_losses": dict(self._path2_losses),
                        "status": "waiting",
                    }

                for freq in pending_freqs:
                    self._check_cancelled()
                    loss, raw_dbm = self._measure_path_loss_with_raw(freq)
                    # 已有效完成的读数立即逐点提交落库；提交后再检查取消请求，
                    # 确保已测得的有效点不丢失且不会在取消后多发新点。
                    self.commit_path_point(
                        current_path,
                        freq,
                        loss,
                        raw_dbm=raw_dbm,
                        path2_confirmed=self._attempt_path2_confirmed,
                    )
                    self._check_cancelled()

            # S2.2-N3：仅确认路径 1 时，只有当前持久网格确实未全部完成才可返回 waiting。
            # 若路径 2 曾被越序提前提交齐全，本次补齐路径 1 最后一笔 commit_path_point 已把
            # 双路径闭合并将交付态推进至 PENDING_PUBLISH，绝不能再返回 waiting 跳过本次
            # finally 终结清理，而必须落入下方完整结果重建分支并由 finally 执行安全清理。
            if (
                plan.target_path == "path1"
                and not plan.confirm_all_for_call
                and not (
                    self._is_full_plan_complete_in_memory()
                    and self.is_formal_result_complete()
                )
            ):
                # 本次调用只确认了路径 1 且路径 2 仍未齐：停在路径 2 确认点，不产出正式结果。
                self._check_cancelled()
                _publish(
                    self.event_sink,
                    CheckpointEvent(self.run_id, checkpoint="path2", prompt="请连接路径2"),
                )
                keep_open_for_wait = True
                return {
                    "path1_losses": dict(self._path1_losses),
                    "path2_losses": dict(self._path2_losses),
                    "status": "waiting",
                }

            self._check_cancelled()
            # 从持久库重读全部当前轮有效点，正式结果只由已提交完整双路径点重建。
            self._refresh_losses_from_committed()
            if not self._is_full_plan_complete_in_memory() or not self.is_formal_result_complete():
                raise MeasurementError("线损收尾核验失败：持久双路径有效点未完成")

            result = self._build_and_save_complete_result()
            self._progress(1.0, "complete")
            return result
        finally:
            if not keep_open_for_wait:
                finish_cleanup_with_events(
                    self._cleanup,
                    events=self.cleanup_events,
                    run_id=self.run_id,
                    stage=self.measurement_type,
                    operation_id=self.cleanup_operation_id,
                    reason="cable_cleanup",
                )

    def _is_full_plan_complete_in_memory(self) -> bool:
        if self._grid is None:
            return False
        return all(
            float(f) in self._path1_losses and float(f) in self._path2_losses
            for f in self._grid.frequencies
        )

    def _build_complete_payload(self) -> dict[str, Any]:
        assert self._grid is not None
        frequencies = tuple(Frequency.from_ghz(f) for f in self._grid.frequencies)
        losses = CableLossTable(
            {frequency: self._completed_profile(frequency) for frequency in frequencies}
        )
        return {"cable_losses": losses.to_document()}

    def _build_and_save_complete_result(self) -> dict[str, Any]:
        result = self._build_complete_payload()
        self._save(result)
        return result

    def _run_legacy(self, *, path2_confirmed: bool) -> dict[str, Any]:
        frequencies = tuple(
            Frequency.from_ghz(value) for value in self.config["test_frequencies"]
        )
        path1: dict[float, float] = dict(self._path1_losses)
        path2: dict[float, float] = dict(self._path2_losses)
        waiting_for_path2 = False
        try:
            if not path1:
                _publish(self.event_sink, CheckpointEvent(self.run_id, checkpoint="path1", prompt="请连接路径1"))
                for index, frequency in enumerate(frequencies):
                    path1[frequency.ghz] = self.measure_path_loss(frequency.ghz)
                    self._path1_losses = dict(path1)
                    # 路径 1 只测得线①/线②，路径 2 的线缆不发占位 0。
                    profile = calculate_path1_cable_losses(
                        Decibels(path1[frequency.ghz]),
                    )
                    _publish(
                        self.event_sink,
                        RealtimeDataEvent(
                            self.run_id,
                            measurement=self.measurement_type,
                            data={
                                "frequency": frequency.ghz,
                                "path": 1,
                                "path1_loss": path1[frequency.ghz],
                                "cable_losses": profile.to_mapping(),
                            },
                        ),
                    )
                    self._progress((index + 1) / (2 * len(frequencies)), "path1")
            if not path2_confirmed:
                self._check_cancelled()
                _publish(self.event_sink, CheckpointEvent(self.run_id, checkpoint="path2", prompt="请连接路径2"))
                waiting_for_path2 = True
                return {"path1_losses": path1, "path2_losses": path2, "status": "waiting"}
            # 路径2的确认由GUI在第一次运行返回waiting后完成。
            # 继续运行时不能再次发布检查点，否则GUI会把同一个确认事件
            # 当成新的弹窗请求，而路径2测量已经开始执行。
            for index, frequency in enumerate(frequencies):
                path2[frequency.ghz] = self.measure_path_loss(frequency.ghz)
                self._path2_losses = dict(path2)
                profile = self._completed_profile(frequency)
                _publish(
                    self.event_sink,
                    RealtimeDataEvent(
                        self.run_id,
                        measurement=self.measurement_type,
                        data={
                            "frequency": frequency.ghz,
                            "path": 2,
                            "path1_loss": path1[frequency.ghz],
                            "path2_loss": path2[frequency.ghz],
                            "cable_losses": profile.to_mapping(),
                        },
                    ),
                )
                self._progress(0.5 + (index + 1) / (2 * len(frequencies)), "path2")
            self._check_cancelled()
            losses = CableLossTable({frequency: self._completed_profile(frequency) for frequency in frequencies})
            result = {"cable_losses": losses.to_document()}
            self._save(result)
            self._progress(1.0, "complete")
            return result
        finally:
            if not waiting_for_path2:
                finish_cleanup_with_events(
                    self._cleanup,
                    events=self.cleanup_events,
                    run_id=self.run_id,
                    stage=self.measurement_type,
                    operation_id=self.cleanup_operation_id,
                    reason="cable_cleanup",
                )


__all__ = [
    "CABLE_LOSS_GAIN_TOLERANCE_DB",
    "CABLE_LOSS_MAX_LOSS_DB",
    "CableLossResumeState",
    "CableLossService",
    "VALUE_FREQUENCY_GHZ",
    "VALUE_LOSS_DB",
    "VALUE_PATH1_COMPLETED",
    "VALUE_PATH2_COMPLETED",
    "VALUE_PATH2_CONFIRMED",
    "VALUE_PATH_INDEX",
    "VALUE_PENDING_PATH_INDEX",
    "VALUE_RAW_DBM",
    "VALUE_SOURCE_POWER_DBM",
]
