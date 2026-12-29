"""稳定时间配置的单元测试：默认值、覆盖、非法值与阶段隔离。"""

from __future__ import annotations

import unittest
from pathlib import Path
from queue import Queue
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.dto import (
    AmplifierCalibrationInputs,
    AmplifierMeasurementRequest,
    CableLossMeasurementRequest,
    DriverPowerMappingRequest,
)
from application.measurements.amplifier_test import AmplifierMeasurementUseCase
from application.measurements.cable_loss import CableLossUseCase
from application.measurements.driver_mapping import DriverPowerMappingUseCase
from application.measurements.timing import (
    DEFAULT_AMPLIFIER_SETTLE_DELAY_S,
    DEFAULT_CABLE_LOSS_SETTLE_DELAY_S,
    DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S,
    MAX_SETTLE_DELAY_S,
    settle_delay_from_config,
    settle_delay_seconds,
)
from application.ports.stage_result_repository import StageResultReference
from domain.configuration.document import RunConfiguration
from domain.configuration.mapping import RunResourceMapping
from domain.configuration.plan import TestPlan
from domain.run.models import STAGE_AMPLIFIER, STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING
from tests.contract_doubles import MappingInputReader, RecordingStageRecorder, amplifier_inputs
from tests.fakes import MainAmplifierPowerTestDouble
from tests.fakes import safety_cleanup_for


_UNSET = object()


def _configuration(delay=_UNSET):
    return RunConfiguration(
        TestPlan(
            frequencies=[1.0],
            start_power=-20.0,
            stop_power=-20.0,
            power_step=1.0,
            attenuator_value=0.0,
            max_input_power=100.0,
            driver_gain_estimate_db=1.0,
            driver_max_input_power=20.0,
            other_parameters={} if delay is _UNSET else {"settle_delay_s": delay},
        ),
        RunResourceMapping(),
    )


class _Instrument(MainAmplifierPowerTestDouble):
    def __init__(self, stage):
        self.stage = stage
        self.events = []
        self.power = 0.0

    def set_frequency(self, frequency):
        self.events.append(("frequency", frequency))

    def set_center_frequency(self, frequency):
        self.events.append(("analyzer_frequency", frequency))

    def set_span(self, span):
        self.events.append(("span", span))

    def set_power(self, power):
        self.power = power
        self.events.append(("power", power))

    def rf_output_on(self):
        self.events.append(("rf_on",))

    def rf_output_off(self):
        self.events.append(("rf_off",))

    def measure_power_with_average(self):
        self.events.append(("sample",))
        return -10.0 if self.stage == STAGE_CABLE_LOSS else self.power + 1.0

    def setup_driver_amplifier_power(self): pass
    def power_on_driver(self): pass
    def power_off_driver(self): pass
    def setup_dut_power(self): pass
    def power_on_sequence(self): pass
    def power_off_sequence(self): pass

    def read_voltage(self, *_):
        self.events.append(("voltage",))
        return 28.0

    def read_current(self, *_):
        self.events.append(("current",))
        return 1.0


_CASES = (
    (STAGE_CABLE_LOSS, CableLossUseCase, CableLossMeasurementRequest, 1.0),
    (STAGE_DRIVER_MAPPING, DriverPowerMappingUseCase, DriverPowerMappingRequest, 3.0),
    (STAGE_AMPLIFIER, AmplifierMeasurementUseCase, AmplifierMeasurementRequest, 3.0),
)


def _request(case, delay, token=None):
    stage, _, request_type, _ = case
    instrument = _Instrument(stage)
    recorder = RecordingStageRecorder("run-timing")
    stage_repository = Mock(spec=["save"])
    stage_repository.save.side_effect = lambda stage, result: StageResultReference(
        stage=stage,
        measurement_id=result.measurement_id,
        path=Path(stage.value) / f"{result.measurement_id}.json",
        sha256="0" * 64,
        size_bytes=1,
    )
    losses = {"cable_losses": {"1.0": dict.fromkeys(("cable1", "cable2", "cable3", "cable4"), 0.0)}}
    extra = {}
    if stage == STAGE_DRIVER_MAPPING:
        extra.update(loss_data=losses, input_reader=MappingInputReader(cable_loss=losses))
    elif stage == STAGE_AMPLIFIER:
        extra.update(
            inputs=amplifier_inputs(attenuator_db=0.0),
            calibration_inputs=AmplifierCalibrationInputs(loss_data=losses),
        )
    return request_type(
        configuration=_configuration(delay),
        context=SimpleNamespace(run_id="run-timing"),
        run_directory=Path("run-directory"),
        measurement_port=instrument,
        stage_recorder=recorder,
        stage_result_repository=stage_repository,
        result_repository=Mock(spec=["save"]),
        safety_cleanup=safety_cleanup_for(instrument),
        cancellation_token=token,
        **extra,
    )


