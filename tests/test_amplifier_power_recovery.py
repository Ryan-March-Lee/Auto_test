"""离线验证断线重扫、停止优先与漏极关断联锁。"""

import unittest
from dataclasses import replace

from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.dto.measurement_events import RealtimeDataEvent, RecoveryProgressEvent
from application.errors import (
    CleanupError, DeviceCapabilityError, DeviceConnectionError, MeasurementError,
    PowerCommunicationError, SpectrumAnalyzerCommunicationError,
)
from application.measurements import AmplifierMeasurementUseCase
from instrument.measurement_adapter import PortMeasurementAdapter
from instrument.power_control import DrainShutdownPolicy, PowerGroupPlan
from instrument.session import ManagedInstrumentSession
from instrument.simulation import SimulatedSignalGenerator, SimulatedSpectrumAnalyzer
from tests.test_amplifier_use_case import _Instrument, _request


DRAIN = "drain/CH2"
BIAS = "gate/CH1"
BIAS_2 = "gate/CH2"


class _PowerSupply:
    def __init__(self):
        self.attempts = []
        self.states = {DRAIN: True, BIAS: True}
        self.disconnected = True
        self.apply_on_failure = False
        self.failed_off_write = False
        self.drain_voltage = 0.0
        self.voltage_reads = 0
        self.stuck_output = False

    def connect(self, **kwargs):
        pass

    def close(self, **kwargs):
        pass

    def set_output_enabled(self, channel, enabled, **kwargs):
        self.attempts.append((channel, enabled))
        if channel == DRAIN and self.disconnected:
            self.failed_off_write = True
            if self.apply_on_failure:
                self.states[channel] = enabled
            raise PowerCommunicationError(DRAIN, TimeoutError("断线"))
        if channel != DRAIN or not self.stuck_output:
            self.states[channel] = enabled

    def read_output_enabled(self, channel, **kwargs):
        if channel == DRAIN and self.disconnected and self.failed_off_write:
            raise PowerCommunicationError(DRAIN, TimeoutError("断线"))
        return self.states[channel]

    def read_voltage_v(self, channel, **kwargs):
        self.voltage_reads += 1
        return self.drain_voltage


