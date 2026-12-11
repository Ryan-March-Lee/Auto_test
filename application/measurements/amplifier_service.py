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
from typing import Any, Callable

from application.dto.measurement_events import (
    RealtimeDataEvent,
    StoppedEvent,
)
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
)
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
    MeasurementInstrumentPort,
)


logger = logging.getLogger("pa_auto_test." + __name__)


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
                 *, configuration_snapshot: Mapping[str, Any] | None = None, **kwargs: Any):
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
        super().__init__(inputs, instrument, **kwargs)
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

    @property
    def recovered_cleanup_failures(self) -> tuple[tuple[str, BaseException | str], ...]:
        """恢复前已被消费的异常所携带的清理失败事实（兼容读取入口）。"""
        return self.recovery.cleanup_failures

    def partial_payload(self) -> dict[str, Any]:
        """返回已经完整扫完的主功放频点结果。"""
        return {
            "results": dict(self._results),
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
    ) -> dict[str, Any]:
        """扫描一个频点，并按**整次测量**发布进度。

        ``frequency_index`` / ``frequency_count`` 描述本频点在整次主功放测量里的
        位置：进度始终是 0～1 的整体比例，不在每个频点重新从 0 开始。只扫单个频点
        的调用方保留默认值，此时整体进度就等于本频点进度。

        压缩提前结束是正常完成：显式补发本频点结尾的整体进度，下个频点因此从正确
        的起点继续；DUT 输入保护触发时属于异常停止，不补发结尾进度。
        """
        if frequency_count < 1:
            raise ValueError("frequency_count 必须至少为 1")
        if not 0 <= frequency_index < frequency_count:
            raise ValueError(
                "frequency_index 必须落在 [0, frequency_count) 内"
            )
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
        last_progress = 0.0
        baseline = None
        baseline_points = 3
        compression_type = f"{compression_value.db:g}dB"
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
                    self._message(
                        f"DUT 输入保护触发: {frequency} GHz, {dut_input.dbm:.2f} dBm > {maximum:.2f} dBm"
                    )
                    _publish(
                        self.event_sink,
                        StoppedEvent(self.run_id, reason="DUT 输入功率保护", emergency=True),
                    )
                    frequency_complete = False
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
                _publish(self.event_sink, RealtimeDataEvent(self.run_id, measurement=self.measurement_type,
                    data={"frequency": frequency, "sweep_data": {key: list(value) for key, value in data.items()},
                          "compression_type": compression_type,
                          "small_signal_gain_db": baseline.db if baseline is not None else None,
                          "current_point": {"sg_power": sg_power.dbm, "dut_input_power": dut_input.dbm,
                                            "output_power": output.dbm, "gain": gain.db,
                                            "efficiency": data["efficiency"][-1],
                                            "dc_power": dc_power}}))
                last_progress = (
                    frequency_index + (index + 1) / point_count
                ) / frequency_count
                self._progress(last_progress, "scan")
                if baseline is not None and index >= baseline_points and (baseline - gain).db >= compression_value.db:
                    break
            # 压缩提前结束也代表本频点完成：补发结尾进度，避免进度停在中途、
            # 下个频点又从本频点起点倒退。正常扫完整组点时结尾已发布过，不重复。
            if frequency_complete:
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
                "compression_point": result.compression_point.to_mapping(),
                "small_signal_gain": result.small_signal_gain.db, "sweep_data": data,
                "compression_achieved": result.compression_achieved}

    def _sweep_with_recovery(
        self, frequency, *, frequency_index, frequency_count, scan_points=None,
    ):
        """执行单频点扫描；扫描服务只把通信故障交给恢复编排。"""
        return self.recovery.sweep_with_recovery(
            lambda: self.perform_power_sweep(
                frequency.ghz,
                frequency_index=frequency_index,
                frequency_count=frequency_count,
                scan_points=scan_points,
            ),
            frequency=frequency,
        )

    def _power_off_with_recovery(self, power_off: Callable[[], None]) -> None:
        """安全下电的通信故障恢复由恢复编排负责。"""
        self.recovery.power_off_with_recovery(power_off)

    def run(self) -> dict[str, Any]:
        results = self._results
        try:
            self._check_cancelled()
            # 整次运行的扫描点必须在任何设备动作前确定：多频点配置里后一个频点的
            # 目标表或源功率问题，不能等前一个频点已经上电扫完才暴露。
            plans = plan_amplifier_run_points(
                self.inputs,
                loss_table=self.loss_table,
                driver_targets=self._driver_targets,
            )
            if self.inputs.driver_enabled:
                self.inst_ctrl.setup_driver_amplifier_power()
            self.inst_ctrl.setup_dut_power()
            self.inst_ctrl.power_on_sequence()
            self._wait_or_cancel(2)
            frequencies = tuple(self.inputs.frequencies)
            for frequency_index, frequency in enumerate(frequencies):
                self._check_cancelled()
                results[frequency.key] = self._sweep_with_recovery(
                    frequency,
                    frequency_index=frequency_index,
                    frequency_count=len(frequencies),
                    scan_points=plans[frequency],
                )
            result = {"results": results, "configuration_snapshot": self.configuration_snapshot}
        finally:
            self._finish_action(
                lambda: self._cleanup_amplifier(self.inst_ctrl.power_off_sequence),
                "主功放安全清理",
            )
        self._check_cancelled()
        self._save(result)
        return result

    def _cleanup_amplifier(self, power_off: Callable[[], None]) -> CleanupRecord:
        return super()._cleanup(lambda: self._power_off_with_recovery(power_off))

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


__all__ = ["AmplifierMeasurementService"]
