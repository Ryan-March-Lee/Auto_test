# -*- coding: utf-8 -*-
"""主功放供电时序（生产适配器 + 控制器 + 会话）离线验收。

用生产 :class:`PortMeasurementAdapter` 驱动可注入回读/故障的离线仪器，验证：
- 全部配置/保护检查在首路 ON 前、每路恰开一次、DUT 全组先于 Driver、组间无额外等待；
- 首路 RF 前按完整应开范围逐路核验（整组漏开即使回读 ON 也拒绝）；
- 关断顺序 RF OFF -> Driver 逆序 -> DUT 安全规则；
- 准备失败零 ON、DUT 失败零 Driver ON、取消后无后续 ON；
- 三入口（普通启动/安全门/统一关断）共用同一供电流程。

仪器为纯离线替身，不连接任何实机。
"""
import unittest
import json

from instrument.measurement_adapter import PortMeasurementAdapter
from instrument.power_control import PowerChannelStep, PowerGroupPlan
from instrument.session import ManagedInstrumentSession
from instrument.simulation import (
    CommandRecorder,
    SimulatedSignalGenerator,
    SimulatedSpectrumAnalyzer,
)
from application.resume.safety_gate import ResumeSafetyGate

# Spec 典型场景五路：DUT 电源1/CH2->电源1/CH1->电源2/CH1，Driver 电源2/CH3->电源2/CH2
DUT_TOKENS = ["PS1/CH2", "PS1/CH1", "PS2/CH1"]
DRIVER_TOKENS = ["PS2/CH3", "PS2/CH2"]


class _EventSignalGenerator(SimulatedSignalGenerator):
    """把 RF 动作并入统一时间线，便于核对“先 RF OFF 再上电”。"""

    def __init__(self, events, recorder=None):
        super().__init__(recorder or CommandRecorder())
        self._events = events

    def set_rf_enabled(self, enabled, *, timeout_s=5.0):
        self._events.append(("rf_on" if enabled else "rf_off",))
        return super().set_rf_enabled(enabled, timeout_s=timeout_s)

    def read_rf_enabled(self, *, timeout_s=5.0):
        self._events.append(("read_rf",))
        return super().read_rf_enabled(timeout_s=timeout_s)


class _FakePowerSupply:
    """记录逐通道动作并可注入 ON 失败、回读缺失；供适配器/控制器/会话使用。"""

    def __init__(self, events):
        self.events = events
        self.connected = False
        self.voltages = {}
        self.currents = {}
        self.outputs = {}
        self.fail_on = set()
        self.force_missing = set()
        self.verify_calls = []

    def connect(self, *, timeout_s=10.0):
        self.connected = True

    def close(self, *, timeout_s=5.0):
        self.connected = False

    def set_voltage_v(self, channel, voltage_v, *, timeout_s=5.0):
        self.events.append(("set_voltage", channel, float(voltage_v)))
        self.voltages[channel] = float(voltage_v)

    def set_current_limit_a(self, channel, current_a, *, timeout_s=5.0):
        self.events.append(("set_current", channel, float(current_a)))
        self.currents[channel] = float(current_a)

    def set_output_enabled(self, channel, enabled, *, timeout_s=5.0):
        self.events.append(("output_on" if enabled else "output_off", channel))
        if enabled and channel in self.fail_on:
            raise RuntimeError(f"simulated output_on failure: {channel}")
        self.outputs[channel] = bool(enabled)

    def read_output_enabled(self, channel, *, timeout_s=5.0):
        return bool(self.outputs.get(channel, False))

    def read_voltage_v(self, channel, *, timeout_s=5.0):
        return float(self.voltages.get(channel, 0.0)) if self.outputs.get(channel) else 0.0

    def read_current_a(self, channel, *, timeout_s=5.0):
        return float(self.currents.get(channel, 0.0))

    def verify_active_bias(self, active_channels, *, check_cancelled=None):
        self.verify_calls.append(tuple(active_channels))
        for channel in active_channels:
            if check_cancelled is not None:
                check_cancelled()
            self.events.append(("verify", channel))
            if channel in self.force_missing or not self.outputs.get(channel, False):
                raise RuntimeError(f"供电核验失败：{channel} 输出未开启")


