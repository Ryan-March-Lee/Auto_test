"""线损测量服务：0 dBm 无源链路的两条路径读数与有效性边界。

PG-04 E5 把这套硬件动作从通用 ``services.py`` 迁到独立模块；服务基类（能力校验、
取消等待、事件与清理记录）仍由:
mod:`application.measurements.service_base` 提供，纯线损计算继续留在
:mod:`domain.measurement.calculations`。
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from application.dto.measurement_events import CheckpointEvent, RealtimeDataEvent
from application.errors import MeasurementError
from application.ports.measurement_instrument import MeasurementInstrumentPort
from application.ports.measurement_session import CleanupRecord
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

    #: 没有配置时每个频点在 RF 打开后、读数之前的稳定时间（秒）。配置里的
    #: ``other_parameters.settle_delay_s`` 会覆盖它；这里保留历史节奏（1 秒/点）。
    default_settle_delay_s = DEFAULT_CABLE_LOSS_SETTLE_DELAY_S

    def __init__(self, config: Mapping[str, Any], instrument: MeasurementInstrumentPort, **kwargs: Any):
        kwargs.setdefault("settle_delay_s", self.default_settle_delay_s)
        super().__init__(_mapping_config(config), instrument, **kwargs)
        # 旧的直接调用只传频点，保留原四线算法。
        self._driver_enabled = self.config.get("driver_enabled", True)
        self._path1_losses: dict[float, float] = {}
        self._path2_losses: dict[float, float] = {}

    def measure_path_loss(self, frequency: float) -> float:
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
            return _cable_loss_from_reading(raw, frequency)
        finally:
            # 最后一次读数期间到达的停止请求也必须先于局部清理失败成为主异常。
            finish_local_action(
                self.inst_ctrl.rf_output_off,
                check_cancelled=self._check_cancelled,
                defer_successful_cancellation=True,
            )

    @property
    def path1_losses(self) -> dict[float, float]:
        """Return the path-1 measurements collected so far."""
        return dict(self._path1_losses)

    def _completed_profile(self, frequency: Frequency) -> CableLossProfile:
        return calculate_cable_losses(
            Decibels(self._path1_losses[frequency.ghz]),
            Decibels(self._path2_losses[frequency.ghz]),
            driver_enabled=self._driver_enabled,
        )

    def partial_payload(self) -> dict[str, Any]:
        """停止时返回已经完整测完两条路径的频点。

        线损只有在同一频点的路径 1 与路径 2 都完成后才有正式线缆损耗；停在
        路径 1 或路径 2 中途时，没有完整频点就返回空 ``cable_losses``。
        """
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

    def run(self, *, path2_confirmed: bool = True) -> dict[str, Any]:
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
    "CableLossService",
]
