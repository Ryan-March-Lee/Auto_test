"""PG-04 E4：主功放通信恢复编排的独立契约。

恢复策略已从测量服务迁出：本文件直接驱动
:class:`application.measurements.amplifier_recovery.AmplifierRecoveryCoordinator`，
锁定退避、取消、能力缺失、清理事实聚合与安全下电重连，不经过完整测量用例。
"""

import unittest
from unittest.mock import Mock

from application.dto.measurement_events import RecoveryProgressEvent
from application.errors import (
    CleanupError,
    DeviceCapabilityError,
    DeviceConnectionError,
    MeasurementError,
    PowerCommunicationError,
    ProtocolError,
    SpectrumAnalyzerCommunicationError,
    mark_recorder_failure,
)
from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.measurements.amplifier_recovery import (
    RECONNECT_MAX_RETRY_DELAY_S,
    RECONNECT_RETRY_DELAYS_S,
    AmplifierRecoveryCoordinator,
    power_communication_fault,
)
from domain.measurement.values import Frequency


FREQUENCY = Frequency.from_ghz(1.0)
DRAIN = "drain/CH2"


class _Sink:
    def __init__(self):
        self.events = []

    def publish(self, event):
        self.events.append(event)

    def phases(self):
        return [
            (event.device_kind, event.phase, event.attempt)
            for event in self.events
            if isinstance(event, RecoveryProgressEvent)
        ]


class _RecoveryInstrument:
    """同时具备电源与频谱仪恢复能力的离线替身。"""

    def __init__(self):
        self.rf = True
        self.actions = []
        self.power_attempts = 0
        self.power_failures = 0
        self.power_error = DeviceConnectionError("电源暂不可达")
        self.spectrum_attempts = 0
        self.bias_error = None
        self.rf_off_error = None

    # -- 电源恢复端口 ------------------------------------------------------
    def confirm_rf_off(self):
        if self.rf:
            raise AssertionError("电源恢复前必须已确认 RF 关闭")
        self.actions.append("confirm_rf_off")

    def recover_power_supply(self, supply_id, *, report, check_cancelled, verify_bias):
        self.actions.append(("recover_power", verify_bias))
        self.power_attempts += 1
        report("scanning", "测试扫描", 1, 2)
        if self.power_attempts <= self.power_failures:
            raise self.power_error
        check_cancelled()

    def hold_power_shutdown(self, reason, *, supply_id):
        self.actions.append(("hold", supply_id))

    # -- 频谱仪恢复端口 ----------------------------------------------------
    def recover_spectrum_analyzer(self, *, check_cancelled):
        self.spectrum_attempts += 1
        self.actions.append("recover_spectrum")
        check_cancelled()

    def verify_active_bias(self, *, check_cancelled):
        self.actions.append("verify_bias")
        check_cancelled()
        if self.bias_error is not None:
            raise self.bias_error

    def rf_output_off(self):
        self.actions.append("rf_off")
        self.rf = False
        if self.rf_off_error is not None:
            raise self.rf_off_error


class _SignalGeneratorOnly:
    """缺少两个恢复端口的仪器：恢复编排不得尝试任何重连。"""

    def rf_output_off(self):
        pass


def _coordinator(instrument, *, token=None, events=None, waits=None):
    token = token or CancellationToken()
    waits = waits if waits is not None else []
    events = events or _Sink()

    def wait_or_cancel(seconds):
        waits.append(seconds)
        token.raise_if_cancelled()

    coordinator = AmplifierRecoveryCoordinator(
        instrument,
        run_id="run-e4",
        event_sink=events,
        check_cancelled=token.raise_if_cancelled,
        wait_or_cancel=wait_or_cancel,
        rf_output_off=instrument.rf_output_off,
    )
    return coordinator, events, waits


