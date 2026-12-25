import unittest

from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.errors import MeasurementError
from application.measurements.cable_loss_service import (
    CABLE_LOSS_GAIN_TOLERANCE_DB,
    CABLE_LOSS_MAX_LOSS_DB,
    CableLossService,
    _cable_loss_from_reading,
)
from application.ports.measurement_session import CleanupStepStatus
from application.dto.measurement_events import CheckpointEvent, RealtimeDataEvent
from tests.fakes import RecordingSafetyCleanup, safety_cleanup_for


class _Instrument:
    def __init__(self):
        self.measured = 0

    def set_frequency(self, frequency):
        pass

    def set_power(self, power):
        pass

    def rf_output_on(self):
        pass

    def set_center_frequency(self, frequency):
        pass

    def set_span(self, span):
        pass

    def measure_power_with_average(self):
        self.measured += 1
        return -10.0

    def rf_output_off(self):
        pass

    def close_all(self, close_rf=False):
        return []


class _Events:
    def __init__(self):
        self.events = []

    def publish(self, event):
        self.events.append(event)


class _RecordingInstrument:
    """按调用顺序记录动作，用于核对“先配置频谱仪、后开 RF”的时序。"""

    signal_gen = object()

    def __init__(self, readings=(-10.0,)):
        self.operations = []
        self.readings = list(readings)

    def set_frequency(self, frequency):
        self.operations.append(("set_frequency", frequency))

    def set_power(self, power):
        self.operations.append(("set_power", power))

    def rf_output_on(self):
        self.operations.append(("rf_output_on",))

    def rf_output_off(self):
        self.operations.append(("rf_output_off",))

    def set_center_frequency(self, frequency):
        self.operations.append(("set_center_frequency", frequency))

    def set_span(self, span):
        self.operations.append(("set_span", span))

    def measure_power_with_average(self):
        self.operations.append(("measure_power",))
        value = self.readings.pop(0) if self.readings else -10.0
        if isinstance(value, BaseException):
            raise value
        return value

    def close_all(self, close_rf=False):
        return []


class CableLossServiceTimingTests(unittest.TestCase):
    """线损读数的时序：频谱仪必须先配置到本次频点，再打开 RF。"""

    def _measure_once(self, instrument):
        service = CableLossService(
            {"test_frequencies": [1.0]},
            instrument,
            run_id="run-cable-loss-timing",
            safety_cleanup=safety_cleanup_for(instrument),
            sleep_fn=lambda seconds: instrument.operations.append(("settle", seconds)),
        )
        return service.measure_path_loss(1.0)

    def test_analyzer_is_configured_before_rf_is_enabled(self):
        instrument = _RecordingInstrument()
        self._measure_once(instrument)
        operations = [name for name, *_ in instrument.operations]
        self.assertLess(
            operations.index("set_center_frequency"),
            operations.index("rf_output_on"),
            "中心频率必须在 RF 打开之前写入，否则 marker 会停在旧轨迹上",
        )
        self.assertLess(operations.index("set_span"), operations.index("rf_output_on"))

    def test_settle_wait_happens_before_the_reading(self):
        instrument = _RecordingInstrument()
        self._measure_once(instrument)
        self.assertEqual(
            instrument.operations[-4:],
            [("rf_output_on",), ("settle", 1.0), ("measure_power",), ("rf_output_off",)],
        )

    def test_reading_is_reported_as_loss_with_point_information(self):
        instrument = _RecordingInstrument(readings=(-1.28,))
        self.assertAlmostEqual(self._measure_once(instrument), 1.28)

    def test_noise_floor_reading_fails_instead_of_becoming_a_huge_loss(self):
        """没有信号时（现场 -85…-102 dBm 的噪声地板）必须报错，不能给出 85 dB 损耗。"""
        instrument = _RecordingInstrument(readings=(-88.0,))
        with self.assertRaisesRegex(MeasurementError, "1 GHz"):
            self._measure_once(instrument)
        self.assertIn(("rf_output_off",), instrument.operations, "失败路径仍必须关闭 RF")

    def test_gain_reading_fails_instead_of_becoming_negative_loss(self):
        instrument = _RecordingInstrument(readings=(3.0,))
        with self.assertRaisesRegex(MeasurementError, "增益"):
            self._measure_once(instrument)

    def test_reading_validation_boundaries(self):
        self.assertAlmostEqual(
            _cable_loss_from_reading(-(CABLE_LOSS_MAX_LOSS_DB), 1.0),
            CABLE_LOSS_MAX_LOSS_DB,
        )
        self.assertAlmostEqual(
            _cable_loss_from_reading(CABLE_LOSS_GAIN_TOLERANCE_DB, 1.0),
            -CABLE_LOSS_GAIN_TOLERANCE_DB,
        )
        for value in (-CABLE_LOSS_MAX_LOSS_DB - 0.5, CABLE_LOSS_GAIN_TOLERANCE_DB + 0.5):
            with self.subTest(value=value), self.assertRaises(MeasurementError):
                _cable_loss_from_reading(value, 1.0)

    def test_non_numeric_and_non_finite_readings_are_rejected(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), self.assertRaises(MeasurementError):
                _cable_loss_from_reading(value, 1.0)
        with self.assertRaises(MeasurementError):
            _cable_loss_from_reading(True, 1.0)
        with self.assertRaises(MeasurementError):
            _cable_loss_from_reading("-10", 1.0)


