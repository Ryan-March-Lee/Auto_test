"""三阶段共享的异常优先级与清理事实矩阵。"""

import unittest
from dataclasses import replace
from unittest.mock import patch

from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.errors import MeasurementError
from application.measurements.cleanup import cleanup_facts
from application.measurements.amplifier_service import AmplifierMeasurementService
from application.measurements.cable_loss_service import CableLossService
from application.measurements.driver_mapping_service import (
    DriverPowerMappingService,
)
from application.ports.measurement_session import (
    CleanupRecord,
    CleanupStepStatus,
    SafetyCleanupError,
)
from domain.measurement.values import Frequency
from tests.contract_doubles import (
    MappingInputReader,
    RecordingStageRecorder,
    amplifier_inputs,
)
from tests.fakes import RecordingSafetyCleanup
from tests.test_amplifier_use_case import _Instrument, _request
from tests.test_driver_mapping_service import _config, _loss_data


class _FailingPartialRecorder(RecordingStageRecorder):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.save_calls = []

    def save_partial(self, *args, **kwargs):
        self.save_calls.append((args, kwargs))
        raise RuntimeError("partial save failed")


def _losses():
    return {
        frequency: {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
        for frequency in ("1.0", "2.0")
    }


def _failed_record():
    return CleanupRecord(
        rf_output=CleanupStepStatus.PERFORMED,
        power_supplies=CleanupStepStatus.PERFORMED,
        resources=CleanupStepStatus.FAILED,
        errors=("resource close failed",),
    )


class _FailingCleanupInstrument(_Instrument):
    signal_gen = object()

    def __init__(
        self, *, primary=None, cancel=False, cancel_at=None, cancel_frequency=None,
        rf_error=None,
    ):
        super().__init__()
        self.primary = primary
        self.cancel = cancel
        self.cancel_at = cancel_at
        self.cancel_frequency = cancel_frequency
        self.rf_error = rf_error
        self.power = 0.0
        self.rf_off_calls = 0

    def set_power(self, power):
        self.power = power

    def set_frequency(self, frequency):
        self.frequency = frequency

    def measure_power_with_average(self):
        if self.primary is not None:
            raise self.primary
        self.measured += 1
        if self.cancel and (
            (self.cancel_at is None and self.cancel_frequency is None)
            or (self.cancel_at is not None and self.measured == self.cancel_at)
            or self.frequency == self.cancel_frequency
        ):
            self.token.request_stop(reason="用户停止")
        return self.power + 1.0 - 12.0

    def rf_output_off(self):
        self.rf_off_calls += 1
        if self.rf_error is not None and (
            not self.cancel or self.token.is_cancelled
        ):
            raise self.rf_error

    def close_all(self, close_rf=False):
        self.close_calls += 1
        return []


def _factory(stage):
    def build(instrument, *, cleanup, token=None):
        if stage == "cable_loss":
            return CableLossService(
                {"test_frequencies": [1.0, 2.0], "attenuator": {"type": "10dB"}},
                instrument,
                run_id="run-cable-loss",
                safety_cleanup=cleanup,
                cancellation_token=token,
                sleep_fn=lambda _: None,
            )
        if stage == "driver_mapping":
            return DriverPowerMappingService(
                _config(frequencies=(1.0, 2.0)),
                instrument,
                _loss_data(frequencies=("1.0", "2.0")),
                run_id="run-driver-mapping-service",
                safety_cleanup=cleanup,
                cancellation_token=token,
                sleep_fn=lambda _: None,
                settle_delay_s=0.0,
            )
        from application.measurements import AmplifierMeasurementUseCase

        inputs = replace(
            amplifier_inputs(),
            frequencies=(Frequency.from_ghz(1.0), Frequency.from_ghz(2.0)),
        )
        losses = _losses()
        request = replace(
            _request(
                instrument,
                token=token,
                recorder=RecordingStageRecorder("run-amplifier"),
                reader=MappingInputReader(cable_loss={"cable_losses": losses}),
            ),
            inputs=inputs,
            safety_cleanup=cleanup,
        )
        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)
        return use_case._service

    return build