class InterlockTests(unittest.TestCase):
    def make_port(self, supply, *, threshold=0.5, channels=(BIAS, DRAIN), delays=None, sleeper=lambda _: None):
        policy = DrainShutdownPolicy((DRAIN,), frozenset(channels) - {DRAIN}, threshold, delays or {})
        session = ManagedInstrumentSession(
            SimulatedSignalGenerator(), SimulatedSpectrumAnalyzer(), supply,
            shutdown_policy=policy, halt_power_off_on_failure=True, sleep_fn=sleeper,
        )
        session.validate()
        session.connect()
        session.prepare()
        session.mark_powered(channels=channels)
        return PortMeasurementAdapter(
            session, dut_power_plan=PowerGroupPlan.from_channels(channels), sleep_fn=sleeper,
        )

    def test_failed_drain_off_blocks_bias_in_emergency_and_in_later_close(self):
        for applied in (False, True):
            with self.subTest(applied=applied):
                supply = _PowerSupply()
                supply.apply_on_failure = applied
                port = self.make_port(supply, threshold=None)
                self.assertTrue(port.emergency_power_off_all())
                self.assertTrue(port.close_all(close_rf=True))
                expected = [(DRAIN, False)]
                self.assertEqual(supply.attempts, expected)
                self.assertTrue(supply.states[BIAS])
                supply.disconnected = False
                self.assertEqual(port.close_all(close_rf=True), [])
                self.assertEqual(
                    supply.attempts,
                    expected + ([] if applied else [(DRAIN, False)]) + [(BIAS, False)],
                )

    def test_residual_voltage_blocks_bias_even_after_off(self):
        supply = _PowerSupply()
        supply.disconnected = False
        supply.drain_voltage = 0.8
        port = self.make_port(supply)
        self.assertTrue(port.close_all(close_rf=True))
        self.assertEqual(supply.attempts, [(DRAIN, False)])
        self.assertTrue(supply.states[BIAS])

    def test_manual_hold_blocks_close_without_sending_any_bias_commands(self):
        supply = _PowerSupply()
        port = self.make_port(supply)
        port.hold_power_shutdown("现场核验", supply_id="drain")
        self.assertTrue(port.close_all(close_rf=True))
        self.assertTrue(port.session.signal_generator.connected)
        self.assertEqual(supply.attempts, [])

    def test_no_threshold_allows_dut_and_waits_between_shutdown_actions(self):
        supply = _PowerSupply()
        supply.disconnected = False
        waits = []
        port = self.make_port(
            supply, threshold=None, channels=(BIAS, BIAS_2, DRAIN),
            delays={DRAIN: 2, BIAS_2: 3, BIAS: 4},
            sleeper=lambda seconds: waits.append((seconds, supply.attempts[-1])),
        )
        port.setup_dut_power()
        port.power_on_sequence()
        self.assertEqual(supply.attempts, [(BIAS, True), (BIAS_2, True), (DRAIN, True)])
        port.power_off_sequence()
        self.assertEqual(supply.attempts[-3:], [(DRAIN, False), (BIAS_2, False), (BIAS, False)])
        self.assertEqual(waits, [(2, (DRAIN, False)), (3, (BIAS_2, False))])
        self.assertEqual(supply.voltage_reads, 0)

    def test_no_threshold_still_requires_off_readback(self):
        supply = _PowerSupply()
        supply.disconnected = False
        supply.stuck_output = True
        port = self.make_port(supply, threshold=None)
        self.assertTrue(port.close_all(close_rf=True))
        self.assertEqual(supply.attempts, [(DRAIN, False)])
        self.assertTrue(supply.states[BIAS])

    def test_loss_of_readback_during_delay_blocks_bias_shutdown(self):
        supply = _PowerSupply()
        supply.disconnected = False

        def drop_link(seconds):
            self.assertEqual(seconds, 2)
            supply.disconnected = True
            supply.failed_off_write = True

        port = self.make_port(supply, threshold=None, delays={DRAIN: 2}, sleeper=drop_link)
        self.assertTrue(port.close_all(close_rf=True))
        self.assertEqual(supply.attempts, [(DRAIN, False)])
        self.assertTrue(supply.states[BIAS])


class _InterruptedSweep(_Instrument):
    def __init__(self, stop=None):
        super().__init__()
        self.actions = []
        self.rf = False
        self.stop = stop
        self.failed = False
        self.recovery_attempts = 0
        self.recovery_failures = 0
        self.recovery_error = DeviceConnectionError("电源暂不可达")

    def main_amplifier_power_plan(self):
        return ("gate/CH1", "drain/CH2")

    def power_on_main_amplifier(self, *, check_cancelled=None):
        if check_cancelled is not None:
            check_cancelled()
        self.actions.append("power_on")

    def verify_main_amplifier_power(self, *, check_cancelled=None):
        if check_cancelled is not None:
            check_cancelled()

    def power_off_main_amplifier(self, *, timeout_s=10.0):
        self.power_off_sequence()

    def rf_output_on(self):
        self.rf = True
        self.actions.append("rf_on")

    def rf_output_off(self):
        self.rf = False
        self.actions.append("rf_off")

    def confirm_rf_off(self):
        assert not self.rf

    def read_voltage(self, name, channel):
        if not self.failed:
            self.failed = True
            raise PowerCommunicationError(f"{name}/{channel}", TimeoutError("断线"))
        return super().read_voltage(name, channel)

    def recover_power_supply(self, supply_id, *, report, check_cancelled, verify_bias):
        assert not self.rf
        self.actions.append((supply_id, verify_bias))
        self.recovery_attempts += 1
        report("scanning", "测试扫描", 1, 2)
        if self.recovery_attempts <= self.recovery_failures:
            raise self.recovery_error
        if self.stop is not None:
            self.stop.request_stop()
        check_cancelled()

    def power_off_sequence(self):
        self.actions.append("power_off")

    def hold_power_shutdown(self, reason, *, supply_id):
        self.actions.append(("hold", supply_id))


class _Sink:
    def __init__(self):
        self.events = []

    def publish(self, event):
        self.events.append(event)