class CableLossServiceTests(unittest.TestCase):
    def test_path2_realtime_and_final_results_use_the_configured_topology(self):
        for driver_enabled in (True, False):
            with self.subTest(driver_enabled=driver_enabled):
                events = _Events()
                instrument = _RecordingInstrument(readings=(-2.0, -3.0))
                service = CableLossService(
                    {"test_frequencies": [1.0], "driver_enabled": driver_enabled},
                    instrument,
                    run_id="run-cable-loss",
                    safety_cleanup=safety_cleanup_for(instrument),
                    event_sink=events,
                    sleep_fn=lambda _: None,
                )
                result = service.run()
                path1 = {"cable1": 1.0, "cable2": 1.0, "total_path1": 2.0}
                extra = {"cable3": 0.5, "cable4": 0.5} if driver_enabled else {"cable4": 1.0}
                path2 = {**path1, **extra, "total_path2": 3.0}
                realtime = [event for event in events.events if isinstance(event, RealtimeDataEvent)]
                self.assertEqual([event.data["cable_losses"] for event in realtime], [path1, path2])
                self.assertEqual(result["cable_losses"], {"1.0": path2})

    def test_attenuator_configuration_is_not_required(self):
        instrument = _Instrument()
        service = CableLossService(
            {"test_frequencies": [1.0]},
            instrument,
            run_id="run-cable-loss-no-attenuator",
            safety_cleanup=safety_cleanup_for(instrument),
            sleep_fn=lambda _: None,
        )

        result = service.run()

        self.assertNotIn("attenuator_value", result)
        self.assertEqual(result["cable_losses"]["1.0"]["cable1"], 5.0)

    def test_path2_confirmation_is_not_published_again_when_continuing(self):
        events = _Events()
        instrument = _Instrument()
        service = CableLossService(
            {"test_frequencies": [1.0], "attenuator": {"type": "10dB"}},
            instrument,
            run_id="run-cable-loss",
            safety_cleanup=safety_cleanup_for(instrument),
            event_sink=events,
            sleep_fn=lambda _: None,
        )

        waiting = service.run(path2_confirmed=False)
        self.assertEqual(waiting["status"], "waiting")
        checkpoints = [event.checkpoint for event in events.events if isinstance(event, CheckpointEvent)]
        self.assertEqual(checkpoints, ["path1", "path2"])

        result = service.run(path2_confirmed=True)
        self.assertIn("cable_losses", result)
        self.assertNotIn("attenuator_value", result)
        checkpoints = [event.checkpoint for event in events.events if isinstance(event, CheckpointEvent)]
        self.assertEqual(checkpoints, ["path1", "path2"])

        realtime = [event for event in events.events if isinstance(event, RealtimeDataEvent)]
        self.assertEqual([event.data["path"] for event in realtime], [1, 2])
        # 路径1 只发布真实测得的线缆1/2；线缆3/4 等路径2 分摊，不发占位 0。
        path1_losses = realtime[0].data["cable_losses"]
        self.assertEqual(
            set(path1_losses), {"cable1", "cable2", "total_path1"}
        )
        self.assertEqual(realtime[-1].data["cable_losses"]["cable1"], 5.0)
        self.assertEqual(realtime[0].data["cable_losses"]["cable1"], 5.0)