class _Plan:
    def __init__(self, other_parameters):
        self.other_parameters = other_parameters


class _Configuration:
    def __init__(self, other_parameters):
        self.test_plan = _Plan(other_parameters)


class SettleDelayFromConfigTests(unittest.TestCase):
    """配置里的 other_parameters.settle_delay_s 覆盖阶段默认值。"""

    def test_missing_key_falls_back_to_the_stage_default(self):
        self.assertEqual(
            settle_delay_from_config(_Configuration({}), default=3.0, stage="驱动映射"),
            3.0,
        )
        self.assertEqual(
            settle_delay_from_config({}, default=1.0, stage="线损"), 1.0
        )

    def test_configured_value_overrides_the_default(self):
        self.assertEqual(
            settle_delay_from_config(
                _Configuration({"settle_delay_s": 8}), default=3.0, stage="主功放"
            ),
            8.0,
        )

    def test_mapping_configuration_is_accepted_too(self):
        """服务层映射配置同样读 other_parameters 子对象。"""
        self.assertEqual(
            settle_delay_from_config(
                {"other_parameters": {"settle_delay_s": 0}, },
                default=DEFAULT_CABLE_LOSS_SETTLE_DELAY_S,
                stage="线损",
            ),
            0.0,
        )

    def test_zero_is_allowed_and_means_no_extra_wait(self):
        self.assertEqual(
            settle_delay_from_config(
                _Configuration({"settle_delay_s": 0.0}), default=3.0, stage="主功放"
            ),
            0.0,
        )

    def test_configuration_without_a_test_plan_is_treated_as_unconfigured(self):
        self.assertEqual(
            settle_delay_from_config(object(), default=2.0, stage="主功放"), 2.0
        )

    def test_invalid_values_fail_before_any_instrument_action(self):
        for value in (-1.0, float("nan"), float("inf"), MAX_SETTLE_DELAY_S + 1.0, 10**400):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    settle_delay_from_config(
                        _Configuration({"settle_delay_s": value}),
                        default=3.0,
                        stage="主功放",
                    )
        for value in ("8", None, True, [8]):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    settle_delay_from_config(
                        _Configuration({"settle_delay_s": value}),
                        default=3.0,
                        stage="主功放",
                    )

    def test_upper_bound_is_inclusive(self):
        self.assertEqual(
            settle_delay_seconds(MAX_SETTLE_DELAY_S, default=3.0, stage="主功放"),
            MAX_SETTLE_DELAY_S,
        )

    def test_stage_defaults_preserve_formal_measurement_behavior(self):
        self.assertEqual(DEFAULT_CABLE_LOSS_SETTLE_DELAY_S, 1.0)
        self.assertEqual(DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S, 3.0)
        self.assertEqual(DEFAULT_AMPLIFIER_SETTLE_DELAY_S, 3.0)

    def test_real_test_plan_other_parameters_are_read(self):
        """正式 TestPlan 的 other_parameters 与映射配置走同一个读取入口。"""
        plan = TestPlan.from_dict({"other_parameters": {"settle_delay_s": 6.0}})
        self.assertEqual(
            settle_delay_from_config(plan, default=3.0, stage="主功放"), 6.0
        )
        self.assertEqual(
            settle_delay_from_config(TestPlan.from_dict({}), default=1.0, stage="线损"),
            1.0,
        )