class RecoveryPortResolutionTests(unittest.TestCase):
    def test_ports_are_optional_and_absent_ports_surface_original_error(self):
        instrument = _SignalGeneratorOnly()
        coordinator, _, _ = _coordinator(instrument)
        self.assertIsNone(coordinator.power_recovery)
        self.assertIsNone(coordinator.spectrum_recovery)
        error = PowerCommunicationError(DRAIN, TimeoutError("断线"))
        with self.assertRaises(PowerCommunicationError) as raised:
            coordinator.sweep_with_recovery(
                lambda: (_ for _ in ()).throw(error), frequency=FREQUENCY
            )
        self.assertIs(raised.exception, error)

    def test_capable_instrument_exposes_both_recovery_ports(self):
        coordinator, _, _ = _coordinator(_RecoveryInstrument())
        self.assertIsNotNone(coordinator.power_recovery)
        self.assertIsNotNone(coordinator.spectrum_recovery)


class PowerRecoveryTests(unittest.TestCase):
    def test_reconnect_backoff_grows_then_caps_and_respects_stop(self):
        token = CancellationToken()
        instrument = _RecoveryInstrument()
        instrument.power_failures = 100
        events = _Sink()
        coordinator, _, waits = _coordinator(
            instrument, token=token, events=events,
        )

        def stop_after_five(seconds):
            waits.append(seconds)
            failures = sum(
                isinstance(event, RecoveryProgressEvent)
                and event.message.startswith("第 ")
                for event in events.events
            )
            if failures == 5:
                token.request_stop()
            token.raise_if_cancelled()

        coordinator._wait_or_cancel = stop_after_five
        with self.assertRaises(MeasurementCancelled):
            coordinator.recover_power(
                PowerCommunicationError(DRAIN, TimeoutError("断线")), FREQUENCY
            )
        self.assertEqual(instrument.power_attempts, 5)
        self.assertEqual(
            waits,
            [RECONNECT_RETRY_DELAYS_S[0], RECONNECT_RETRY_DELAYS_S[1],
             RECONNECT_RETRY_DELAYS_S[2], RECONNECT_RETRY_DELAYS_S[3],
             RECONNECT_MAX_RETRY_DELAY_S],
        )
        self.assertFalse(any(phase == "failed" for _, phase, _ in events.phases()))

    def test_retry_delay_caps_after_configured_schedule(self):
        self.assertEqual(
            [AmplifierRecoveryCoordinator._retry_delay(attempt) for attempt in range(1, 7)],
            [1.0, 2.0, 4.0, 8.0, 10.0, 10.0],
        )

    def test_capability_error_is_not_retried_and_holds_shutdown(self):
        class BadIdentity(_RecoveryInstrument):
            def recover_power_supply(self, *args, **kwargs):
                self.power_attempts += 1
                raise DeviceCapabilityError("保护状态不符")

        instrument = BadIdentity()
        events = _Sink()
        coordinator, _, _ = _coordinator(instrument, events=events)
        with self.assertRaisesRegex(MeasurementError, "保护状态不符"):
            coordinator.recover_power(
                PowerCommunicationError(DRAIN, TimeoutError("断线")), FREQUENCY
            )
        self.assertEqual(instrument.power_attempts, 1)
        self.assertIn(("hold", "drain"), instrument.actions)
        self.assertEqual(
            [(kind, phase) for kind, phase, _ in events.phases()],
            [("power_supply", "reconnecting"), ("power_supply", "failed")],
        )

    def test_stop_during_backoff_emits_stopping_and_never_recovers(self):
        token = CancellationToken()
        instrument = _RecoveryInstrument()
        instrument.power_failures = 1
        events = _Sink()
        coordinator, _, _ = _coordinator(instrument, token=token, events=events)

        def stop_on_wait(_):
            token.request_stop()
            token.raise_if_cancelled()

        coordinator._wait_or_cancel = stop_on_wait
        with self.assertRaises(MeasurementCancelled):
            coordinator.recover_power(
                PowerCommunicationError(DRAIN, TimeoutError("断线")), FREQUENCY
            )
        self.assertIn(("power_supply", "stopping"), [
            (kind, phase) for kind, phase, _ in events.phases()
        ])

    def test_sweep_retries_the_same_frequency_after_recovery(self):
        instrument = _RecoveryInstrument()
        coordinator, events, _ = _coordinator(instrument)
        attempts = {"count": 0}

        def sweep():
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise PowerCommunicationError(DRAIN, TimeoutError("断线"))
            return "sweep-result"

        self.assertEqual(
            coordinator.sweep_with_recovery(sweep, frequency=FREQUENCY),
            "sweep-result",
        )
        self.assertEqual(attempts["count"], 2)
        self.assertIn(("power_supply", "recovered", 0), events.phases())
        self.assertEqual(instrument.actions[:2], ["rf_off", "confirm_rf_off"])