class _CleanupObservableInstrument:
    """记录清理动作，并可在测量或关闭连接时注入失败。"""

    def __init__(self, *, close_error=None, measurement_error=None):
        self.signal_gen = object()
        self.rf_off_calls = 0
        self.close_calls = 0
        self.close_error = close_error
        self.measurement_error = measurement_error or ValueError("measurement failed")

    def set_frequency(self, frequency):
        raise self.measurement_error

    def set_power(self, power):
        pass

    def rf_output_on(self):
        pass

    def set_center_frequency(self, frequency):
        pass

    def set_span(self, span):
        pass

    def measure_power_with_average(self):
        return -10.0

    def rf_output_off(self):
        self.rf_off_calls += 1

    def close_all(self, close_rf=False):
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error
        return []


def _make_service(instrument, **kwargs):
    kwargs.setdefault("safety_cleanup", safety_cleanup_for(instrument))
    return CableLossService(
        {"test_frequencies": [1.0], "attenuator": {"type": "10dB"}},
        instrument,
        run_id="run-cable-loss",
        sleep_fn=lambda _: None,
        **kwargs,
    )


class _NormalInstrument(_Instrument):
    """可正常测量、带信号源标记并记录清理动作的仪器替身。"""

    signal_gen = object()

    def __init__(self, *, close_error=None):
        super().__init__()
        self.rf_off_calls = 0
        self.close_calls = 0
        self.close_error = close_error

    def rf_output_off(self):
        self.rf_off_calls += 1

    def close_all(self, close_rf=False):
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error
        return []


class CableLossServiceCleanupFailureTests(unittest.TestCase):
    def test_measurement_error_is_preserved_when_cleanup_succeeds(self):
        instrument = _CleanupObservableInstrument()
        with self.assertRaisesRegex(ValueError, "measurement failed"):
            _make_service(instrument).run()
        self.assertEqual(instrument.rf_off_calls, 1)
        self.assertEqual(instrument.close_calls, 1)

    def test_cleanup_failure_is_attached_without_replacing_measurement_error(self):
        primary = ValueError("measurement failed")
        instrument = _CleanupObservableInstrument(
            close_error=RuntimeError("close"), measurement_error=primary
        )
        service = _make_service(instrument)
        with self.assertRaises(ValueError) as raised:
            service.run()
        self.assertIs(raised.exception, primary)
        self.assertIs(primary.cleanup_record, service.last_cleanup_record)
        self.assertFalse(primary.cleanup_record.succeeded)
        self.assertIsInstance(primary.cleanup_error, RuntimeError)
        self.assertTrue(any("清理失败" in note for note in primary.__notes__))
        self.assertEqual(instrument.close_calls, 1)

    def test_cleanup_failure_is_attached_without_replacing_cancellation(self):
        instrument = _NormalInstrument(close_error=RuntimeError("close"))
        token = CancellationToken()
        token.request_stop(reason="用户停止")
        service = _make_service(instrument, cancellation_token=token)
        with self.assertRaises(MeasurementCancelled) as raised:
            service.run()
        self.assertEqual(raised.exception.reason, "用户停止")
        self.assertIs(raised.exception.cleanup_record, service.last_cleanup_record)
        self.assertFalse(raised.exception.cleanup_record.succeeded)

    def test_borrowed_port_is_not_closed_when_measurement_fails(self):
        instrument = _CleanupObservableInstrument()
        with self.assertRaisesRegex(ValueError, "measurement failed"):
            _make_service(instrument, owns_measurement_port=False).run()
        self.assertEqual(instrument.rf_off_calls, 1)
        self.assertEqual(instrument.close_calls, 0)


