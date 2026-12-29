"""三阶段清理事件与主异常、终态清理事实的端到端契约。"""

import unittest
from datetime import datetime, timezone
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.errors import MeasurementError
from application.measurements import (
    AmplifierMeasurementUseCase,
    CableLossUseCase,
    DriverPowerMappingUseCase,
)
from application.ports.cleanup_events import CleanupEventKind
from application.ports.measurement_session import SafetyCleanupError
from application.ports.terminal_accounting import CleanupState
from application.run_stages import RunStageRecorder
from infrastructure.persistence.cleanup_events import FileCleanupEvents
from infrastructure.persistence.run_coordinator import run_lock_identity
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.terminal_accounting import FileTerminalAccounting
from tests.contract_doubles import MappingInputReader, RecordingStageRecorder
from tests.fakes import MainAmplifierPowerTestDouble
from tests.test_amplifier_use_case import _request as amplifier_request
from tests.test_cable_loss_use_case import _Instrument as CableInstrument
from tests.test_cable_loss_use_case import _request as cable_request
from tests.test_driver_mapping_use_case import _request as mapping_request


RUN_ID = "20261208T020304Z_abcdef12"


class _BrokenInstrument(MainAmplifierPowerTestDouble):
    def __init__(self, *, cancel=False, measurement_error=None, cleanup_error=None):
        self.cancel = cancel
        self.measurement_error = measurement_error
        self.cleanup_error = cleanup_error
        self.before_close = None
        self.close_calls = 0
        self.power = 0.0
        self.measured = 0

    def setup_driver_amplifier_power(self): pass
    def setup_dut_power(self): pass
    def read_voltage(self, *args, **kwargs): return 0.0
    def read_current(self, *args, **kwargs): return 0.0
    def power_on_driver(self): pass
    def power_on_sequence(self): pass
    def power_off_driver(self): pass
    def power_off_sequence(self): pass
    def set_power(self, power): self.power = power
    def set_frequency(self, frequency): self.frequency = frequency
    def set_center_frequency(self, _frequency): pass
    def set_span(self, _span): pass
    def rf_output_on(self): pass
    def rf_output_off(self): pass

    def measure_power_with_average(self):
        if self.measurement_error is not None:
            raise self.measurement_error
        self.measured += 1
        return self.power + 1.0 - 12.0

    def close_all(self, close_rf=False):
        if self.before_close is not None:
            self.before_close()
        self.close_calls += 1
        if self.cleanup_error is not None:
            raise self.cleanup_error
        return []


class CleanupEventIntegrationTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.runs = RunRepository(self.root)
        from datetime import datetime, timezone

        self.runs.create_run({}, run_id=RUN_ID, now=datetime(2026, 12, 8, tzinfo=timezone.utc))
        self.events = FileCleanupEvents(self.root)

    def _use_case(self, stage, instrument, token=None, cleanup_events=True, recorder=None):
        token = token or CancellationToken()
        recorder = recorder or RecordingStageRecorder(RUN_ID)
        common = dict(
            context=SimpleNamespace(run_id=RUN_ID),
            cleanup_events=self.events if cleanup_events else None,
            cancellation_token=token,
        )
        if stage == "cable_loss":
            request = replace(
                cable_request(instrument, recorder=recorder, token=token),
                **common,
            )
            return CableLossUseCase(request, sleep_fn=lambda _: None)
        if stage == "driver_mapping":
            request = replace(
                mapping_request(instrument, recorder=recorder, token=token),
                **common,
            )
            return DriverPowerMappingUseCase(request, sleep_fn=lambda _: None)
        request = replace(
            amplifier_request(
                instrument,
                recorder=recorder,
                token=token,
                reader=MappingInputReader(
                    cable_loss={"cable_losses": {"1.0": {
                        "cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0,
                    }}}
                ),
            ),
            **common,
        )
        return AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)

    def _assert_lifecycle(self, stage, state):
        lifecycles = FileCleanupEvents(self.root).list_cleanup(run_id=RUN_ID, stage=stage)
        self.assertEqual(len(lifecycles), 1)
        lifecycle = lifecycles[0]
        self.assertEqual(
            [event.kind for event in lifecycle.events],
            [CleanupEventKind.INTENT, CleanupEventKind.RESULT],
        )
        self.assertIs(lifecycle.cleanup.state, state)
        self.assertEqual(lifecycle.run_id, RUN_ID)
        self.assertEqual(lifecycle.stage, stage)
        return lifecycle

    def test_normal_cleanup_persists_intent_then_success_for_all_stages(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                instrument = _BrokenInstrument()
                case = self._use_case(stage, instrument)
                case.measure_all_frequencies()
                if stage == "cable_loss":
                    self.assertEqual(FileCleanupEvents(self.root).list_cleanup(run_id=RUN_ID), ())
                    case.continue_to_step2()
                lifecycle = self._assert_lifecycle(stage, CleanupState.SUCCEEDED)
                self.assertEqual(instrument.close_calls, 1)
                self.assertEqual(lifecycle.cleanup, case._cleanup_facts())

    def test_real_cancelled_terminal_records_share_cleanup_operation_identity(self):
        import shutil

        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                # 每个场景使用独立运行，避免上一个终态阻止后续阶段启动。
                shutil.rmtree(self.root / RUN_ID, ignore_errors=True)
                shutil.rmtree(run_lock_identity(self.root, RUN_ID).control_directory, ignore_errors=True)
                self.runs.create_run({}, run_id=RUN_ID, now=datetime(2026, 12, 8, tzinfo=timezone.utc))
                token = CancellationToken()
                token.request_stop(reason="用户停止")
                recorder = RunStageRecorder(
                    self.runs, RUN_ID, accounting=FileTerminalAccounting(self.root)
                )
                case = self._use_case(stage, _BrokenInstrument(), token=token, recorder=recorder)
                with self.assertRaises(MeasurementCancelled):
                    case.measure_all_frequencies()
                lifecycle = self._assert_lifecycle(stage, CleanupState.SUCCEEDED)
                terminal = FileTerminalAccounting(self.root).get_terminal(
                    RUN_ID, lifecycle.operation_id
                )
                self.assertEqual(terminal.stage, stage)
                self.assertEqual(terminal.cleanup, lifecycle.cleanup)
                self.assertEqual(terminal.target_status.value, "cancelled")

    def test_real_failed_terminal_records_share_cleanup_operation_identity(self):
        import shutil

        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                shutil.rmtree(self.root / RUN_ID, ignore_errors=True)
                shutil.rmtree(run_lock_identity(self.root, RUN_ID).control_directory, ignore_errors=True)
                self.runs.create_run({}, run_id=RUN_ID, now=datetime(2026, 12, 8, tzinfo=timezone.utc))
                primary = MeasurementError("measurement failed")
                recorder = RunStageRecorder(
                    self.runs, RUN_ID, accounting=FileTerminalAccounting(self.root)
                )
                case = self._use_case(
                    stage, _BrokenInstrument(measurement_error=primary), recorder=recorder
                )
                with self.assertRaises(MeasurementError) as raised:
                    case.measure_all_frequencies()
                self.assertIs(raised.exception, primary)
                lifecycle = self._assert_lifecycle(stage, CleanupState.SUCCEEDED)
                terminal = FileTerminalAccounting(self.root).get_terminal(
                    RUN_ID, lifecycle.operation_id
                )
                self.assertEqual(terminal.stage, stage)
                self.assertEqual(terminal.cleanup, lifecycle.cleanup)
                self.assertEqual(terminal.target_status.value, "failed")

    def test_intent_is_durable_before_hardware_cleanup_starts(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                instrument = _BrokenInstrument()
                observed = []

                def before_close():
                    lifecycle = FileCleanupEvents(self.root).list_cleanup(
                        run_id=RUN_ID, stage=stage
                    )[0]
                    observed.append(lifecycle)
                    self.assertTrue(lifecycle.cleanup_unknown)
                    self.assertEqual(len(lifecycle.events), 1)

                instrument.before_close = before_close
                case = self._use_case(stage, instrument)
                case.measure_all_frequencies()
                if stage == "cable_loss":
                    case.continue_to_step2()
                self.assertEqual(len(observed), 1)
                self._assert_lifecycle(stage, CleanupState.SUCCEEDED)

    def test_event_failure_does_not_hide_hardware_cleanup_failure(self):
        class FailingResult:
            def record_cleanup_intent(self, event):
                return event

            def record_cleanup_result(self, event):
                raise OSError("result disk full")

        primary = MeasurementError("measurement failed")
        cleanup_error = RuntimeError("hardware close failed")
        instrument = _BrokenInstrument(
            measurement_error=primary, cleanup_error=cleanup_error
        )
        case = self._use_case("cable_loss", instrument)
        case._service.cleanup_events = FailingResult()
        with self.assertRaises(MeasurementError) as raised:
            case.measure_all_frequencies()
        self.assertIs(raised.exception, primary)
        self.assertIs(raised.exception.cleanup_error.record.failures[0].error, cleanup_error)
        self.assertIsInstance(raised.exception.cleanup_event_error, OSError)

    def test_cancelled_cleanup_failure_is_persisted_without_replacing_cancellation(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                cleanup_error = RuntimeError(f"{stage} close failed")
                instrument = _BrokenInstrument(cleanup_error=cleanup_error)
                token = CancellationToken()
                token.request_stop(reason="用户停止")
                case = self._use_case(stage, instrument, token=token)
                with self.assertRaises(MeasurementCancelled) as raised:
                    case.measure_all_frequencies()
                self.assertEqual(raised.exception.reason, "用户停止")
                self.assertIs(raised.exception.cleanup_error.record.failures[0].error, cleanup_error)
                lifecycle = self._assert_lifecycle(stage, CleanupState.FAILED)
                self.assertEqual(lifecycle.cleanup, case._cleanup_facts(raised.exception))
                self.assertEqual(case.stage_recorder.cancelled_cleanup[0][1], lifecycle.cleanup)

    def test_measurement_failure_and_cleanup_failure_keep_primary_identity(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                primary = MeasurementError(f"{stage} measurement failed")
                instrument = _BrokenInstrument(measurement_error=primary)
                case = self._use_case(stage, instrument)
                with self.assertRaises(MeasurementError) as raised:
                    case.measure_all_frequencies()
                self.assertIs(raised.exception, primary)
                self._assert_lifecycle(stage, CleanupState.SUCCEEDED)

    def test_waiting_cable_loss_stop_uses_same_event_contract(self):
        instrument = CableInstrument()
        token = CancellationToken()
        case = self._use_case("cable_loss", instrument, token=token)
        case.measure_all_frequencies()
        case.stop_measurement()
        with self.assertRaises(MeasurementCancelled):
            case.finish_pending_stop()
        self._assert_lifecycle("cable_loss", CleanupState.SUCCEEDED)
        self.assertEqual(instrument.close_calls, 1)

    def test_cleanup_and_result_event_failures_are_both_preserved_without_primary(self):
        cleanup_error = RuntimeError("hardware close failed")
        event_error = OSError("result disk full")

        class FailingResult:
            def record_cleanup_intent(self, event):
                return event

            def record_cleanup_result(self, event):
                raise event_error

        case = self._use_case("driver_mapping", _BrokenInstrument(cleanup_error=cleanup_error))
        case._service.cleanup_events = FailingResult()
        with self.assertRaises(SafetyCleanupError) as raised:
            case.measure_all_frequencies()
        self.assertIs(raised.exception.record.failures[0].error, cleanup_error)
        self.assertIs(raised.exception.cleanup_event_error, event_error)
        self.assertIsNotNone(raised.exception.terminal_accounting_error)
        self.assertEqual(
            case.stage_recorder.failed_operation_ids,
            [case._service.cleanup_operation_id],
        )
        self.assertEqual(case._service.inst_ctrl.close_calls, 1)
        self.assertEqual(
            raised.exception.terminal_accounting_error.run_id,
            RUN_ID,
        )

    def test_cleanup_and_intent_event_failures_are_both_preserved_without_primary(self):
        cleanup_error = RuntimeError("hardware close failed")
        event_error = OSError("intent disk full")

        class FailingIntent:
            def record_cleanup_intent(self, event):
                raise event_error

            def record_cleanup_result(self, event):
                raise AssertionError("没有意图时不得补写结果")

        case = self._use_case("driver_mapping", _BrokenInstrument(cleanup_error=cleanup_error))
        case._service.cleanup_events = FailingIntent()
        with self.assertRaises(SafetyCleanupError) as raised:
            case.measure_all_frequencies()
        self.assertIs(raised.exception.record.failures[0].error, cleanup_error)
        self.assertIs(raised.exception.cleanup_event_error, event_error)
        self.assertIsNotNone(raised.exception.terminal_accounting_error)
        self.assertEqual(case._service.inst_ctrl.close_calls, 1)

    def test_cleanup_failure_without_primary_still_records_failed_result(self):
        instrument = _BrokenInstrument(cleanup_error=RuntimeError("close failed"))
        case = self._use_case("driver_mapping", instrument)
        with self.assertRaises(Exception):
            case.measure_all_frequencies()
        lifecycle = self._assert_lifecycle("driver_mapping", CleanupState.FAILED)
        self.assertTrue(any("close failed" in message for message in lifecycle.cleanup.errors))

    def test_intent_failure_does_not_prevent_cleanup_or_replace_cancellation(self):
        class FailingIntent:
            def record_cleanup_intent(self, event):
                raise OSError("intent disk full")

            def record_cleanup_result(self, event):
                raise AssertionError("没有意图时不得补写结果")

        instrument = _BrokenInstrument()
        token = CancellationToken()
        token.request_stop(reason="用户停止")
        case = self._use_case("amplifier", instrument, token=token)
        case._service.cleanup_events = FailingIntent()
        with self.assertRaises(MeasurementCancelled) as raised:
            case.measure_all_frequencies()
        self.assertEqual(instrument.close_calls, 1)
        self.assertIsInstance(raised.exception.cleanup_event_error, OSError)
        self.assertIsNotNone(raised.exception.terminal_accounting_error)
        self.assertIs(case._cleanup_facts(raised.exception).state, CleanupState.SUCCEEDED)

    def test_result_failure_does_not_replace_measurement_failure(self):
        class FailingResult:
            def record_cleanup_intent(self, event):
                return event

            def record_cleanup_result(self, event):
                raise OSError("result disk full")

        primary = MeasurementError("measurement failed")
        instrument = _BrokenInstrument(measurement_error=primary)
        case = self._use_case("cable_loss", instrument)
        case._service.cleanup_events = FailingResult()
        with self.assertRaises(MeasurementError) as raised:
            case.measure_all_frequencies()
        self.assertIs(raised.exception, primary)
        self.assertIsInstance(raised.exception.cleanup_event_error, OSError)
        self.assertEqual(instrument.close_calls, 1)

    def test_result_failure_without_primary_is_explicit_accounting_error(self):
        class FailingResult:
            def record_cleanup_intent(self, event):
                return event

            def record_cleanup_result(self, event):
                raise OSError("result disk full")

        case = self._use_case("driver_mapping", _BrokenInstrument())
        case._service.cleanup_events = FailingResult()
        with self.assertRaises(Exception) as raised:
            case.measure_all_frequencies()
        self.assertEqual(getattr(raised.exception, "stage", None), "driver_mapping")
        self.assertEqual(getattr(raised.exception, "reason", None), "清理事件持久化失败")
        self.assertTrue(getattr(raised.exception, "manual_review", False))


if __name__ == "__main__":
    unittest.main()