class CleanupFactTests(unittest.TestCase):
    def test_cleanup_failures_of_consumed_error_transfer_to_recovery_failure(self):
        class RecoveryFault(BaseException):
            pass

        instrument = _RecoveryInstrument()
        coordinator, _, _ = _coordinator(instrument)
        fault = RecoveryFault("recovery failed")
        instrument.power_error = fault
        instrument.power_failures = 1
        original = PowerCommunicationError(DRAIN, TimeoutError("断线"))
        original.cleanup_failures = (("扫频后的 RF 关闭", RuntimeError("local rf close failed")),)
        attempts = {"count": 0}

        def sweep():
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise original
            return "unreachable"

        with self.assertRaises(RecoveryFault) as raised:
            coordinator.sweep_with_recovery(sweep, frequency=FREQUENCY)
        self.assertIs(raised.exception, fault)
        self.assertEqual(
            [(action, str(failure)) for action, failure in raised.exception.cleanup_failures],
            [("扫频后的 RF 关闭", "local rf close failed")],
        )
        self.assertEqual(
            [(action, str(failure)) for action, failure in coordinator.cleanup_failures],
            [("扫频后的 RF 关闭", "local rf close failed")],
        )

    def test_cleanup_failure_facts_deduplicate_by_identity(self):
        instrument = _RecoveryInstrument()
        instrument.power_failures = 1
        coordinator, _, _ = _coordinator(instrument)
        shared = RuntimeError("local rf close failed")

        for _ in range(2):
            error = PowerCommunicationError(DRAIN, TimeoutError("断线"))
            error.cleanup_failures = (("扫频后的 RF 关闭", shared),)
            coordinator._remember_cleanup_failures(error)
        self.assertEqual(
            coordinator.cleanup_failures,
            (("扫频后的 RF 关闭", shared),),
        )


class SpectrumRecoveryTests(unittest.TestCase):
    def test_spectrum_reconnect_confirms_rf_then_verifies_bias(self):
        instrument = _RecoveryInstrument()
        coordinator, events, _ = _coordinator(instrument)
        attempts = {"count": 0}

        def sweep():
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise SpectrumAnalyzerCommunicationError("频谱仪：SCPI 通信失败")
            return "ok"

        self.assertEqual(
            coordinator.sweep_with_recovery(sweep, frequency=FREQUENCY), "ok"
        )
        self.assertEqual(
            instrument.actions,
            ["rf_off", "confirm_rf_off", "recover_spectrum", "verify_bias"],
        )
        self.assertEqual(
            [(kind, phase) for kind, phase, _ in events.phases()],
            [("spectrum_analyzer", "reconnecting"),
             ("spectrum_analyzer", "verifying"),
             ("spectrum_analyzer", "recovered")],
        )

    def test_spectrum_reconnect_failure_is_not_mistaken_for_a_power_drop(self):
        """频谱仪自身重连失败必须继续重连，不能发布 recovered 并跳过核验。"""

        class _FaultySpectrum(_RecoveryInstrument):
            def recover_spectrum_analyzer(self, *, check_cancelled):
                self.actions.append("failed_spectrum_reconnect")
                raise PowerCommunicationError(DRAIN, TimeoutError("频谱仪链路断线"))

        token = CancellationToken()
        instrument = _FaultySpectrum()
        events = _Sink()
        coordinator, _, _ = _coordinator(instrument, token=token, events=events)

        def stop_on_wait(_seconds):
            token.request_stop()
            token.raise_if_cancelled()

        coordinator._wait_or_cancel = stop_on_wait
        with self.assertRaises(MeasurementCancelled):
            coordinator.sweep_with_recovery(
                lambda: (_ for _ in ()).throw(
                    SpectrumAnalyzerCommunicationError("频谱仪：SCPI 通信失败")
                ),
                frequency=FREQUENCY,
            )

        self.assertNotIn("verify_bias", instrument.actions)
        self.assertNotIn(
            ("spectrum_analyzer", "recovered"),
            [(kind, phase) for kind, phase, _ in events.phases()],
        )

    def test_power_drop_detected_while_verifying_bias_switches_to_power_recovery(self):
        instrument = _RecoveryInstrument()
        instrument.bias_error = PowerCommunicationError(DRAIN, ConnectionResetError("断线"))
        coordinator, _, _ = _coordinator(instrument)
        attempts = {"count": 0}

        def sweep():
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise SpectrumAnalyzerCommunicationError("频谱仪：SCPI 通信失败")
            return "ok"

        coordinator.sweep_with_recovery(sweep, frequency=FREQUENCY)
        self.assertEqual(
            [action for action in instrument.actions if isinstance(action, tuple)],
            [("recover_power", True)],
        )


