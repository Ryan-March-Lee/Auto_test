"""真实 QThread 下三类测量 worker 的停止终态与 controller 收敛契约。"""

import threading
import time
import unittest

from PySide6.QtCore import QCoreApplication

from application.ports.cancellation import MeasurementCancelled
from presentation.qt.measurement_controller import MeasurementController
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus
from presentation.qt.workers import AmplifierWorker, CableLossWorker, DriverMappingWorker
from tests.contract_doubles import contract_run
from tests.support.qt_cleanup import flush_deferred_deletes


class _BlockingCancellationService:
    def __init__(self):
        self.last_result = None
        self.last_partial_result = {"status": "cancelled", "partial": True}
        self.token = None
        self.measure_entered = threading.Event()
        self.cleanup_entered = threading.Event()
        self.cleanup_release = threading.Event()
        self.measure_calls = 0
        self.cleanup_calls = 0
        self.cleanup_threads = []

    def set_step_pause_callback(self, _callback):
        pass

    def measure_all_frequencies(self):
        self.measure_calls += 1
        self.measure_entered.set()
        try:
            while True:
                self.token.wait(1)
        except MeasurementCancelled:
            self.cleanup_calls += 1
            self.cleanup_threads.append(threading.get_ident())
            self.cleanup_entered.set()
            if not self.cleanup_release.wait(5):
                raise RuntimeError("测试未释放清理边界")
            raise

    def finish_pending_stop(self):
        raise AssertionError("取消应在 measure_all_frequencies 的安全边界完成")


class MeasurementWorkerStopTerminalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QCoreApplication.instance() or QCoreApplication([])

    def _exercise(self, worker_type, kind, *, stop_during_construction):
        gui_thread = threading.get_ident()
        service = _BlockingCancellationService()
        construction_entered = threading.Event()
        construction_release = threading.Event()
        if not stop_during_construction:
            construction_release.set()

        def factory(*_args, **kwargs):
            service.token = kwargs["cancellation_token"]
            construction_entered.set()
            if not construction_release.wait(5):
                raise RuntimeError("测试未释放构造边界")
            return service

        worker = worker_type(
            prepared_run=contract_run(),
            measurement_factory=factory,
        )
        controller = MeasurementController(
            {kind: lambda *_args, **_kwargs: worker},
            lambda: "config.json",
        )
        events = []
        completions = []
        controller.signals.result.connect(lambda value: events.append(("result", value)))
        controller.signals.stopped.connect(lambda reason: events.append(("stopped", reason)))
        controller.signals.error.connect(lambda text: events.append(("error", text)))
        controller.signals.thread_finished.connect(
            lambda: completions.append(controller.current_worker)
        )

        start = {
            MeasurementKind.CABLE_LOSS: controller.start_cable_loss,
            MeasurementKind.DRIVER_MAPPING: controller.start_driver_mapping,
            MeasurementKind.AMPLIFIER: controller.start_amplifier,
        }[kind]
        try:
            self.assertTrue(start(MeasurementCommand("config.json", contract_run())))
            self.assertTrue(construction_entered.wait(1))
            if stop_during_construction:
                self.assertTrue(controller.stop())
                self.assertIs(controller.state.status, MeasurementStatus.STOPPING)
                self.assertIs(controller.current_worker, worker)
                self.assertEqual(events, [])
                construction_release.set()
                self.assertTrue(service.measure_entered.wait(1))
            else:
                self.assertTrue(service.measure_entered.wait(1))
                self.assertTrue(controller.stop())

            self.assertTrue(service.cleanup_entered.wait(1))
            self.assertIs(controller.state.status, MeasurementStatus.STOPPING)
            self.assertIs(controller.current_worker, worker)
            self.assertEqual(events, [])
            self.assertEqual(service.cleanup_calls, 1)
            self.assertNotEqual(service.cleanup_threads[0], gui_thread)

            service.cleanup_release.set()
            deadline = time.monotonic() + 3
            while controller.is_busy and time.monotonic() < deadline:
                QCoreApplication.processEvents()
                time.sleep(0.01)

            self.assertFalse(controller.is_busy)
            self.assertIsNone(controller.current_worker)
            self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
            self.assertEqual(service.measure_calls, 1)
            self.assertEqual(service.cleanup_calls, 1)
            self.assertEqual(
                [name for name, _value in events],
                ["result", "stopped"],
            )
            self.assertEqual(dict(events[0][1].value), service.last_partial_result)
            self.assertIs(events[0][1].kind, kind)
            self.assertEqual(events[1][1], "用户停止")
            self.assertEqual(completions, [None])
        finally:
            construction_release.set()
            service.cleanup_release.set()
            controller.shutdown(5000)
            QCoreApplication.processEvents()
            flush_deferred_deletes()

    def test_stop_during_construction_finishes_in_worker_before_stopped(self):
        for worker_type, kind in (
            (CableLossWorker, MeasurementKind.CABLE_LOSS),
            (DriverMappingWorker, MeasurementKind.DRIVER_MAPPING),
            (AmplifierWorker, MeasurementKind.AMPLIFIER),
        ):
            with self.subTest(worker=worker_type.__name__):
                self._exercise(
                    worker_type,
                    kind,
                    stop_during_construction=True,
                )

    def test_stop_during_measurement_finishes_in_worker_before_stopped(self):
        for worker_type, kind in (
            (CableLossWorker, MeasurementKind.CABLE_LOSS),
            (DriverMappingWorker, MeasurementKind.DRIVER_MAPPING),
            (AmplifierWorker, MeasurementKind.AMPLIFIER),
        ):
            with self.subTest(worker=worker_type.__name__):
                self._exercise(
                    worker_type,
                    kind,
                    stop_during_construction=False,
                )


if __name__ == "__main__":
    unittest.main()