class _FakeProtection:
    """记录写前/写后/应用保护检查，可注入写前失败。"""

    def __init__(self, events, *, fail_before=False):
        self.events = events
        self.fail_before = fail_before
        self.before_tokens = None

    def check_before_writes(self, tokens, check_cancelled, *, phase, clear_history=False):
        self.events.append(("protect_before", tuple(tokens), bool(clear_history)))
        self.before_tokens = tuple(tokens)
        if self.fail_before:
            raise RuntimeError("写前保护检查失败")

    def check_alarms(self, tokens, check_cancelled, *, phase):
        self.events.append(("protect_alarm", tuple(tokens)))

    def __call__(self, tokens, check_cancelled):
        self.events.append(("protect_apply", tuple(tokens)))


def _plans():
    dut = PowerGroupPlan(
        channels=tuple(PowerChannelStep(token, 28.0, 2.0) for token in DUT_TOKENS),
        inter_channel_delay_s=0.5,
    )
    driver = PowerGroupPlan(
        channels=tuple(PowerChannelStep(token, 5.0, 0.5) for token in DRIVER_TOKENS),
        inter_channel_delay_s=0.5,
    )
    return dut, driver


def _build(*, fail_on=(), fail_before=False):
    events = []
    dut, driver = _plans()
    supply = _FakePowerSupply(events)
    supply.fail_on = set(fail_on)
    session = ManagedInstrumentSession(
        _EventSignalGenerator(events),
        SimulatedSpectrumAnalyzer(recorder=CommandRecorder()),
        supply,
    )
    session.validate(); session.connect(); session.prepare()
    protection = _FakeProtection(events, fail_before=fail_before)
    adapter = PortMeasurementAdapter(
        session,
        dut_power_plan=dut,
        driver_power_plan=driver,
        prepare_power_group=protection,
        sleep_fn=lambda seconds: events.append(("sleep", seconds)),
    )
    return adapter, supply, protection, events


def _on_order(events):
    return [value for action, *rest in
            ((e[0], *e[1:]) for e in events) if action == "output_on"
            for value in ([rest[0]] if rest else [])]