class ShutdownRecoveryTests(unittest.TestCase):
    def test_shutdown_reconnects_once_then_completes(self):
        instrument = _RecoveryInstrument()
        coordinator, events, _ = _coordinator(instrument)
        calls = {"count": 0}

        def power_off():
            calls["count"] += 1
            if calls["count"] == 1:
                raise CleanupError(
                    "关断失败", [PowerCommunicationError(DRAIN, TimeoutError("断线"))]
                )

        coordinator.power_off_with_recovery(power_off)
        self.assertEqual(calls["count"], 2)
        self.assertIn(("power_supply", "recovered", 0), events.phases())
        self.assertNotIn(("hold", "drain"), instrument.actions)

    def test_shutdown_reconnect_failure_keeps_the_reconnect_fact(self):
        instrument = _RecoveryInstrument()
        instrument.power_failures = 1
        instrument.power_error = DeviceConnectionError("电源暂不可达")
        coordinator, _, _ = _coordinator(instrument)
        original = CleanupError(
            "关断失败", [PowerCommunicationError(DRAIN, TimeoutError("断线"))]
        )

        with self.assertRaises(CleanupError) as raised:
            coordinator.power_off_with_recovery(
                Mock(side_effect=original)
            )

        self.assertIs(raised.exception, original)
        self.assertIn(("hold", "drain"), instrument.actions)
        self.assertIn("安全下电重连", original.actions)
        self.assertTrue(
            any("电源暂不可达" in str(item) for item in original.errors)
        )
        self.assertTrue(
            any(action == "安全下电重连" for action, _ in original.cleanup_failures)
        )

    def test_observer_failure_does_not_replace_shutdown_error(self):
        instrument = _RecoveryInstrument()
        instrument.power_failures = 1
        coordinator, events, _ = _coordinator(instrument)
        original = CleanupError(
            "关断失败", [PowerCommunicationError(DRAIN, TimeoutError("断线"))]
        )

        def failing_publish(event):
            if event.phase == "failed":
                raise TypeError("observer failed")

        events.publish = failing_publish
        with self.assertRaises(CleanupError) as raised:
            coordinator.power_off_with_recovery(Mock(side_effect=original))

        self.assertIs(raised.exception, original)

    def test_shutdown_retry_failure_keeps_both_failures_on_original_error(self):
        instrument = _RecoveryInstrument()
        coordinator, events, _ = _coordinator(instrument)
        calls = {"count": 0}

        def power_off():
            calls["count"] += 1
            if calls["count"] == 1:
                raise CleanupError(
                    "关断失败", [PowerCommunicationError(DRAIN, TimeoutError("断线"))]
                )
            raise DeviceConnectionError("第二次关断断线")

        with self.assertRaises(CleanupError) as raised:
            coordinator.power_off_with_recovery(power_off)
        error = raised.exception
        self.assertEqual(len(error.failures), 2)
        self.assertEqual(error.failures[-1].action, "安全下电重试")
        self.assertIn("安全下电重试失败", str(error))
        self.assertIn(("hold", "drain"), instrument.actions)

    def test_shutdown_without_recoverable_fault_is_rethrown_unchanged(self):
        instrument = _RecoveryInstrument()
        coordinator, _, _ = _coordinator(instrument)
        error = CleanupError("关断失败")

        def power_off():
            raise error

        with self.assertRaises(CleanupError) as raised:
            coordinator.power_off_with_recovery(power_off)
        self.assertIs(raised.exception, error)
        self.assertEqual(instrument.actions, [])

    def test_fault_search_walks_nested_failure_records(self):
        nested = PowerCommunicationError(DRAIN, TimeoutError("断线"))
        error = CleanupError("关断失败", [CleanupError("内层失败", [nested])])
        self.assertIs(power_communication_fault(error), nested)
        self.assertIsNone(power_communication_fault(CleanupError("关断失败")))


