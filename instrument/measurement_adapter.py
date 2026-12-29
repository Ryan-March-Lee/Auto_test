"""Adapter from instrument drivers/session to the measurement service port."""

from __future__ import annotations

from typing import Callable, Iterable, Mapping

from application.errors import (
    DeviceCapabilityError,
    FailureRecord,
    SpectrumAnalyzerCommunicationError,
)

from ._logging import get_logger
from .power_control import PowerControlError, PowerController, PowerGroupPlan, PowerOffInterlock
from .power_protection import PowerProtectionSetup
from .safety import InstrumentSafetyError
from .session import ManagedInstrumentSession
from .transport.scpi_transport import ScpiTransportError
from .transport.visa_transport import is_visa_transfer_failure

logger = get_logger(__name__)


class PortMeasurementAdapter:
    """Expose the measurement service port over explicit instrument ports.

    ``dut_power_plan`` / ``driver_power_plan`` are the **only** source of
    channel selection and ordering: each :class:`PowerGroupPlan` list is the
    power-on order, and each step carries its working voltage/current.  The
    adapter never interprets a gate/drain role and never infers order from a
    channel name.

    ``qualified_power_channels`` marks channel names that must be routed as
    ``<supply>/<channel>`` tokens (multi-supply hardware), and
    ``emergency_channels`` fixes the exact channels a shutdown must switch off.
    Both are explicit construction inputs; nothing is inferred from attributes
    of the injected power supply.  When ``emergency_channels`` is omitted the
    adapter switches off the declared plan channels in reverse global order.

    ``power_channel_labels`` maps each routing token to its log text
    (``短标签/CHx``).  Routing and logging stay separate: the token is what the
    device receives, the label is what the operator reads.

    ``sleep_fn`` and ``cancellation_check`` are injected for deterministic
    tests and for the application cancellation token: the check is evaluated
    before each channel action, after it, and around the group delay.
    """

    def __init__(
        self,
        session,
        *,
        dut_power_plan: PowerGroupPlan | None = None,
        driver_power_plan: PowerGroupPlan | None = None,
        qualified_power_channels: bool = False,
        emergency_channels: Iterable[tuple[int, str]] | None = None,
        power_channel_labels: Mapping[str, str] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        cancellation_check: Callable[[], None] | None = None,
        prepare_power_group: PowerProtectionSetup | None = None,
        reconnect_spectrum: Callable[[Callable[[], None]], None] | None = None,
    ):
        self.session = session
        self.signal_gen = session.signal_generator
        self.signal_generator = session.signal_generator
        self.spectrum_analyzer = session.spectrum_analyzer
        self.power_supply = session.power_supply
        self.qualified_power_channels = bool(qualified_power_channels)
        self.sleep_fn = sleep_fn
        self.cancellation_check = cancellation_check
        self._prepare_power_group = prepare_power_group
        self._reconnect_spectrum = reconnect_spectrum
        # token -> 日志写法：只用于日志，``emergency_channels`` / ``_last_emergency_power_off``
        # 仍保存路由 token，安全记录必须能被程序再对一次。
        self.power_channel_labels = {
            str(token): str(text) for token, text in (power_channel_labels or {}).items()
        }
        self.dut_power_plan = _checked_plan("DUT", dut_power_plan)
        self.driver_power_plan = _checked_plan("driver", driver_power_plan)
        self._validate_power_plans()
        self.emergency_channels: tuple[tuple[int, str], ...] = (
            tuple(emergency_channels)
            if emergency_channels is not None
            else tuple((0, token) for token in self.dut_power_plan.tokens + self.driver_power_plan.tokens)
        )
        self._session_cleaned = False
        self._held_supply_id: str | None = None
        self._active_power_groups: dict[str, tuple[str, ...]] = {}
        # 冻结计划只用于整组核验；清理只处理确实发出过 ON 的通道。
        self._frozen_main_scope = self.dut_power_plan.tokens + self.driver_power_plan.tokens
        self._possible_power_groups: dict[str, tuple[str, ...]] = {}
        self._confirmed_power_off_channels: set[str] = set()
        self._main_amplifier_started = False
        # 组本次尝试上电的先后顺序：阶段结算按它逆序关闭，先驱动功放后 DUT。
        self._powered_group_order: list[str] = []
        # 急停成功关闭的通道；与 ``emergency_power_off_all`` 的返回值（失败项）区分。
        self._last_emergency_power_off_succeeded: list[tuple[int, str]] = []

    def _validate_power_plans(self) -> None:
        overlap = set(self.dut_power_plan.tokens) & set(self.driver_power_plan.tokens)
        if overlap:
            raise ValueError(
                f"DUT and driver power channels overlap: {', '.join(sorted(overlap))}"
            )

    def _controller(
        self, plan: PowerGroupPlan, channels: Iterable[str] | None = None
    ) -> PowerController:
        delays = {
            step.channel: step.power_on_delay_s
            for step in plan.channels
            if step.power_on_delay_s is not None
        }
        return PowerController(
            self.power_supply,
            tuple(channels) if channels is not None else plan.tokens,
            inter_channel_delay_s=plan.inter_channel_delay_s,
            channel_delays_s=delays,
            sleep_fn=self.sleep_fn,
            channel_labels=self.power_channel_labels,
            shutdown_policy=self.session.shutdown_policy if isinstance(self.session, ManagedInstrumentSession) else None,
            halt_on_failure=isinstance(self.session, ManagedInstrumentSession) and self.session.halt_power_off_on_failure,
        )

    def set_frequency(self, frequency_ghz: float, *, timeout_s: float = 5.0) -> None:
        frequency_hz = float(frequency_ghz) * 1e9
        self.signal_generator.set_frequency_hz(frequency_hz, timeout_s=timeout_s)
        self._spectrum_io(self.spectrum_analyzer.set_center_frequency_hz, frequency_hz, timeout_s=timeout_s)

    def set_power(self, power_dbm: float, *, timeout_s: float = 5.0) -> None:
        was_enabled = bool(self.signal_generator.rf_enabled)
        if was_enabled:
            self.signal_generator.set_rf_enabled(False, timeout_s=timeout_s)
        # 功率写入成功后才恢复原来的 RF 状态。失败时保持 RF 关闭：在未确认的
        # 输出电平上重新打开 RF 会把功放置于未知驱动状态。
        self.signal_generator.set_power_dbm(power_dbm, timeout_s=timeout_s)
        if was_enabled:
            self.signal_generator.set_rf_enabled(True, timeout_s=timeout_s)

    def set_center_frequency(self, frequency_ghz: float, *, timeout_s: float = 5.0) -> None:
        self._spectrum_io(self.spectrum_analyzer.set_center_frequency_hz, float(frequency_ghz) * 1e9, timeout_s=timeout_s)

    def set_span(self, span_mhz: float, *, timeout_s: float = 5.0) -> None:
        self._spectrum_io(self.spectrum_analyzer.set_span_hz, float(span_mhz) * 1e6, timeout_s=timeout_s)

    def measure_power_with_average(self, *, timeout_s: float = 10.0) -> float:
        return self._spectrum_io(self.spectrum_analyzer.measure_peak_power_dbm, timeout_s=timeout_s)

    def _spectrum_io(self, action, *args, timeout_s):
        try:
            return action(*args, timeout_s=timeout_s)
        except ScpiTransportError as error:
            if self._reconnect_spectrum is not None and is_visa_transfer_failure(error):
                notes = tuple(getattr(error, "__notes__", ()))
                raise SpectrumAnalyzerCommunicationError(
                    _message_with_notes(f"频谱仪：{error}", notes)
                ) from error
            raise

    def recover_spectrum_analyzer(self, *, check_cancelled: Callable[[], None]) -> None:
        if self._reconnect_spectrum is None:
            raise RuntimeError("没有可用的频谱仪重连计划")
        self._reconnect_spectrum(check_cancelled)

    def verify_active_bias(self, *, check_cancelled: Callable[[], None]) -> None:
        if self._main_amplifier_started:
            self.verify_main_amplifier_power(check_cancelled=check_cancelled)
            return
        self.power_supply.verify_active_bias(self._active_channels(), check_cancelled=check_cancelled)

    def rf_output_on(self, *, timeout_s: float = 5.0) -> None:
        self.session.set_rf_enabled(True, timeout_s=timeout_s)

    def rf_output_off(self, *, timeout_s: float = 5.0) -> None:
        self.session.set_rf_enabled(False, timeout_s=timeout_s)

    def confirm_rf_off(self, *, timeout_s: float = 5.0) -> None:
        if self.signal_generator.read_rf_enabled(timeout_s=timeout_s) is not False:
            raise RuntimeError("射频输出未确认关闭")

    def recover_power_supply(
        self, supply_id: str, *, report, check_cancelled, verify_bias: bool
    ) -> None:
        if verify_bias:
            self._require_main_amplifier_execution_complete()
        self.power_supply.recover_supply(
            supply_id, report=report, check_cancelled=check_cancelled,
            verify_bias=verify_bias,
            active_channels=(
                self._main_amplifier_scope() if verify_bias else self._active_channels()
            ),
        )

    def _active_channels(self) -> tuple[str, ...]:
        return tuple(channel for group in self._powered_group_order
                     for channel in self._active_power_groups[group])

    def hold_power_shutdown(self, reason: str, *, supply_id: str) -> None:
        self.session.power_shutdown_hold = reason
        self._held_supply_id = supply_id

    def retry_held_power_shutdown(self) -> None:
        """仅供操作者主动重试清理：重新核对身份，仍由漏极联锁放行。"""
        if self._held_supply_id is None:
            return
        self.rf_output_off()
        self.confirm_rf_off()
        self.recover_power_supply(
            self._held_supply_id, report=lambda *args: None,
            check_cancelled=lambda: None, verify_bias=False,
        )
        self.session.power_shutdown_hold = None
        self._held_supply_id = None

    def start_measurement(self) -> None:
        """Enter the measurement state without enabling DUT power outputs."""
        self.session.start_measurement()

    def begin_stage(self) -> None:
        """下一阶段开始前确认同一端口可以复用。

        复用条件由会话自己裁定（已结算到 ``PREPARED`` 且 RF 关闭）；适配器只负责
        把失败翻译成阶段启动失败，不在这里重新打开资源。
        """
        if self._session_cleaned:
            raise RuntimeError("instrument session has already been cleaned")
        self.session.require_stage_ready()

    def end_stage(self, *, timeout_s: float = 30.0) -> None:
        """成功阶段结束后结算会话；失败时调用方必须关闭端口。

        适配器按本次尝试上电顺序的逆序关闭活动电源组；关断动作经会话执行，
        因此会话保留“可能已上电”的通道集合。任一组关闭失败都不结算会话，
        让协调器按异常阶段关闭端口，并可在后续 ``close_all()`` 里重试。
        """
        if self._session_cleaned:
            raise RuntimeError("instrument session has already been cleaned")
        failures = []
        try:
            self.rf_output_off(timeout_s=timeout_s)
            self.confirm_rf_off(timeout_s=timeout_s)
        except Exception as error:
            failures.append(FailureRecord("rf_output_off", error))
        for group in reversed(tuple(self._powered_group_order)):
            try:
                self._power_off_group(group, timeout_s=timeout_s)
            except (DeviceCapabilityError, InstrumentSafetyError, OSError, RuntimeError, ValueError) as error:
                # 清理聚合：一组失败不阻止尝试其余组
                failures.append(FailureRecord("power_supplies", error))
        if failures:
            raise InstrumentSafetyError("阶段结束前的电源关闭失败", failures)
        self.session.end_stage(timeout_s=timeout_s)
        self._active_power_groups.clear()
        self._possible_power_groups.clear()
        self._powered_group_order.clear()
        self._main_amplifier_started = False

    def emergency_power_off_all(self, *, timeout_s: float = 5.0) -> list[BaseException]:
        """Switch off the explicitly configured channels before closing.

        Returns the failures of the channels that could not be switched off.
        ``_last_emergency_power_off_succeeded`` records the ``(supply index,
        channel)`` pairs that did switch off, so a caller never has to read the
        return value backwards: a non-empty return means "these channels still
        need attention", an empty return means every configured channel was
        switched off successfully.

        ``emergency_channels`` already carry the explicit ``supply_id/CHx`` token
        of each declared plan channel; the log shows the supply short label and
        the channel the operator has to confirm on the front panel.
        """
        errors = []
        self._last_emergency_power_off_succeeded = []
        targets = tuple(channel for _, channel in self.emergency_channels)
        controller = self._controller(PowerGroupPlan(), channels=targets)
        try:
            if isinstance(self.session, ManagedInstrumentSession):
                self.session.require_power_shutdown_allowed()
            controller.power_off(timeout_s=timeout_s)
        except PowerControlError as error:
            errors.extend(error.errors)
        except PowerOffInterlock as error:
            # The hold is checked before the controller attempts any channel.
            # Its empty remaining list is not an OFF result and must not clear
            # the session's unresolved powered channels.
            return [error]
        remaining = set(controller.remaining_channels)
        if isinstance(self.session, ManagedInstrumentSession):
            self.session.record_power_off_result(targets, controller.remaining_channels)
        self._confirmed_power_off_channels.update(
            channel for channel in targets if channel not in remaining
        )
        for group, channels in tuple(self._possible_power_groups.items()):
            unsettled = tuple(
                channel for channel in channels
                if channel not in targets or channel in remaining
            )
            if unsettled:
                self._possible_power_groups[group] = unsettled
            else:
                self._possible_power_groups.pop(group, None)
        self._last_emergency_power_off_succeeded = [
            pair for pair in reversed(self.emergency_channels) if pair[1] not in remaining
        ]
        for _, channel in self._last_emergency_power_off_succeeded:
            logger.info("紧急关闭电源通道 %s", self._channel_display(channel))
        return errors

    def _channel_display(self, channel) -> str:
        """日志里的通道名：``短标签/CHx``；没有登记时退回路由 token。"""
        token = str(channel)
        return self.power_channel_labels.get(token) or token

    def set_voltage(self, supply_name: str, channel: str, voltage: float) -> None:
        self.power_supply.set_voltage_v(self._power_channel(supply_name, channel), voltage)

    def set_current(self, supply_name: str, channel: str, current: float) -> None:
        self.power_supply.set_current_limit_a(
            self._power_channel(supply_name, channel), current
        )

    def read_voltage(self, supply_name: str, channel: str) -> float:
        return self.power_supply.read_voltage_v(self._power_channel(supply_name, channel))

    def read_current(self, supply_name: str, channel: str) -> float:
        return self.power_supply.read_current_a(self._power_channel(supply_name, channel))

    def _power_channel(self, supply_name: str, channel: str) -> str:
        """Return the explicit physical channel token for the power supply."""
        if not self.qualified_power_channels:
            return channel
        if not isinstance(supply_name, str) or not supply_name.strip():
            raise ValueError("限定电源通道必须提供电源名称")
        return f"{supply_name}/{channel}"

    def setup_driver_amplifier_power(self) -> None:
        self._configure_plan(self.driver_power_plan)

    def setup_dut_power(self) -> None:
        self._require_power_plan_ready()
        self._configure_plan(self.dut_power_plan)

    def _configure_plan(self, plan: PowerGroupPlan) -> None:
        protection = self._prepare_power_group
        if protection is not None:
            protection.check_before_writes(
                plan.tokens, self.cancellation_check, phase="写入电压/限流前", clear_history=True,
            )
        for step in plan.channels:
            if step.voltage_v is not None:
                self.power_supply.set_voltage_v(step.channel, step.voltage_v)
            if step.current_a is not None:
                self.power_supply.set_current_limit_a(step.channel, step.current_a)
        if protection is not None:
            protection.check_alarms(plan.tokens, self.cancellation_check, phase="写入电压/限流后")

    def power_on_driver(self) -> None:
        self._power_group_on("driver", self.driver_power_plan)

    def power_on_sequence(self) -> None:
        self._power_group_on("dut", self.dut_power_plan)

    def _require_power_plan_ready(self) -> None:
        if isinstance(self.session, ManagedInstrumentSession):
            self.session.require_power_shutdown_allowed()

    def _power_group_on(
        self,
        group: str,
        plan: PowerGroupPlan,
        *,
        prepare: bool = True,
        check_cancelled: Callable[[], None] | None = None,
    ) -> None:
        if plan.is_empty:
            return
        self._require_power_plan_ready()
        check = check_cancelled if check_cancelled is not None else self.cancellation_check
        if prepare and self._prepare_power_group is not None:
            self._prepare_power_group(plan.tokens, check)
        if group not in self._powered_group_order:
            self._powered_group_order.append(group)
        self._active_power_groups[group] = plan.tokens
        self._possible_power_groups[group] = plan.tokens
        self.session.mark_powered(channels=plan.tokens)
        controller = self._controller(plan)
        powered = controller.power_on(check_cancelled=check)
        self._active_power_groups[group] = powered
        self._possible_power_groups[group] = powered
        self._confirmed_power_off_channels.difference_update(powered)
        self.session.mark_powered(channels=powered)

    # ------------------------------------------------------------------
    # 主功放统一供电时序（DUT + 适用的非空 Driver 计划）
    # ------------------------------------------------------------------
    def _main_amplifier_scope(self) -> tuple[str, ...]:
        """本次应受控的完整通道范围：有序 DUT 计划 + 非空 Driver 计划。"""
        return self._frozen_main_scope

    def main_amplifier_power_plan(self) -> tuple[str, ...]:
        return self._frozen_main_scope

    def power_state_snapshot(self) -> dict[str, object]:
        """Return distinct planned, successful, possible, unresolved and confirmed-off state."""
        return {
            "planned": self._frozen_main_scope,
            "successful_by_group": dict(self._active_power_groups),
            "possible_by_group": dict(self._possible_power_groups),
            "unresolved": tuple(getattr(self.session, "possible_power_channels", ())),
            "confirmed_off": tuple(
                token for token in self._frozen_main_scope
                if token in self._confirmed_power_off_channels
            ),
        }

    def power_on_main_amplifier(
        self, *, check_cancelled: Callable[[], None] | None = None
    ) -> tuple[str, ...]:
        """按 Spec 建立主功放完整供电：RF OFF 回读 -> 全量配置/保护 -> DUT 后 Driver。

        - 先发 RF OFF 并回读确认（端口提供 ``confirm_rf_off`` 时）。
        - 把原先按组临开前的保护准备移到首路 ON 前：对**全部**受控通道做写前
          OFF 检查、写后告警复查与 OVP/OCP 应用/复查，任一路失败则整次不上电。
        - 依两组各自顺序和间隔开启输出：DUT 全组成功后才开首个 Driver 通道；
          通道发令前检查取消。组间不加延时。
        - 本方法不等待稳定；一次性 2 秒可取消等待仍由调用方（服务/安全门）执行，
          保证与逐点 ``settle_delay_s`` 解耦。
        """
        check = check_cancelled if check_cancelled is not None else self.cancellation_check
        self._require_power_plan_ready()
        dut_plan = self.dut_power_plan
        driver_plan = self.driver_power_plan
        scope = self._main_amplifier_scope()
        self._main_amplifier_started = True
        # 1) RF OFF 并回读确认（先消除射频激励信号）。
        self.rf_output_off()
        self.confirm_rf_off()
        if not scope:
            return ()
        # 2) 全量配置与保护准备（写前 OFF 检查、写设定值、写后告警复查、OVP/OCP 应用与复查）
        self._configure_full_scope(scope, dut_plan, driver_plan, check)
        self._confirmed_power_off_channels.update(scope)
        # 3) 先 DUT 后 Driver：每组内部顺序、组内间隔、取消检查由控制器执行。
        self._power_group_on("dut", dut_plan, prepare=False, check_cancelled=check)
        self._power_group_on("driver", driver_plan, prepare=False, check_cancelled=check)
        return scope

    def _configure_full_scope(
        self,
        scope: tuple[str, ...],
        dut_plan: PowerGroupPlan,
        driver_plan: PowerGroupPlan,
        check: Callable[[], None] | None,
    ) -> None:
        protection = self._prepare_power_group
        if protection is not None:
            protection.check_before_writes(
                scope, check, phase="写入电压/限流前", clear_history=True
            )
        for plan in (dut_plan, driver_plan):
            for step in plan.channels:
                if step.voltage_v is not None:
                    self.power_supply.set_voltage_v(step.channel, step.voltage_v)
                if step.current_a is not None:
                    self.power_supply.set_current_limit_a(step.channel, step.current_a)
        if protection is not None:
            protection.check_alarms(scope, check, phase="写入电压/限流后")
            # 应用并复查 OVP/OCP 使能与阈值，全部在首路 ON 之前完成。
            protection(scope, check)

    def verify_main_amplifier_power(
        self, *, check_cancelled: Callable[[], None] | None = None
    ) -> None:
        """首次 RF 前按**完整应开范围**逐路核验实际输出、保护、告警与设定/实测值。

        与组级调用无关：即使整组未执行、漏路或单路 OFF，也会因范围比对或输出回读
        失败而拒绝放行，避免只核对“已登记开启”的通道漏掉整组未执行。复用
        ``power_supply.verify_active_bias``（生产即 ``PowerSupplyRecovery`` 的逐路
        偏置/保护判据）。核验能力缺失时拒绝放行（失败关闭）。
        """
        check = check_cancelled if check_cancelled is not None else self.cancellation_check
        if check is None:
            check = lambda: None
        scope = self._main_amplifier_scope()
        if not scope:
            return
        self._require_main_amplifier_execution_complete()
        verify = self.power_supply.verify_active_bias
        if not callable(verify):
            raise RuntimeError("电源核验能力不可用，禁止在主功放首路 RF 前放行")
        verify(scope, check_cancelled=check)

    def _require_main_amplifier_execution_complete(self) -> None:
        scope = self._main_amplifier_scope()
        # 先比对应开计划与实际执行记录：整组未执行/漏路时即便回读恰好显示 ON 也拒绝。
        executed = {
            channel
            for channels in self._active_power_groups.values()
            for channel in channels
        }
        missing = [token for token in scope if token not in executed]
        if missing:
            raise RuntimeError(
                "主功放供电未按计划执行，缺少通道: " + ", ".join(missing)
            )

    def power_off_main_amplifier(self, *, timeout_s: float = 10.0) -> None:
        """统一安全关断：RF OFF -> Driver 组内逆序 -> DUT 安全规则。

        一处失败继续尝试其余可安全关断的组，保留失败明细与待重试通道；未确认关闭
        的通道留在会话的“可能已上电”集合里，供下一次 ``close_all`` 重试。
        """
        errors: list = []
        try:
            self.rf_output_off(timeout_s=timeout_s)
            self.confirm_rf_off(timeout_s=timeout_s)
        except (DeviceCapabilityError, InstrumentSafetyError, OSError, RuntimeError, ValueError) as error:
            # RF 关闭失败仍继续处理电源；异常分类保留给清理记录。
            errors.append(FailureRecord("rf_output_off", error))
        for group in ("driver", "dut"):
            try:
                self._power_off_group(group, timeout_s=timeout_s)
            except (DeviceCapabilityError, InstrumentSafetyError, OSError, RuntimeError, ValueError) as error:
                # 一组失败不阻止尝试其余组。
                errors.append(FailureRecord(f"power_off_{group}", error))
        if errors:
            raise PowerControlError("主功放统一安全关断存在失败", errors)

    def power_off_driver(self) -> None:
        self._power_off_group("driver")

    def power_off_sequence(self) -> None:
        self._power_off_group("dut")

    def _power_off_group(self, group: str, *, timeout_s: float = 10.0) -> None:
        channels = self._possible_power_groups.get(group)
        if not channels:
            return
        # 关断交给会话执行：会话同时维护“可能已上电”的全局集合，失败的通道会
        # 留在集合里，供下一次清理重试，而不是只存在于这个适配器实例中。
        try:
            self.session.power_off(channels=channels, timeout_s=timeout_s)
        finally:
            remaining = set(self.session.possible_power_channels)
            unsettled = tuple(channel for channel in channels if channel in remaining)
            self._confirmed_power_off_channels.update(
                token for token in channels if token not in remaining
            )
            if unsettled:
                self._possible_power_groups[group] = unsettled
            else:
                self._possible_power_groups.pop(group, None)
        self._confirmed_power_off_channels.update(channels)
        self._possible_power_groups.pop(group, None)
        if group in self._powered_group_order:
            self._powered_group_order.remove(group)

    def close_all(self, *, close_rf: bool = False, timeout_s: float = 30.0):
        if self._session_cleaned:
            return []
        errors = []
        if close_rf:
            # A previous resource-close attempt may have failed after RF was
            # confirmed off. Let the managed session decide whether another OFF
            # write is still required; legacy injected sessions keep the old
            # explicit-shutdown behavior.
            requires_rf_shutdown = (
                self.session.requires_rf_shutdown_on_close()
                if isinstance(self.session, ManagedInstrumentSession)
                else True
            )
            if requires_rf_shutdown:
                try:
                    self.session.set_rf_enabled(False, timeout_s=timeout_s)
                except Exception as error:
                    errors.append(error)
        # 会话按全局上电顺序的逆序关闭所有“可能已上电”的通道（先驱放、后 DUT，
        # 组内再逆序）；不在这里重复遍历电源组，避免一次 close_all 里对同一通道
        # 发起两轮关断。会话关闭失败时保留通道记录，下一次 close_all 会重试。
        try:
            self.session.close(emergency=True, timeout_s=timeout_s)
        except Exception as error:
            errors.append(error)
        else:
            self._session_cleaned = True
            self._active_power_groups.clear()
            self._powered_group_order.clear()
        return errors

    def safe_shutdown(self):
        """Compatibility name for GUI callers during the migration."""
        return self.close_all(close_rf=True)


def _message_with_notes(message: str, notes: Iterable[str]) -> str:
    notes = tuple(notes)
    return "\n".join((message, *notes)) if notes else message


def _checked_plan(label: str, plan: PowerGroupPlan | None) -> PowerGroupPlan:
    if plan is None:
        return PowerGroupPlan()
    if not isinstance(plan, PowerGroupPlan):
        raise ValueError(
            f"{label} 上电计划必须是 PowerGroupPlan，收到 {type(plan).__name__}"
        )
    return plan