class MainAmplifierPowerSequenceTests(unittest.TestCase):
    def test_all_config_before_first_on_and_dut_before_driver(self):
        adapter, supply, protection, events = _build()
        adapter.power_on_main_amplifier()

        on = [e[1] for e in events if e[0] == "output_on"]
        # 每路恰开一次，顺序先 DUT 全组再 Driver 全组
        self.assertEqual(on, DUT_TOKENS + DRIVER_TOKENS)
        self.assertEqual(on.count(DUT_TOKENS[0]), 1)
        # 完整范围写前检查 + 写后告警 + 应用保护都发生在首个 ON 之前
        first_on = next(i for i, e in enumerate(events) if e[0] == "output_on")
        self.assertEqual(events[0][0], "rf_off")
        before_idx = [i for i, e in enumerate(events) if e[0] in
                      ("protect_before", "protect_alarm", "protect_apply",
                       "set_voltage", "set_current")]
        self.assertTrue(before_idx, "应有配置动作")
        self.assertLess(max(before_idx), first_on, "全部配置/保护必须在首路 ON 前")
        # 写前检查覆盖全部受控通道
        self.assertEqual(protection.before_tokens, tuple(DUT_TOKENS + DRIVER_TOKENS))
        # 组内间隔保留、组间无额外等待：DUT 内两次 0.5s，Driver 内一次 0.5s
        self.assertEqual([e[1] for e in events if e[0] == "sleep"], [0.5, 0.5, 0.5])

    def test_rf_off_confirmed_before_first_on(self):
        adapter, supply, protection, events = _build()
        adapter.power_on_main_amplifier()
        first_on = next(i for i, e in enumerate(events) if e[0] == "output_on")
        self.assertIn(("rf_off",), events[:first_on])
        self.assertIn(("read_rf",), events[:first_on])

    def test_verify_covers_full_scope(self):
        adapter, supply, protection, events = _build()
        adapter.power_on_main_amplifier()
        adapter.verify_main_amplifier_power()
        self.assertEqual(supply.verify_calls, [tuple(DUT_TOKENS + DRIVER_TOKENS)])

    def test_missing_group_is_rejected_even_if_readback_on(self):
        adapter, supply, protection, events = _build()
        # 只执行 DUT 组，模拟 Driver 整组未执行
        adapter.setup_dut_power()
        adapter.power_on_sequence()
        with self.assertRaises(RuntimeError) as raised:
            adapter.verify_main_amplifier_power()
        self.assertIn("缺少通道", str(raised.exception))

    def test_prepare_failure_blocks_all_outputs(self):
        adapter, supply, protection, events = _build(fail_before=True)
        with self.assertRaises(RuntimeError):
            adapter.power_on_main_amplifier()
        self.assertNotIn("output_on", [e[0] for e in events])

    def test_dut_failure_blocks_driver_output(self):
        adapter, supply, protection, events = _build(fail_on={DUT_TOKENS[1]})
        with self.assertRaises(Exception):
            adapter.power_on_main_amplifier()
        driver_on = [e[1] for e in events if e[0] == "output_on" and e[1] in DRIVER_TOKENS]
        self.assertEqual(driver_on, [], "DUT 失败不得开启任何 Driver 通道")

    def test_power_off_order_is_rf_then_driver_reverse_then_dut(self):
        adapter, supply, protection, events = _build()
        adapter.power_on_main_amplifier()
        events.clear()
        adapter.power_off_main_amplifier()
        action = [e for e in events if e[0] in ("rf_off", "output_off")]
        self.assertEqual(action[0][0], "rf_off")
        off = [e[1] for e in action if e[0] == "output_off"]
        # Driver 逆序整组先关，再 DUT 逆序整组
        self.assertEqual(off, list(reversed(DRIVER_TOKENS)) + list(reversed(DUT_TOKENS)))

    def test_cancel_before_first_channel_leaves_no_output(self):
        adapter, supply, protection, events = _build()

        def _cancel():
            raise RuntimeError("user stop")

        with self.assertRaises(RuntimeError):
            adapter.power_on_main_amplifier(check_cancelled=_cancel)
        self.assertNotIn("output_on", [e[0] for e in events])

    def test_single_channel_off_is_rejected(self):
        adapter, supply, protection, events = _build()
        adapter.power_on_main_amplifier()
        supply.outputs[DUT_TOKENS[0]] = False  # 单路 OFF
        with self.assertRaises(RuntimeError):
            adapter.verify_main_amplifier_power()

    def test_rf_off_unconfirmed_blocks_all_outputs(self):
        events = []
        dut, driver = _plans()
        supply = _FakePowerSupply(events)

        class _StuckRfGen(SimulatedSignalGenerator):
            def read_rf_enabled(self, *, timeout_s=5.0):
                return True  # RF 无法确认关闭

        session = ManagedInstrumentSession(
            _StuckRfGen(CommandRecorder()),
            SimulatedSpectrumAnalyzer(recorder=CommandRecorder()),
            supply,
        )
        session.validate(); session.connect(); session.prepare()
        adapter = PortMeasurementAdapter(
            session,
            dut_power_plan=dut,
            driver_power_plan=driver,
            prepare_power_group=_FakeProtection(events),
        )
        with self.assertRaises(RuntimeError):
            adapter.power_on_main_amplifier()
        self.assertNotIn("output_on", [e[0] for e in events])

    def test_shutdown_group_failure_still_processes_other_group(self):
        adapter, supply, protection, events = _build()
        adapter.power_on_main_amplifier()
        original = supply.set_output_enabled

        def _fail_driver_off(channel, enabled, *, timeout_s=5.0):
            if not enabled and channel in DRIVER_TOKENS:
                events.append(("output_off", channel))
                raise RuntimeError(f"off fail {channel}")
            return original(channel, enabled, timeout_s=timeout_s)

        supply.set_output_enabled = _fail_driver_off
        events.clear()
        with self.assertRaises(Exception):
            adapter.power_off_main_amplifier()
        dut_off = [e[1] for e in events if e[0] == "output_off" and e[1] in DUT_TOKENS]
        self.assertTrue(dut_off, "Driver 关断失败后仍应处理 DUT 安全关断")