class MeasurementSettleTimingTests(unittest.TestCase):
    def test_all_stages_use_300_khz_span_before_rf(self):
        for case in _CASES:
            stage, use_case_type, _, _ = case
            with self.subTest(stage=stage):
                request = _request(case, 0.0)
                use_case = use_case_type(request, sleep_fn=lambda _: None)
                use_case.measure_all_frequencies()
                if stage == STAGE_CABLE_LOSS:
                    use_case.continue_to_step2()
                events = request.measurement_port.events
                self.assertEqual(
                    [events[index - 1] for index, event in enumerate(events) if event == ("rf_on",)],
                    [("span", 0.3)] * (2 if stage == STAGE_CABLE_LOSS else 1),
                )

    def test_all_stages_wait_once_per_sample_with_formal_default_and_override(self):
        for case in _CASES:
            stage, use_case_type, _, default = case
            for value in (_UNSET, 0.0, 4.5):
                with self.subTest(stage=stage, override=value):
                    request = _request(case, value)
                    events = request.measurement_port.events
                    use_case = use_case_type(
                        request, sleep_fn=lambda seconds: events.append(("wait", seconds))
                    )
                    use_case.measure_all_frequencies()
                    if stage == STAGE_CABLE_LOSS:
                        use_case.continue_to_step2()
                    delay = default if value is _UNSET else value
                    rf_on = False
                    samples = 0
                    waits = 0
                    for index, event in enumerate(events):
                        if event == ("rf_on",):
                            rf_on = True
                        elif event == ("rf_off",):
                            rf_on = False
                        elif event[0] == "wait" and rf_on:
                            waits += 1
                        elif event == ("sample",):
                            self.assertTrue(rf_on)
                            self.assertEqual(events[index - 1], ("wait", delay))
                            self.assertIn(events[index - 2][0], ("power", "rf_on"))
                            samples += 1
                    self.assertGreater(samples, 0)
                    self.assertEqual(waits, samples)
                    self.assertFalse(rf_on)
                    request.stage_result_repository.save.assert_called_once()

    def test_invalid_configuration_is_rejected_before_hardware(self):
        for case in _CASES:
            with self.subTest(stage=case[0]):
                request = _request(case, 61)
                with self.assertRaisesRegex(ValueError, "settle_delay_s.*0.*60"):
                    case[1](request)
                self.assertEqual(request.measurement_port.events, [])
                self.assertEqual(request.stage_recorder.started, [])

    def test_cancellation_during_virtual_wait_does_not_read_or_save(self):
        for case in _CASES:
            stage, use_case_type, _, _ = case
            with self.subTest(stage=stage):
                token = CancellationToken()
                request = _request(case, 4.5, token)
                events = request.measurement_port.events

                def stop_during_wait(seconds):
                    events.append(("wait", seconds))
                    if seconds == 4.5:
                        token.request_stop(reason="settling cancelled")

                use_case = use_case_type(request, sleep_fn=stop_during_wait)
                with self.assertRaisesRegex(MeasurementCancelled, "settling cancelled"):
                    use_case.measure_all_frequencies()
                self.assertEqual(events.count(("wait", 4.5)), 1)
                wait_index = events.index(("wait", 4.5))
                self.assertIn(("rf_on",), events[:wait_index])
                self.assertIn(("rf_off",), events[wait_index + 1:])
                self.assertTrue({("sample",), ("voltage",), ("current",)}.isdisjoint(events))
                self.assertEqual(request.stage_recorder.partials, [])
                self.assertEqual(request.stage_recorder.completed, [])
                self.assertEqual(request.stage_recorder.cancelled, [(stage, "settling cancelled")])
                request.stage_result_repository.save.assert_not_called()
                request.result_repository.save.assert_not_called()

    def test_stop_wakes_a_production_wait_without_sampling(self):
        waiting = Event()
        outcome = Queue()

        class ObservedToken(CancellationToken):
            def wait(self, timeout):
                waiting.set()
                super().wait(timeout)

        token = ObservedToken()
        request = _request(_CASES[0], MAX_SETTLE_DELAY_S, token)
        use_case = CableLossUseCase(request)

        def measure():
            try:
                outcome.put(use_case.measure_all_frequencies())
            except Exception as error:
                outcome.put(error)

        worker = Thread(target=measure, daemon=True)
        worker.start()
        try:
            self.assertTrue(waiting.wait(2), "生产入口未进入可取消等待")
        finally:
            use_case.stop_measurement()
        self.assertIsInstance(outcome.get(timeout=2), MeasurementCancelled)
        worker.join(timeout=2)
        self.assertIn(("rf_off",), request.measurement_port.events)
        self.assertNotIn(("sample",), request.measurement_port.events)
        request.stage_result_repository.save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