class RecorderFailureRetryBoundaryTests(unittest.TestCase):
    @staticmethod
    def _marked(error):
        mark_recorder_failure(error)
        return error

    def test_marked_recorder_failure_exits_power_recovery_without_retry(self):
        for failure_factory in (
            lambda: RuntimeError("recorder failed after write"),
            lambda: ValueError("recorder decode failed"),
            lambda: OSError("recorder local os failure"),
            lambda: ProtocolError("recorder protocol failure"),
        ):
            failure = self._marked(failure_factory())
            with self.subTest(error_type=type(failure).__name__):
                instrument = _RecoveryInstrument()
                instrument.power_error = failure
                instrument.power_failures = 1
                coordinator, events, waits = _coordinator(instrument)

                with self.assertRaises(type(failure)) as raised:
                    coordinator.recover_power(
                        PowerCommunicationError(DRAIN, TimeoutError("断线")), FREQUENCY
                    )

                self.assertIs(raised.exception, failure)
                self.assertEqual(instrument.power_attempts, 1)
                self.assertEqual(waits, [])
                self.assertEqual(
                    [phase for _, phase, _ in events.phases()],
                    ["reconnecting", "scanning"],
                )

    def test_marked_recorder_failure_exits_spectrum_recovery_without_retry(self):
        for failure_factory in (
            lambda: RuntimeError("recorder failed after write"),
            lambda: ValueError("recorder decode failed"),
            lambda: OSError("recorder local os failure"),
            lambda: ProtocolError("recorder protocol failure"),
        ):
            failure = self._marked(failure_factory())

            class _OnceFailingSpectrum(_RecoveryInstrument):
                def __init__(self, error):
                    super().__init__()
                    self._error = error
                    self._failed = False

                def recover_spectrum_analyzer(self, *, check_cancelled):
                    self.spectrum_attempts += 1
                    self.actions.append("recover_spectrum")
                    if not self._failed:
                        self._failed = True
                        raise self._error
                    check_cancelled()

            with self.subTest(error_type=type(failure).__name__):
                instrument = _OnceFailingSpectrum(failure)
                coordinator, _, waits = _coordinator(instrument)

                with self.assertRaises(type(failure)) as raised:
                    coordinator.recover_spectrum(
                        SpectrumAnalyzerCommunicationError("频谱仪：SCPI 通信失败"),
                        FREQUENCY,
                    )

                self.assertIs(raised.exception, failure)
                self.assertEqual(instrument.spectrum_attempts, 1)
                self.assertEqual(waits, [])
                self.assertNotIn("verify_bias", instrument.actions)

    def test_marked_recorder_failure_during_bias_verification_exits_spectrum_recovery(self):
        failure = self._marked(RuntimeError("recorder failed after bias write"))
        instrument = _RecoveryInstrument()
        state = {"failed": False}

        def verify_active_bias(*, check_cancelled):
            instrument.actions.append("verify_bias")
            check_cancelled()
            if not state["failed"]:
                state["failed"] = True
                raise failure

        instrument.verify_active_bias = verify_active_bias
        coordinator, _, waits = _coordinator(instrument)

        with self.assertRaises(RuntimeError) as raised:
            coordinator.recover_spectrum(
                SpectrumAnalyzerCommunicationError("频谱仪：SCPI 通信失败"), FREQUENCY
            )

        self.assertIs(raised.exception, failure)
        self.assertEqual(instrument.spectrum_attempts, 1)
        self.assertEqual(instrument.actions.count("recover_spectrum"), 1)
        self.assertEqual(instrument.actions.count("verify_bias"), 1)
        self.assertEqual(waits, [])

    def test_marked_recorder_failure_preserves_primary_context_and_cleanup_failures(self):
        failure = self._marked(RuntimeError("recorder failed after write"))

        class _OnceFailingSpectrum(_RecoveryInstrument):
            def __init__(self, error):
                super().__init__()
                self._error = error

            def recover_spectrum_analyzer(self, *, check_cancelled):
                self.spectrum_attempts += 1
                self.actions.append("recover_spectrum")
                check_cancelled()
                if self.spectrum_attempts == 1:
                    raise self._error

        instrument = _OnceFailingSpectrum(failure)
        coordinator, _, waits = _coordinator(instrument)
        primary = SpectrumAnalyzerCommunicationError("频谱仪：SCPI 通信失败")
        local_failure = RuntimeError("local rf close failed")
        primary.cleanup_failures = (("扫频后的 RF 关闭", local_failure),)
        sweep_attempts = {"count": 0}

        def sweep():
            sweep_attempts["count"] += 1
            if sweep_attempts["count"] == 1:
                raise primary
            return "unreachable"

        with self.assertRaises(RuntimeError) as raised:
            coordinator.sweep_with_recovery(sweep, frequency=FREQUENCY)

        self.assertIs(raised.exception, failure)
        self.assertIs(raised.exception.__context__, primary)
        self.assertEqual(
            [(action, item) for action, item in raised.exception.cleanup_failures],
            [("扫频后的 RF 关闭", local_failure)],
        )
        self.assertEqual(
            [(action, item) for action, item in coordinator.cleanup_failures],
            [("扫频后的 RF 关闭", local_failure)],
        )
        self.assertEqual(waits, [])
        self.assertEqual(sweep_attempts["count"], 1)

    def test_unmarked_retriable_error_still_retries_spectrum_recovery(self):
        failure = RuntimeError("real transient recovery failure")

        class _OnceFailingSpectrum(_RecoveryInstrument):
            def __init__(self, error):
                super().__init__()
                self._error = error

            def recover_spectrum_analyzer(self, *, check_cancelled):
                self.spectrum_attempts += 1
                self.actions.append("recover_spectrum")
                check_cancelled()
                if self.spectrum_attempts == 1:
                    raise self._error

        instrument = _OnceFailingSpectrum(failure)
        coordinator, _, waits = _coordinator(instrument)

        coordinator.recover_spectrum(
            SpectrumAnalyzerCommunicationError("频谱仪：SCPI 通信失败"), FREQUENCY
        )

        self.assertEqual(instrument.spectrum_attempts, 2)
        self.assertEqual(waits, [RECONNECT_RETRY_DELAYS_S[0]])
        self.assertIn("verify_bias", instrument.actions)

    def test_cancellation_during_recovery_keeps_existing_stopping_semantics(self):
        token = CancellationToken()

        class _CancelledRecovery(_RecoveryInstrument):
            def recover_power_supply(self, supply_id, *, report, check_cancelled, verify_bias):
                self.power_attempts += 1
                self.actions.append(("recover_power", verify_bias))
                token.request_stop()
                check_cancelled()

        instrument = _CancelledRecovery()
        events = _Sink()
        coordinator, _, waits = _coordinator(instrument, token=token, events=events)

        with self.assertRaises(MeasurementCancelled):
            coordinator.recover_power(
                PowerCommunicationError(DRAIN, TimeoutError("断线")), FREQUENCY
            )

        self.assertEqual(instrument.power_attempts, 1)
        self.assertEqual(waits, [])
        self.assertIn(
            ("power_supply", "stopping"),
            [(kind, phase) for kind, phase, _ in events.phases()],
        )