class GateMainAmplifierPowerTests(unittest.TestCase):
    def test_gate_uses_unified_flow_dut_before_driver(self):
        adapter, supply, protection, events = _build()
        self.assertTrue(ResumeSafetyGate._uses_main_amplifier_power(adapter, "amplifier"))
        ResumeSafetyGate._execute_power_on(
            None, adapter, "amplifier", driver_enabled=True, check_cancelled=lambda: None
        )
        on = [e[1] for e in events if e[0] == "output_on"]
        self.assertEqual(on, DUT_TOKENS + DRIVER_TOKENS)

    def test_gate_startup_cleanup_uses_rf_driver_dut_order(self):
        adapter, supply, protection, events = _build()
        adapter.power_on_main_amplifier()

        class _Session:
            @property
            def instrument(self):
                return adapter

            def cleanup(self, *, power_cleanup=None, release_resources=True):
                if power_cleanup is not None:
                    power_cleanup()
                return object()

        events.clear()
        ResumeSafetyGate._safe_startup_cleanup(None, _Session(), "amplifier", driver_enabled=True)
        action = [e for e in events if e[0] in ("rf_off", "output_off")]
        self.assertEqual(action[0][0], "rf_off")
        off = [e[1] for e in action if e[0] == "output_off"]
        self.assertEqual(off, list(reversed(DRIVER_TOKENS)) + list(reversed(DUT_TOKENS)))

    def test_missing_unified_port_fails_closed_without_power_actions(self):
        from application.resume.safety_gate import ResumeStartupFailureError
        events = []

        class _Minimal:
            def setup_driver_amplifier_power(self): events.append("setup_driver")
            def power_on_driver(self): events.append("power_on_driver")
            def setup_dut_power(self): events.append("setup_dut")
            def power_on_sequence(self): events.append("power_on_sequence")
            def rf_output_off(self): events.append("rf_off")

        with self.assertRaises(ResumeStartupFailureError):
            ResumeSafetyGate._execute_power_on(None, _Minimal(), "amplifier", driver_enabled=True)
        self.assertEqual(events, [])


class ServiceDispatchTests(unittest.TestCase):
    """服务层只接受统一主功放供电端口。"""

    def test_service_prefers_unified_power_and_verify(self):
        from types import SimpleNamespace
        from application.measurements.amplifier_service import AmplifierMeasurementService

        adapter, supply, protection, events = _build()

        class _Self:
            def __init__(self, inst):
                self.inst_ctrl = inst
                self.inputs = SimpleNamespace(driver_enabled=True)
                self._power_ready_handoff = None

            def _check_cancelled(self):
                return None

        fake = _Self(adapter)
        AmplifierMeasurementService._start_main_amplifier_power(fake)
        on = [e[1] for e in events if e[0] == "output_on"]
        self.assertEqual(on, DUT_TOKENS + DRIVER_TOKENS)
        AmplifierMeasurementService._verify_main_amplifier_power(fake)
        self.assertEqual(supply.verify_calls, [tuple(DUT_TOKENS + DRIVER_TOKENS)])

    def test_service_consumes_ready_handoff_without_restarting_power(self):
        from types import SimpleNamespace
        from application.measurements.amplifier_service import AmplifierMeasurementService
        from application.ports.measurement_instrument import MainAmplifierPowerHandoff

        adapter, _supply, _protection, events = _build()

        class _Self:
            inst_ctrl = adapter
            inputs = SimpleNamespace(driver_enabled=True)
            run_id = "run"
            _stage_task_id = "run:amplifier"
            _power_ready_handoff = MainAmplifierPowerHandoff(
                adapter, "run:amplifier", adapter.main_amplifier_power_plan()
            )

            def _check_cancelled(self):
                return None

        fake = _Self()
        self.assertTrue(AmplifierMeasurementService._start_main_amplifier_power(fake))
        self.assertTrue(fake._power_ready_handoff.consumed)
        self.assertFalse(any(event[0] == "output_on" for event in events))

    def test_service_rejects_legacy_port_without_powering(self):
        from types import SimpleNamespace
        from application.measurements.amplifier_service import AmplifierMeasurementService
        from application.errors import MeasurementError

        events = []

        class _Minimal:
            def setup_driver_amplifier_power(self): events.append("setup_driver")
            def power_on_driver(self): events.append("power_on_driver")
            def setup_dut_power(self): events.append("setup_dut")
            def power_on_sequence(self): events.append("power_on_sequence")

        class _Self:
            inst_ctrl = _Minimal()
            inputs = SimpleNamespace(driver_enabled=True)

            def _check_cancelled(self):
                return None

        with self.assertRaises(MeasurementError):
            AmplifierMeasurementService._start_main_amplifier_power(_Self())
        self.assertEqual(events, [])


