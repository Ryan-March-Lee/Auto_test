"""离线验证断线重扫、停止优先与漏极关断联锁。"""

import unittest
from dataclasses import replace

from app.cancellation import CancellationToken, MeasurementCancelled
from app.events import RecoveryProgressEvent
from application.errors import CleanupError, DeviceCapabilityError, MeasurementError, PowerCommunicationError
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
        report("scanning", "测试扫描", 1, 2)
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