class ApplicationCleanupFinalizationTests(unittest.TestCase):
    def test_cancellation_observed_after_reading_survives_successful_local_cleanup(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                token = CancellationToken()

                class StopDuringRfCleanup(_FailingCleanupInstrument):
                    def rf_output_off(self):
                        token.request_stop(reason="RF 清理期间停止")
                        super().rf_output_off()

                instrument = StopDuringRfCleanup()
                instrument.token = token
                service = _factory(stage)(instrument, cleanup=RecordingSafetyCleanup(), token=token)
                with self.assertRaises(MeasurementCancelled) as raised:
                    service.run()
                self.assertEqual(raised.exception.reason, "RF 清理期间停止")
                self.assertFalse(hasattr(raised.exception, "cleanup_error"))
                facts = cleanup_facts(raised.exception, service.last_cleanup_record)
                self.assertEqual(facts.state.value, "succeeded")

    def test_cancellation_observed_after_reading_keeps_local_cleanup_failure(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                token = CancellationToken()

                class StopDuringRfCleanup(_FailingCleanupInstrument):
                    def rf_output_off(self):
                        token.request_stop(reason="RF 清理期间停止")
                        super().rf_output_off()

                instrument = StopDuringRfCleanup(rf_error=RuntimeError("rf off failed"))
                instrument.token = token
                service = _factory(stage)(instrument, cleanup=RecordingSafetyCleanup(), token=token)
                with self.assertRaises(MeasurementCancelled) as raised:
                    service.run()
                self.assertEqual(raised.exception.reason, "RF 清理期间停止")
                self.assertIs(raised.exception.cleanup_error, instrument.rf_error)
                label = "扫频后的 RF 关闭" if stage == "amplifier" else "局部安全清理"
                self.assertEqual(
                    sum(note == f"{label}失败: rf off failed" for note in raised.exception.__notes__),
                    1,
                )
                facts = cleanup_facts(raised.exception, service.last_cleanup_record)
                self.assertEqual(facts.state.value, "failed")
                self.assertEqual(facts.errors.count("rf off failed"), 1)

    def test_cable_stop_after_last_path2_read_prevents_completed_result(self):
        from application.measurements.cable_loss_service import CableLossService

        token = CancellationToken()
        saved = []

        class StopDuringRfCleanup(_FailingCleanupInstrument):
            def rf_output_off(self):
                super().rf_output_off()
                token.request_stop(reason="最后一个频点完成后停止")

        instrument = StopDuringRfCleanup()
        instrument.token = token
        service = CableLossService(
            {"test_frequencies": [1.0]},
            instrument,
            run_id="run-cable-last-point",
            safety_cleanup=RecordingSafetyCleanup(),
            cancellation_token=token,
            sleep_fn=lambda _: None,
            result_repository=saved.append,
        )
        service._path1_losses = {1.0: 1.0}
        with self.assertRaises(MeasurementCancelled):
            service.run(path2_confirmed=True)
        self.assertEqual(saved, [])
        self.assertTrue(service.last_cleanup_record.succeeded)

    def test_three_services_share_primary_and_cleanup_fact_priority(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            for cancelled in (False, True):
                for local_failed in (False, True):
                    for outer_failed in (False, True):
                        with self.subTest(
                            stage=stage,
                            cancelled=cancelled,
                            local_failed=local_failed,
                            outer_failed=outer_failed,
                        ):
                            token = CancellationToken()
                            primary = None if cancelled else MeasurementError("measurement failed")
                            rf_error = RuntimeError("rf off failed") if local_failed else None
                            instrument = _FailingCleanupInstrument(
                                primary=primary,
                                cancel=cancelled,
                                rf_error=rf_error,
                            )
                            instrument.token = token
                            record = _failed_record() if outer_failed else None
                            service = _factory(stage)(
                                instrument,
                                cleanup=RecordingSafetyCleanup(record=record),
                                token=token,
                            )

                            with self.assertRaises(
                                MeasurementCancelled if cancelled else MeasurementError
                            ) as raised:
                                service.run()

                            if cancelled:
                                self.assertIsInstance(raised.exception, MeasurementCancelled)
                                self.assertEqual(raised.exception.reason, "用户停止")
                            else:
                                self.assertIs(raised.exception, primary)
                            self.assertEqual(instrument.rf_off_calls, 1)
                            if outer_failed:
                                self.assertIs(
                                    getattr(raised.exception, "cleanup_record", None),
                                    service.last_cleanup_record,
                                )
                                self.assertIs(service.last_cleanup_record, record)
                                self.assertFalse(service.last_cleanup_record.succeeded)
                                # 端口返回失败记录而非抛异常时，服务保留记录本身。
                                self.assertIsNone(service.last_cleanup_error)
                            else:
                                self.assertTrue(service.last_cleanup_record.succeeded)
                                self.assertIsNone(service.last_cleanup_error)
                            facts = cleanup_facts(
                                raised.exception,
                                service.last_cleanup_record,
                                fallback_error=service.last_cleanup_error,
                            )
                            expected_failed = local_failed or outer_failed
                            self.assertEqual(facts.state.value, "failed" if expected_failed else "succeeded")
                            if local_failed:
                                self.assertTrue(
                                    any("rf off failed" in error for error in facts.errors)
                                )
                            if outer_failed:
                                self.assertTrue(
                                    any("resource close failed" in error for error in facts.errors)
                                )

    def test_three_services_raise_outer_cleanup_failure_without_primary(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                instrument = _FailingCleanupInstrument()
                record = _failed_record()
                service = _factory(stage)(
                    instrument,
                    cleanup=RecordingSafetyCleanup(record=record),
                )
                with self.assertRaises(SafetyCleanupError) as raised:
                    service.run()
                self.assertIs(raised.exception.record, record)
                self.assertIs(service.last_cleanup_record, record)

    def test_measurement_and_diagnostic_save_failures_keep_primary_and_cleanup_facts(self):
        from application.measurements import DriverPowerMappingUseCase
        from application.measurements.driver_mapping_service import DriverMappingError
        from tests.test_driver_mapping_use_case import _request as mapping_request

        class UnreachableTarget(_FailingCleanupInstrument):
            def measure_power_with_average(self):
                return 0.0

        instrument = UnreachableTarget()
        recorder = _FailingPartialRecorder("run-driver-mapping")
        cleanup_record = _failed_record()
        request = mapping_request(
            instrument,
            recorder=recorder,
            frequencies=(1.0,),
            loss_data={"cable_losses": {"1.0": {"cable2": 0.0}}},
        )
        request = replace(
            request,
            configuration={
                **request.configuration,
                "signal_source": {
                    "power_scan_plans": [
                        {"start_power": -100, "step": 1, "stop_power": -100}
                    ]
                },
            },
            safety_cleanup=RecordingSafetyCleanup(record=cleanup_record),
        )
        use_case = DriverPowerMappingUseCase(request, sleep_fn=lambda _: None)

        # 普通测量失败不写“取消部分结果”，但驱动映射仍尝试保存失败诊断快照；
        # 诊断写盘失败必须可追溯，且不能替换测量主异常或阶段 failed 记账。
        with self.assertLogs("pa_auto_test.application.measurements.driver_mapping", level="ERROR") as logs:
            with self.assertRaises(DriverMappingError) as raised:
                use_case.measure_all_frequencies()

        self.assertTrue(any("partial save failed" in message for message in logs.output))
        primary = raised.exception
        self.assertIn("下界", str(primary))
        self.assertFalse(hasattr(primary, "partial_result_error"))
        self.assertEqual(len(recorder.save_calls), 1)
        self.assertEqual(
            recorder.save_calls[0][1]["result_path"],
            "results/driver_mapping_diagnostics.json",
        )
        self.assertEqual(recorder.cancelled, [])
        self.assertEqual(len(recorder.failed), 1)
        self.assertIn("下界", recorder.failed[0][1])
        facts = recorder.failed_cleanup[0][1]
        self.assertEqual(facts.state.value, "failed")
        self.assertTrue(any("resource close failed" in error for error in facts.errors))
        self.assertIs(use_case.last_cleanup_record, cleanup_record)
        self.assertIsNone(use_case.last_partial_result)

    def test_diagnostic_payload_failure_still_marks_stage_failed(self):
        """诊断快照取副本失败只能记录，不能跳过阶段 failed 记账。"""
        from application.measurements import DriverPowerMappingUseCase
        from application.measurements.driver_mapping_service import DriverMappingError
        from tests.test_driver_mapping_use_case import _request as mapping_request

        class UnreachableTarget(_FailingCleanupInstrument):
            def measure_power_with_average(self):
                return 0.0

        instrument = UnreachableTarget()
        recorder = RecordingStageRecorder("run-driver-mapping")
        base_request = mapping_request(
            instrument,
            recorder=recorder,
            frequencies=(1.0,),
            loss_data={"cable_losses": {"1.0": {"cable2": 0.0}}},
        )
        request = replace(
            base_request,
            configuration={
                **base_request.configuration,
                "signal_source": {
                    "power_scan_plans": [
                        {"start_power": -100, "step": 1, "stop_power": -100}
                    ]
                },
            },
        )
        use_case = DriverPowerMappingUseCase(request, sleep_fn=lambda _: None)

        with patch.object(
            use_case._service,
            "diagnostic_failure_payload",
            side_effect=RuntimeError("diagnostic copy failed"),
        ):
            with self.assertRaises(DriverMappingError) as raised:
                use_case.measure_all_frequencies()

        self.assertIn("下界", str(raised.exception))
        self.assertEqual(recorder.partials, [])
        self.assertEqual(len(recorder.failed), 1)
        self.assertIn("下界", recorder.failed[0][1])

    def test_cable_waiting_boundary_failures_still_close_owned_port(self):
        from unittest.mock import patch

        from application.measurements import CableLossUseCase
        from tests.test_cable_loss_use_case import _request as cable_request

        class FailingSink:
            def publish(self, event):
                raise RuntimeError("checkpoint sink failed")

        for boundary in ("checkpoint", "dto", "callback"):
            with self.subTest(boundary=boundary):
                instrument = _FailingCleanupInstrument()
                request = cable_request(instrument, events=FailingSink())
                use_case = CableLossUseCase(request, sleep_fn=lambda _: None)
                if boundary == "callback":
                    request = cable_request(instrument)

                    def fail_callback(_prompt):
                        raise RuntimeError("callback failed")

                    use_case = CableLossUseCase(request, sleep_fn=lambda _: None)
                    use_case.set_step_pause_callback(fail_callback)
                if boundary == "dto":
                    with patch(
                        "application.measurements.cable_loss.CableLossMeasurementResult.from_service_payload",
                        side_effect=RuntimeError("dto failed"),
                    ):
                        with self.assertRaises(RuntimeError):
                            use_case.measure_all_frequencies()
                else:
                    with self.assertRaises(RuntimeError):
                        use_case.measure_all_frequencies()
                self.assertEqual(instrument.close_calls, 1)
                self.assertTrue(use_case.last_cleanup_record.succeeded)
                self.assertEqual(use_case.stage_recorder.failed_cleanup[0][1].state.value, "succeeded")

    def test_three_use_cases_keep_cancelled_terminal_with_all_secondary_failures(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                token = CancellationToken()
                instrument = _FailingCleanupInstrument(
                    cancel=True,
                    cancel_at=4 if stage == "cable_loss" else None,
                    cancel_frequency=(
                        2.0 if stage in ("driver_mapping", "amplifier") else None
                    ),
                    rf_error=RuntimeError("rf off failed"),
                )
                instrument.token = token
                recorder = _FailingPartialRecorder(f"run-{stage}")
                record = _failed_record()
                if stage == "cable_loss":
                    from application.measurements import CableLossUseCase
                    from tests.test_cable_loss_use_case import _request as cable_request

                    request = cable_request(
                        instrument,
                        token=token,
                        recorder=recorder,
                        frequencies=(1.0, 2.0),
                        safety_cleanup=RecordingSafetyCleanup(record=record),
                    )
                    use_case = CableLossUseCase(request, sleep_fn=lambda _: None)
                elif stage == "driver_mapping":
                    from application.measurements import DriverPowerMappingUseCase
                    from tests.test_driver_mapping_use_case import _request as mapping_request

                    request = replace(
                        mapping_request(
                            instrument,
                            token=token,
                            recorder=recorder,
                            frequencies=(1.0, 2.0),
                            loss_data={"cable_losses": {
                                "1.0": {"cable2": 0.0},
                                "2.0": {"cable2": 0.0},
                            }},
                        ),
                        safety_cleanup=RecordingSafetyCleanup(record=record),
                    )
                    use_case = DriverPowerMappingUseCase(request, sleep_fn=lambda _: None)
                else:
                    from application.measurements import AmplifierMeasurementUseCase
                    from tests.test_amplifier_use_case import _request as amplifier_request

                    inputs = replace(
                        amplifier_inputs(),
                        frequencies=(Frequency.from_ghz(1.0), Frequency.from_ghz(2.0)),
                    )
                    losses = _losses()
                    request = replace(
                        amplifier_request(
                            instrument,
                            token=token,
                            recorder=recorder,
                            reader=MappingInputReader(cable_loss={"cable_losses": losses}),
                        ),
                        inputs=inputs,
                        safety_cleanup=RecordingSafetyCleanup(record=record),
                    )
                    use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)

                if stage == "cable_loss":
                    use_case.measure_all_frequencies()
                with self.assertRaises(MeasurementCancelled) as raised:
                    if stage == "cable_loss":
                        use_case.continue_to_step2()
                    else:
                        use_case.measure_all_frequencies()

                self.assertIsInstance(
                    getattr(raised.exception, "partial_result_error", None),
                    RuntimeError,
                    stage,
                )
                self.assertIn("部分结果保存失败", recorder.cancelled[0][1])
                self.assertEqual(recorder.failed, [])
                self.assertEqual(len(recorder.cancelled), 1)
                self.assertEqual(recorder.cancelled_cleanup[0][0], recorder.cancelled[0][0])
                facts = recorder.cancelled_cleanup[0][1]
                self.assertEqual(facts.state.value, "failed")
                self.assertTrue(any("rf off failed" in error for error in facts.errors))
                self.assertTrue(
                    any("resource close failed" in error for error in facts.errors)
                )
                self.assertIs(
                    getattr(raised.exception, "cleanup_record", None), record
                )
                self.assertIsNone(use_case.last_partial_result)


if __name__ == "__main__":
    unittest.main()