class CableLossServiceCleanupRecordTests(unittest.TestCase):
    """步骤 7：正常、停止与异常都产生结构化清理记录。"""

    def test_normal_run_records_every_cleanup_step(self):
        instrument = _NormalInstrument()
        service = _make_service(instrument)

        service.run()

        record = service.last_cleanup_record
        self.assertIsNotNone(record)
        self.assertTrue(record.succeeded)
        self.assertEqual(record.rf_output, CleanupStepStatus.PERFORMED)
        self.assertEqual(record.resources, CleanupStepStatus.PERFORMED)

    def test_measurement_error_still_produces_a_cleanup_record(self):
        instrument = _CleanupObservableInstrument()
        service = _make_service(instrument)

        with self.assertRaisesRegex(ValueError, "measurement failed"):
            service.run()

        record = service.last_cleanup_record
        self.assertIsNotNone(record)
        self.assertTrue(record.succeeded)

    def test_cleanup_failure_record_is_kept_on_the_service(self):
        instrument = _CleanupObservableInstrument(close_error=RuntimeError("close"))
        service = _make_service(instrument)

        with self.assertRaisesRegex(ValueError, "measurement failed") as raised:
            service.run()
        self.assertIs(raised.exception.cleanup_record, service.last_cleanup_record)

        record = service.last_cleanup_record
        self.assertIsNotNone(record)
        self.assertFalse(record.succeeded)
        self.assertEqual(record.resources, CleanupStepStatus.FAILED)
        self.assertIn("close", record.errors)

    def test_unknown_cleanup_failure_does_not_reuse_previous_success_record(self):
        cleanup = RecordingSafetyCleanup()
        service = _make_service(_NormalInstrument(), safety_cleanup=cleanup)
        service.run()
        previous = service.last_cleanup_record
        self.assertTrue(previous.succeeded)
        cleanup.error = RuntimeError("unexpected cleanup")
        with self.assertRaises(RuntimeError):
            service.run()
        self.assertIsNone(service.last_cleanup_record)
        self.assertIs(service.last_cleanup_error, cleanup.error)

    def test_invalid_cleanup_return_is_unknown_failure_not_a_fake_record(self):
        class InvalidCleanup(RecordingSafetyCleanup):
            def cleanup(self, *, power_cleanup=None, release_resources=True):
                return {"succeeded": True}

        service = _make_service(_NormalInstrument(), safety_cleanup=InvalidCleanup())
        with self.assertRaisesRegex(TypeError, "CleanupRecord"):
            service.run()
        self.assertIsNone(service.last_cleanup_record)
        self.assertIsInstance(service.last_cleanup_error, TypeError)

    def test_local_rf_failure_does_not_replace_measurement_error(self):
        class Instrument(_NormalInstrument):
            def set_frequency(self, frequency):
                raise ValueError("measurement failed")

            def rf_output_off(self):
                raise RuntimeError("rf off failed")

        instrument = Instrument()
        service = _make_service(instrument)
        with self.assertRaisesRegex(ValueError, "measurement failed") as raised:
            service.run()
        self.assertIsInstance(raised.exception.cleanup_error, RuntimeError)
        self.assertTrue(any("rf off failed" in note for note in raised.exception.__notes__))
        self.assertFalse(service.last_cleanup_record.succeeded)

    def test_stopped_run_still_produces_a_cleanup_record(self):
        instrument = _NormalInstrument()
        token = CancellationToken()
        token.request_stop(reason="用户停止")
        service = _make_service(instrument, cancellation_token=token)

        with self.assertRaises(MeasurementCancelled):
            service.run()

        record = service.last_cleanup_record
        self.assertIsNotNone(record)
        self.assertTrue(record.succeeded)

    def test_borrowed_port_marks_resource_release_skipped(self):
        instrument = _NormalInstrument()
        service = _make_service(instrument, owns_measurement_port=False)

        service.run()

        record = service.last_cleanup_record
        self.assertEqual(record.resources, CleanupStepStatus.SKIPPED)
        self.assertEqual(instrument.close_calls, 0)

    def test_service_stores_the_injected_cleanup_record_and_ownership_flag(self):
        cleanup = RecordingSafetyCleanup()
        service = _make_service(_Instrument(), safety_cleanup=cleanup)

        service.run()

        self.assertIs(service.last_cleanup_record, cleanup.records[0])
        self.assertTrue(service.last_cleanup_record.succeeded)
        self.assertEqual(cleanup.calls[0][1], True)


