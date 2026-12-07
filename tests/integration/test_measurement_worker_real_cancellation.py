"""E3：驱动映射/功放真实用例在 worker 内完成安全清理与 cancelled 记账。"""

import threading
import time
import unittest
from dataclasses import replace

from PySide6.QtCore import QCoreApplication

from instrument.flow.cleanup import SafetyCleanupAdapter
from presentation.qt.measurement_controller import MeasurementController
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus
from presentation.qt.workers import AmplifierWorker, DriverMappingWorker
from tests.contract_doubles import contract_run
from tests.support.qt_cleanup import flush_deferred_deletes
from tests.test_measurement_timing import _CASES, _request


class MeasurementWorkerRealCancellationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_real_use_case_cleanup_and_accounting_finish_before_stopped(self):
        cases = (
            (_CASES[1], DriverMappingWorker, MeasurementKind.DRIVER_MAPPING,
             "create_driver_mapping_measurement"),
            (_CASES[2], AmplifierWorker, MeasurementKind.AMPLIFIER,
             "create_amplifier_measurement"),
        )
        for case, worker_type, kind, _factory_name in cases:
            with self.subTest(kind=kind.value):
                request = _request(case, 0.0)
                instrument = request.measurement_port
                instrument.close_all = lambda **_kwargs: []
                measurement_entered = threading.Event()
                measurement_release = threading.Event()
                entered = threading.Event()
                release = threading.Event()
                cleanup_threads = []
                original_measure = instrument.measure_power_with_average

                def blocking_measure():
                    measurement_entered.set()
                    if not measurement_release.wait(5):
                        raise RuntimeError("测试未释放测量边界")
                    return original_measure()

                instrument.measure_power_with_average = blocking_measure

                def blocking_rf_off():
                    cleanup_threads.append(threading.get_ident())
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("测试未释放清理边界")

                instrument.rf_output_off = blocking_rf_off

                def factory(*_args, cancellation_token=None, **_kwargs):
                    return case[1](
                        replace(
                            request,
                            cancellation_token=cancellation_token,
                            safety_cleanup=SafetyCleanupAdapter(instrument),
                        ),
                        sleep_fn=lambda _seconds: None,
                    )

                worker = worker_type(
                    prepared_run=contract_run(), measurement_factory=factory
                )
                controller = MeasurementController(
                    {kind: lambda *_args, **_kwargs: worker}, lambda: "config.json"
                )
                events = []
                controller.signals.result.connect(lambda value: events.append(("result", value)))
                controller.signals.stopped.connect(lambda reason: events.append(("stopped", reason)))
                controller.signals.error.connect(lambda text: events.append(("error", text)))
                try:
                    self.assertTrue(controller.start_amplifier(
                        MeasurementCommand("config.json", contract_run())
                    ) if kind is MeasurementKind.AMPLIFIER else controller.start_driver_mapping(
                        MeasurementCommand("config.json", contract_run())
                    ))
                    self.assertTrue(measurement_entered.wait(2))
                    self.assertTrue(controller.stop())
                    measurement_release.set()
                    self.assertTrue(entered.wait(2))
                    self.assertTrue(controller.is_busy)
                    self.assertIs(controller.current_worker, worker)
                    self.assertIs(controller.state.status, MeasurementStatus.STOPPING)
                    self.assertEqual(events, [])
                    release.set()
                    deadline = time.monotonic() + 3
                    while controller.is_busy and time.monotonic() < deadline:
                        self.app.processEvents()
                        time.sleep(0.01)
                    self.assertFalse(controller.is_busy)
                    self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
                    self.assertIn("stopped", [name for name, _value in events])
                    self.assertEqual([name for name, _value in events][-1], "stopped")
                    self.assertNotIn("error", [name for name, _value in events])
                    self.assertEqual(len(cleanup_threads), 1)
                    self.assertNotEqual(cleanup_threads[0], threading.get_ident())
                    self.assertEqual(request.stage_recorder.cancelled, [(case[0], "用户停止")])
                    self.assertEqual(len(request.stage_recorder.cancelled_cleanup), 1)
                    self.assertEqual(
                        request.stage_recorder.cancelled_cleanup[0][1].state.value,
                        "succeeded",
                    )
                finally:
                    measurement_release.set()
                    release.set()
                    controller.shutdown(5000)
                    self.app.processEvents()
                    flush_deferred_deletes()


if __name__ == "__main__":
    unittest.main()