class _InterruptedSpectrum(_InterruptedSweep):
    def __init__(self):
        super().__init__()
        self.failed = True  # 不从普通直流采样注入故障。
        self.sweeps = 0
        self.spectrum_attempts = 0
        self.bias_error = None
        self.reopen_error = None
        self.reopen_failures = None
        self.rf_confirm_error = None
        self.fail_every_sweep = False
        self.disconnect_before_rf = False

    def power_on_sequence(self):
        self.actions.append("power_on")

    def set_span(self, span):
        if self.disconnect_before_rf:
            self.disconnect_before_rf = False
            raise SpectrumAnalyzerCommunicationError("频谱仪：FREQ:SPAN")

    def confirm_rf_off(self):
        super().confirm_rf_off()
        self.actions.append("confirm_rf_off")
        if self.rf_confirm_error:
            raise self.rf_confirm_error

    def measure_power_with_average(self):
        self.sweeps += 1
        if (self.sweeps == 1 and not self.spectrum_attempts) or self.fail_every_sweep:
            raise SpectrumAnalyzerCommunicationError("频谱仪：SCPI 通信失败: INIT:CONT?")
        return super().measure_power_with_average()

    def recover_spectrum_analyzer(self, *, check_cancelled):
        assert self.actions[-1] == "confirm_rf_off" and not self.rf
        self.spectrum_attempts += 1
        self.actions.append("recover_spectrum")
        if self.reopen_error and (
            self.reopen_failures is None or self.spectrum_attempts <= self.reopen_failures
        ):
            raise self.reopen_error
        if self.stop:
            self.stop.request_stop()
        check_cancelled()

    def verify_active_bias(self, *, check_cancelled):
        assert not self.rf
        check_cancelled()
        self.actions.append("verify_bias")
        if self.bias_error:
            raise self.bias_error