class HandoffContractTests(unittest.TestCase):
    def test_handoff_is_bound_single_use_and_invalidatable(self):
        from application.ports.measurement_instrument import MainAmplifierPowerHandoff
        session = object()
        channels = tuple(DUT_TOKENS)
        handoff = MainAmplifierPowerHandoff(session, "run:amplifier", channels)
        handoff.consume(session=session, stage_task_id="run:amplifier", channels=channels)
        for args in (
            (session, "run:amplifier", channels),
        ):
            with self.assertRaises(RuntimeError):
                handoff.consume(session=args[0], stage_task_id=args[1], channels=args[2])
        invalid = MainAmplifierPowerHandoff(session, "run:amplifier", channels)
        invalid.invalidate()
        with self.assertRaises(RuntimeError):
            invalid.consume(session=session, stage_task_id="run:amplifier", channels=channels)
        for wrong_session, wrong_stage, wrong_channels in (
            (object(), "run:amplifier", channels),
            (session, "other:amplifier", channels),
            (session, "run:amplifier", tuple(DRIVER_TOKENS)),
        ):
            mismatch = MainAmplifierPowerHandoff(session, "run:amplifier", channels)
            with self.assertRaises(RuntimeError):
                mismatch.consume(session=wrong_session, stage_task_id=wrong_stage, channels=wrong_channels)


class EmptyDriverScopeTests(unittest.TestCase):
    def test_empty_driver_plan_powers_only_dut(self):
        events = []
        dut = PowerGroupPlan(
            channels=tuple(PowerChannelStep(t, 28.0, 2.0) for t in DUT_TOKENS),
        )
        supply = _FakePowerSupply(events)
        session = ManagedInstrumentSession(
            _EventSignalGenerator(events),
            SimulatedSpectrumAnalyzer(recorder=CommandRecorder()),
            supply,
        )
        session.validate(); session.connect(); session.prepare()
        adapter = PortMeasurementAdapter(
            session,
            dut_power_plan=dut,
            driver_power_plan=PowerGroupPlan(),
            prepare_power_group=_FakeProtection(events),
            sleep_fn=lambda seconds: None,
        )
        adapter.power_on_main_amplifier()
        adapter.verify_main_amplifier_power()
        on = [e[1] for e in events if e[0] == "output_on"]
        self.assertEqual(on, DUT_TOKENS)
        self.assertEqual(supply.verify_calls, [tuple(DUT_TOKENS)])


class ThreeSupplyProductionTests(unittest.TestCase):
    """三台电源 CH1/CH2 的生产装配边界（同台、跨电源同号通道）。"""

    def test_three_supply_ch1_ch2_scope_and_order(self):
        dut_tokens = ["S1/CH1", "S2/CH2", "S3/CH1"]
        driver_tokens = ["S3/CH2", "S2/CH1"]
        events = []
        supply = _FakePowerSupply(events)
        session = ManagedInstrumentSession(
            _EventSignalGenerator(events),
            SimulatedSpectrumAnalyzer(recorder=CommandRecorder()),
            supply,
        )
        session.validate(); session.connect(); session.prepare()
        adapter = PortMeasurementAdapter(
            session,
            dut_power_plan=PowerGroupPlan(
                channels=tuple(PowerChannelStep(t, 10.0, 1.0) for t in dut_tokens)
            ),
            driver_power_plan=PowerGroupPlan(
                channels=tuple(PowerChannelStep(t, 5.0, 0.5) for t in driver_tokens)
            ),
            prepare_power_group=_FakeProtection(events),
            sleep_fn=lambda seconds: None,
        )
        adapter.power_on_main_amplifier()
        adapter.verify_main_amplifier_power()
        on = [e[1] for e in events if e[0] == "output_on"]
        self.assertEqual(on, dut_tokens + driver_tokens)
        self.assertEqual(supply.verify_calls, [tuple(dut_tokens + driver_tokens)])
        print("AMP_SEQUENCE_TRACE three_supply_ch12 " + json.dumps({
            "before": {"outputs": {}},
            "events": events,
            "after": {"outputs": supply.outputs, "verify_calls": supply.verify_calls},
        }, ensure_ascii=False, default=list))


if __name__ == "__main__":
    unittest.main()