class SweepWithRecoveryCallbackTests(unittest.TestCase):
    """S2.4：``on_before_retry`` 只在恢复成功后、下一次整频点重扫前执行。"""

    def test_on_before_retry_runs_once_per_successful_recovery_before_rescan(self):
        coordinator, _, _ = _coordinator(_RecoveryInstrument())
        order = []
        attempts = [0]

        def sweep():
            attempts[0] += 1
            order.append(f"sweep:{attempts[0]}")
            if attempts[0] <= 2:
                raise PowerCommunicationError(DRAIN, TimeoutError("断线"))
            return "done"

        def before_retry():
            order.append("before_retry")

        result = coordinator.sweep_with_recovery(
            sweep, frequency=FREQUENCY, on_before_retry=before_retry
        )
        self.assertEqual(result, "done")
        self.assertEqual(
            order,
            ["sweep:1", "before_retry", "sweep:2", "before_retry", "sweep:3"],
        )

    def test_on_before_retry_not_called_when_no_retry_or_recovery_fails(self):
        coordinator, _, _ = _coordinator(_RecoveryInstrument())
        calls = []
        self.assertEqual(
            coordinator.sweep_with_recovery(
                lambda: "ok",
                frequency=FREQUENCY,
                on_before_retry=lambda: calls.append(1),
            ),
            "ok",
        )
        self.assertEqual(calls, [])

        # 缺少恢复端口时原通信错误直接上抛，不调用 on_before_retry。
        bare_coordinator, _, _ = _coordinator(_SignalGeneratorOnly())
        with self.assertRaises(PowerCommunicationError):
            bare_coordinator.sweep_with_recovery(
                lambda: (_ for _ in ()).throw(PowerCommunicationError(DRAIN, TimeoutError("断线"))),
                frequency=FREQUENCY,
                on_before_retry=lambda: calls.append(2),
            )
        self.assertEqual(calls, [])

        # 恢复端口本身抛出不可重试异常时也不调用 on_before_retry。
        instrument = _RecoveryInstrument()

        class BadBias(_RecoveryInstrument):
            def recover_power_supply(self, supply_id, *, report, check_cancelled, verify_bias):
                raise DeviceCapabilityError("保护状态不符")

            def hold_power_shutdown(self, reason, *, supply_id):
                pass

        bad_coordinator, _, _ = _coordinator(BadBias())
        with self.assertRaises(MeasurementError):
            bad_coordinator.sweep_with_recovery(
                lambda: (_ for _ in ()).throw(PowerCommunicationError(DRAIN, TimeoutError("断线"))),
                frequency=FREQUENCY,
                on_before_retry=lambda: calls.append(3),
            )
        self.assertEqual(calls, [])

    def test_on_before_retry_error_is_not_swallowed_as_communication_fault(self):
        coordinator, _, _ = _coordinator(_RecoveryInstrument())
        sweeps = [0]

        def sweep():
            sweeps[0] += 1
            raise PowerCommunicationError(DRAIN, TimeoutError("断线"))

        marker = RuntimeError("写入中断轮次失败")

        def before_retry():
            raise marker

        with self.assertRaises(RuntimeError) as raised:
            coordinator.sweep_with_recovery(
                sweep, frequency=FREQUENCY, on_before_retry=before_retry
            )
        self.assertIs(raised.exception, marker)
        self.assertEqual(sweeps[0], 1, "on_before_retry 失败不得再发起第二次仪器扫描")

    def test_non_callable_on_before_retry_is_rejected(self):
        coordinator, _, _ = _coordinator(_RecoveryInstrument())
        with self.assertRaises(TypeError):
            coordinator.sweep_with_recovery(
                lambda: "ok", frequency=FREQUENCY, on_before_retry=object()
            )


if __name__ == "__main__":
    unittest.main()