class SpectrumSweepRecoveryTests(unittest.TestCase):
    def run_sweep(self, instrument, *, token=None, sleep_fn=lambda _: None):
        self.sink = _Sink()
        request = replace(_request(instrument, token=token), event_sink=self.sink)
        return AmplifierMeasurementUseCase(request, sleep_fn=sleep_fn).measure_all_frequencies()

    def test_spectrum_reconnect_and_verify_bias_before_retry_without_power_cycling(self):
        instrument = _InterruptedSpectrum()
        self.run_sweep(instrument)
        relevant = {"rf_on", "confirm_rf_off", "recover_spectrum", "verify_bias", "power_on", "power_off"}
        self.assertEqual([action for action in instrument.actions if action in relevant], [
            "power_on", "rf_on", "confirm_rf_off", "recover_spectrum", "verify_bias", "rf_on", "power_off",
        ])
        self.assertEqual(sum(isinstance(event, RealtimeDataEvent) for event in self.sink.events), 1)
        self.assertEqual(
            [(event.device_kind, event.phase) for event in self.sink.events if isinstance(event, RecoveryProgressEvent)],
            [("spectrum_analyzer", phase) for phase in ("reconnecting", "verifying", "recovered")],
        )

    def test_local_rf_cleanup_failure_survives_successful_recovery(self):
        class RfCleanupFault(_InterruptedSpectrum):
            rf_off_attempts = 0

            def rf_output_off(self):
                super().rf_output_off()
                self.rf_off_attempts += 1
                if self.rf_off_attempts == 1:
                    raise RuntimeError("local rf close failed")

        instrument = RfCleanupFault()
        use_case = AmplifierMeasurementUseCase(_request(instrument), sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()
        facts = use_case._cleanup_facts()
        self.assertEqual(facts.state.value, "failed")
        self.assertIn("local rf close failed", facts.errors)
        self.assertEqual(instrument.rf_off_attempts, 3)

    def test_local_rf_cleanup_failure_survives_transient_reconnect_failure(self):
        class RfCleanupFault(_InterruptedSpectrum):
            rf_off_attempts = 0

            def rf_output_off(self):
                super().rf_output_off()
                self.rf_off_attempts += 1
                if self.rf_off_attempts == 1:
                    raise RuntimeError("local rf close failed")

        instrument = RfCleanupFault()
        instrument.reopen_error = DeviceConnectionError("reopen failed")
        instrument.reopen_failures = 1
        use_case = AmplifierMeasurementUseCase(_request(instrument), sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()
        self.assertIn("local rf close failed", use_case._cleanup_facts().errors)
        self.assertEqual(instrument.spectrum_attempts, 2)

    def test_recovery_cleanup_transfer_covers_non_runtime_recovery_exceptions(self):
        class RecoveryFault(BaseException):
            pass

        class RfCleanupFault(_InterruptedSpectrum):
            rf_off_attempts = 0
            confirm_attempts = 0

            def rf_output_off(self):
                super().rf_output_off()
                self.rf_off_attempts += 1
                if self.rf_off_attempts == 1:
                    raise RuntimeError("local rf close failed")

            def confirm_rf_off(self):
                self.confirm_attempts += 1
                if self.confirm_attempts == 1:
                    raise recovery_error
                super().confirm_rf_off()

        instrument = RfCleanupFault()
        recovery_error = RecoveryFault("recovery failed")
        instrument.rf_confirm_error = recovery_error
        use_case = AmplifierMeasurementUseCase(_request(instrument), sleep_fn=lambda _: None)
        with self.assertRaises(RecoveryFault) as raised:
            use_case.measure_all_frequencies()
        self.assertIs(raised.exception, recovery_error)
        self.assertEqual(
            [(action, str(error)) for action, error in raised.exception.cleanup_failures],
            [("扫频后的 RF 关闭", "local rf close failed")],
        )
        self.assertIn(
            "local rf close failed",
            use_case._cleanup_facts(raised.exception).errors,
        )

    def test_power_drop_detected_during_spectrum_recovery_must_also_be_recovered(self):
        instrument = _InterruptedSpectrum()
        instrument.bias_error = PowerCommunicationError(DRAIN, ConnectionResetError("断线"))
        self.run_sweep(instrument)
        self.assertIn(("drain", True), instrument.actions)
        relevant = {"rf_on", "verify_bias", ("drain", True)}
        self.assertEqual([action for action in instrument.actions if action in relevant], [
            "rf_on", "verify_bias", ("drain", True), "rf_on",
        ])

    def test_failures_do_not_reenable_rf(self):
        for field, error, attempts in (
            ("rf_confirm_error", RuntimeError("RF 关断未确认"), 0),
            ("reopen_error", DeviceConnectionError("断线"), 1),
            ("bias_error", DeviceCapabilityError("保护状态不符"), 1),
        ):
            with self.subTest(field=field):
                token = CancellationToken()
                instrument = _InterruptedSpectrum()
                setattr(instrument, field, error)
                expected = MeasurementError if isinstance(error, DeviceCapabilityError) else MeasurementCancelled
                def stop_on_retry(_):
                    if any(
                        isinstance(event, RecoveryProgressEvent) and event.attempt > 0
                        for event in self.sink.events
                    ):
                        token.request_stop()

                with self.assertRaises(expected):
                    self.run_sweep(instrument, token=token, sleep_fn=stop_on_retry)
                self.assertEqual(instrument.actions.count("rf_on"), 1)
                self.assertEqual(instrument.actions.count("power_off"), 1)
                self.assertEqual(instrument.spectrum_attempts, attempts)

    def test_stop_during_reconnect_prevents_bias_verification_and_rf_resume(self):
        token = CancellationToken()
        instrument = _InterruptedSpectrum()
        instrument.stop = token
        with self.assertRaises(MeasurementCancelled):
            self.run_sweep(instrument, token=token)
        self.assertNotIn("verify_bias", instrument.actions)
        self.assertEqual(instrument.actions.count("rf_on"), 1)
        self.assertEqual(instrument.actions.count("power_off"), 1)

    def test_repeated_reconnect_failures_continue_until_user_stops(self):
        token = CancellationToken()
        instrument = _InterruptedSpectrum()
        instrument.reopen_error = DeviceConnectionError("设备暂不可达")
        waits = []

        def stop_after_five_failures(seconds):
            waits.append(seconds)
            failures = sum(
                isinstance(event, RecoveryProgressEvent) and event.message.startswith("第 ")
                for event in self.sink.events
            )
            if len(waits) > 20:
                raise AssertionError("重连未在预期次数停止")
            if failures == 5:
                token.request_stop()

        with self.assertRaises(MeasurementCancelled):
            self.run_sweep(instrument, token=token, sleep_fn=stop_after_five_failures)
        self.assertEqual(instrument.spectrum_attempts, 5)
        retry_waits = [delay for delay in waits[2:] if delay in (1, 2, 4, 8, 10)]
        self.assertEqual(retry_waits, [1, 2, 4, 8, 10])
        self.assertEqual(instrument.actions.count("rf_on"), 1)
        self.assertEqual(instrument.actions.count("power_off"), 1)
        self.assertFalse(any(
            isinstance(event, RecoveryProgressEvent) and event.phase == "failed"
            for event in self.sink.events
        ))

    def test_spectrum_reconnect_succeeds_after_more_than_three_failures(self):
        instrument = _InterruptedSpectrum()
        instrument.reopen_error = DeviceConnectionError("设备暂不可达")
        instrument.reopen_failures = 5
        self.run_sweep(instrument)
        self.assertEqual(instrument.spectrum_attempts, 6)
        self.assertEqual(instrument.actions.count("rf_on"), 2)

    def test_repeated_successful_recoveries_have_no_three_cycle_limit(self):
        instrument = _InterruptedSpectrum()
        instrument.fail_every_sweep = True
        token = CancellationToken()

        def stop_after_five_recoveries(_):
            recoveries = sum(
                isinstance(event, RecoveryProgressEvent) and event.phase == "recovered"
                for event in self.sink.events
            )
            if recoveries >= 6:
                token.request_stop()

        with self.assertRaises(MeasurementCancelled):
            self.run_sweep(instrument, token=token, sleep_fn=stop_after_five_recoveries)
        self.assertEqual(instrument.spectrum_attempts, 6)

    def test_spectrum_transfer_failure_during_frequency_setup_is_recovered(self):
        instrument = _InterruptedSpectrum()
        instrument.disconnect_before_rf = True
        self.run_sweep(instrument)
        self.assertEqual(instrument.actions.count("rf_on"), 1)
        self.assertLess(instrument.actions.index("verify_bias"), instrument.actions.index("rf_on"))


class SweepRecoveryTests(unittest.TestCase):
    def test_sweep_restarts_after_recovery_and_does_not_power_cycle(self):
        instrument = _InterruptedSweep()
        sink = _Sink()
        request = replace(_request(instrument), event_sink=sink)
        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()
        self.assertEqual(instrument.actions.count("rf_on"), 2)
        self.assertEqual(instrument.actions.count("power_off"), 1)
        self.assertEqual(
            [event.phase for event in sink.events if isinstance(event, RecoveryProgressEvent)],
            ["reconnecting", "scanning", "recovered"],
        )

    def test_stop_during_recovery_never_reenables_rf(self):
        token = CancellationToken()
        instrument = _InterruptedSweep(stop=token)
        use_case = AmplifierMeasurementUseCase(_request(instrument, token=token), sleep_fn=lambda _: None)
        with self.assertRaises(MeasurementCancelled):
            use_case.measure_all_frequencies()
        self.assertEqual(instrument.actions.count("rf_on"), 1)
        self.assertEqual(instrument.actions.count("power_off"), 1)

    def test_power_reconnect_succeeds_after_more_than_three_failures(self):
        instrument = _InterruptedSweep()
        instrument.recovery_failures = 5
        sink = _Sink()
        waits = []
        request = replace(_request(instrument), event_sink=sink)
        use_case = AmplifierMeasurementUseCase(request, sleep_fn=waits.append)
        use_case.measure_all_frequencies()
        self.assertEqual(instrument.recovery_attempts, 6)
        retry_waits = [delay for delay in waits[2:] if delay in (1, 2, 4, 8, 10)]
        self.assertEqual(retry_waits, [1, 2, 4, 8, 10])
        self.assertEqual(instrument.actions.count("rf_on"), 2)
        self.assertEqual(instrument.actions.count("power_off"), 1)
        failures = [
            event for event in sink.events
            if isinstance(event, RecoveryProgressEvent) and event.attempt > 0
        ]
        self.assertEqual([event.attempt for event in failures], [1, 2, 3, 4, 5])
        self.assertTrue(all(event.phase == "reconnecting" for event in failures))

    def test_power_reconnect_waits_until_user_stops(self):
        token = CancellationToken()
        instrument = _InterruptedSweep()
        instrument.recovery_failures = 100
        waits = []

        def stop_after_six_failures(seconds):
            waits.append(seconds)
            failures = sum(
                isinstance(event, RecoveryProgressEvent) and event.message.startswith("第 ")
                for event in sink.events
            )
            if failures == 6:
                token.request_stop()

        sink = _Sink()
        request = replace(_request(instrument, token=token), event_sink=sink)
        use_case = AmplifierMeasurementUseCase(request, sleep_fn=stop_after_six_failures)
        with self.assertRaises(MeasurementCancelled):
            use_case.measure_all_frequencies()
        self.assertEqual(instrument.recovery_attempts, 6)
        retry_waits = [delay for delay in waits[2:] if delay in (1, 2, 4, 8, 10)]
        self.assertEqual(retry_waits, [1, 2, 4, 8, 10, 10])
        self.assertEqual(instrument.actions.count("rf_on"), 1)
        self.assertEqual(instrument.actions.count("power_off"), 1)

    def test_unverified_bias_is_never_reenabled_and_cleanup_is_recorded(self):
        class BadBias(_InterruptedSweep):
            def recover_power_supply(self, *args, **kwargs):
                raise DeviceCapabilityError("保护状态不符")

            def power_off_sequence(self):
                assert any(isinstance(item, tuple) and item[0] == "hold" for item in self.actions)
                raise CleanupError("偏置保持")

        instrument = BadBias()
        sink = _Sink()
        request = replace(_request(instrument), event_sink=sink)
        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)
        with self.assertRaisesRegex(MeasurementError, "保护状态不符") as captured:
            use_case.measure_all_frequencies()
        self.assertEqual(instrument.actions.count("rf_on"), 1)
        self.assertIn("偏置保持", str(captured.exception.__notes__))
        self.assertEqual(
            [event.phase for event in sink.events if isinstance(event, RecoveryProgressEvent)],
            ["reconnecting", "failed"],
        )

    def test_second_shutdown_failure_is_kept_in_cleanup_facts(self):
        class ShutdownFault(_InterruptedSweep):
            off_attempts = 0

            def power_off_sequence(self):
                self.actions.append("power_off")
                self.off_attempts += 1
                if self.off_attempts == 1:
                    raise CleanupError("第一次关断失败", [PowerCommunicationError(DRAIN, TimeoutError("断线"))])
                raise CleanupError("第二次关断失败")

        instrument = ShutdownFault()
        instrument.failed = True
        use_case = AmplifierMeasurementUseCase(_request(instrument), sleep_fn=lambda _: None)
        with self.assertRaises(Exception) as raised:
            use_case.measure_all_frequencies()
        facts = use_case._cleanup_facts(raised.exception)
        self.assertEqual(facts.state.value, "failed")
        self.assertTrue(any("第一次关断失败" in error for error in facts.errors))
        self.assertTrue(any("第二次关断失败" in error for error in facts.errors))
        self.assertIn(("drain", False), instrument.actions)

    def test_disconnect_during_shutdown_recovers_only_to_finish_shutdown(self):
        class ShutdownFault(_InterruptedSweep):
            failed_off = False

            def power_off_sequence(self):
                self.actions.append("power_off")
                if not self.failed_off:
                    self.failed_off = True
                    raise CleanupError("关断失败", [PowerCommunicationError(DRAIN, TimeoutError("断线"))])

        instrument = ShutdownFault()
        instrument.failed = True  # 扫频正常，只注入关断故障。
        use_case = AmplifierMeasurementUseCase(_request(instrument), sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()
        self.assertEqual(instrument.actions.count("rf_on"), 1)
        self.assertEqual(instrument.actions.count("power_off"), 2)
        self.assertIn(("drain", False), instrument.actions)

class S24AmplifierRecoveryRoundIndependenceTests(unittest.TestCase):
    """S2.4：主功放通信重试整频点新建扫描轮次（电源与频谱仪恢复路径）。"""

    def test_service_retry_after_spectrum_fault_uses_fresh_scan_round(self):
        import tempfile
        from types import MethodType

        from application.dto.amplifier_inputs import AmplifierMeasurementInputs
        from application.errors import SpectrumAnalyzerCommunicationError
        from domain.measurement.values import Frequency, PowerDbm, Decibels
        from domain.resume.models import ScanRoundStatus, build_stage_task_id
        from tests.test_resume_amplifier import (
            RUN_ID,
            _Instrument,
            _loss_for,
            _make_store,
            _planned_grid,
            _service,
        )
        from application.dto import PowerPlan, PowerScanSchedule, PowerSweep, DrainChannel, SupplyChannel, ChannelSetting
        from dataclasses import replace

        base = _make_amp_inputs_single()
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, base)
            store, sid = _make_store(tmp, grid)
            instrument = _Instrument()
            recover_log = []

            def main_amplifier_power_plan(self):
                return ("PS1/CH1", "PS2/CH2")

            def power_on_main_amplifier(self, *, check_cancelled=None):
                if check_cancelled is not None:
                    check_cancelled()
                self.setup_dut_power()
                self.power_on_sequence()
                self.setup_driver_amplifier_power()
                self.power_on_driver()

            def verify_main_amplifier_power(self, *, check_cancelled=None):
                if check_cancelled is not None:
                    check_cancelled()

            def power_off_main_amplifier(self, *, timeout_s=10.0):
                self.power_off_driver()
                self.power_off_sequence()

            def confirm_rf_off(self):
                recover_log.append("confirm_rf_off")

            def recover_spectrum_analyzer(self, *, check_cancelled):
                check_cancelled()
                recover_log.append("recover_spectrum")

            def verify_active_bias(self, *, check_cancelled):
                check_cancelled()
                recover_log.append("verify_bias")

            def recover_power_supply(self, supply_id, *, report=None, check_cancelled=None, verify_bias=True):
                recover_log.append(f"recover_power:{supply_id}")

            instrument.confirm_rf_off = MethodType(confirm_rf_off, instrument)
            instrument.main_amplifier_power_plan = MethodType(main_amplifier_power_plan, instrument)
            instrument.power_on_main_amplifier = MethodType(power_on_main_amplifier, instrument)
            instrument.verify_main_amplifier_power = MethodType(verify_main_amplifier_power, instrument)
            instrument.power_off_main_amplifier = MethodType(power_off_main_amplifier, instrument)
            instrument.recover_spectrum_analyzer = MethodType(recover_spectrum_analyzer, instrument)
            instrument.verify_active_bias = MethodType(verify_active_bias, instrument)
            instrument.recover_power_supply = MethodType(recover_power_supply, instrument)

            real_measure = instrument.measure_power_with_average
            failed_once = [False]

            def measure():
                if not failed_once[0] and len(instrument.measured_points) == 1:
                    failed_once[0] = True
                    raise SpectrumAnalyzerCommunicationError("模拟频谱仪断线")
                return real_measure()

            instrument.measure_power_with_average = measure
            service = _service(base, instrument, store, sid, grid)
            service.recovery.spectrum_recovery = instrument
            service.recovery.power_recovery = instrument
            payload = service.run()
            self.assertEqual(len(payload["results"]), 1)
            self.assertTrue(recover_log, "频谱仪恢复端口必须被调用")
            detail = store.load_task(sid)
            rounds = sorted(detail.rounds, key=lambda item: item.scan_round)
            self.assertEqual(len(rounds), 2, "频谱仪通信恢复重扫必须新建独立 ScanRound")
            self.assertEqual(rounds[0].status, ScanRoundStatus.INTERRUPTED)
            self.assertEqual(rounds[1].status, ScanRoundStatus.COMPLETED)
            first_round_powers = sorted(
                p.point.power_dbm for p in detail.points if p.point.scan_round == rounds[0].scan_round
            )
            second_round_powers = sorted(
                p.point.power_dbm for p in detail.points if p.point.scan_round == rounds[1].scan_round
            )
            self.assertEqual(first_round_powers, [-20.0])
            self.assertEqual(second_round_powers, [-20.0, -15.0, -10.0])
            self.assertEqual(store.read_progress(sid).committed_valid_points, 3)


def _make_amp_inputs_single():
    from tests.contract_doubles import amplifier_inputs

    return amplifier_inputs(
        frequency_ghz=1.0,
        start_power_dbm=-20.0,
        stop_power_dbm=-10.0,
        step_db=5.0,
        supplies=(("PS1", "CH1"), ("PS2", "CH2")),
        drain=("PS2", "CH2"),
        attenuator_db=0.0,
    )