class CableLossServiceS22CompatibilityTests(unittest.TestCase):
    """S2.2 兼容边界：缺省不启用续测、S2.1 通用 checkpoint 注入语义不被改写。"""

    def _make_service(self, instrument, **kwargs):
        return CableLossService(
            {"test_frequencies": [1.0, 2.0], "driver_enabled": False},
            instrument,
            run_id="run-cable-s22",
            safety_cleanup=safety_cleanup_for(instrument),
            sleep_fn=lambda seconds: None,
            **kwargs,
        )

    def test_default_service_keeps_legacy_behavior_and_local_only_point_helper(self):
        instrument = _Instrument()
        service = self._make_service(instrument)
        self.assertFalse(service.resume_enabled)
        self.assertIsNone(service.stage_task_id)

        # 未注入 checkpoint 时 commit_path_point 只更新内存视图，不写库、返回 None。
        self.assertIsNone(service.commit_path_point("path1", 1.0, 3.0))
        self.assertEqual(service.path1_losses, {1.0: 3.0})

        # 越界读数即使直接调辅助入口也拒绝且不污染内存。
        for bad in (-1.5, 80.5, float("nan"), float("inf")):
            with self.assertRaises(MeasurementError):
                service.commit_path_point("path1", 2.0, bad)
        self.assertEqual(service.path1_losses, {1.0: 3.0})

    def test_s21_plain_checkpoint_injection_keeps_legacy_service_run(self):
        class _StubCheckpoint:
            def __init__(self):
                self.calls = []

            def commit_point(self, *args, **kwargs):
                self.calls.append((args, kwargs))
                return None

        stub = _StubCheckpoint()
        instrument = _Instrument()
        service = self._make_service(instrument, checkpoint=stub)
        self.assertIs(service.checkpoint, stub)
        self.assertFalse(service.resume_enabled, "仅注入 S2.1 适配器不应隐式改写服务 run() 语义")

        result = service.run()
        self.assertIn("cable_losses", result)
        self.assertEqual(instrument.measured, 4)
        self.assertEqual(stub.calls, [], "旧 run() 不自动向通用桩 checkpoint 发点")

    def test_stage_and_grid_identity_mismatches_fail_before_any_instrument_action(self):
        from domain.resume.models import PlannedMeasurementGrid, build_stage_task_id

        instrument = _Instrument()
        wrong_stage_sid = build_stage_task_id("run-cable-s22", "driver_mapping")
        with self.assertRaises(ValueError):
            self._make_service(instrument, stage_task_id=wrong_stage_sid)

        other_run_sid = build_stage_task_id("another-run", "cable_loss")
        with self.assertRaises(ValueError):
            self._make_service(instrument, stage_task_id=other_run_sid)

        sid = build_stage_task_id("run-cable-s22", "cable_loss")
        mismatched_grid = PlannedMeasurementGrid(
            stage_task_id=sid,
            stage="cable_loss",
            frequencies=(9.0, 10.0),
            paths=("path1", "path2"),
        )
        with self.assertRaises(ValueError):
            self._make_service(instrument, stage_task_id=sid, grid=mismatched_grid)

        self.assertEqual(instrument.measured, 0)


if __name__ == "__main__":
    unittest.main()
