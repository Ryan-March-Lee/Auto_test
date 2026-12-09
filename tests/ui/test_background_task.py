"""最小后台执行器：真实线程、generation 身份与有界关窗。"""

import os
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

from presentation.qt.background_task import BackgroundTaskRunner
from tests.support.background_task_controls import pump_until
from tests.support.qt_cleanup import flush_deferred_deletes


class BackgroundTaskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_work_runs_off_gui_thread_and_gui_keeps_running(self):
        runner = BackgroundTaskRunner()
        self.addCleanup(runner.shutdown)
        started, release = threading.Event(), threading.Event()
        results = []
        ticks = []

        def work():
            started.set()
            release.wait(3000)
            return QThread.currentThread()

        generation = runner.submit(work, results.append)
        self.assertIsNotNone(generation)
        self.assertTrue(started.wait(1000))
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, lambda: ticks.append(True))
        self.assertTrue(pump_until(lambda: bool(ticks)))
        self.assertFalse(results)
        release.set()
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertEqual(len(results), 1)
        self.assertIsNot(results[0], QThread.currentThread())

    def test_exception_and_success_are_delivered(self):
        runner = BackgroundTaskRunner()
        self.addCleanup(runner.shutdown)
        errors = []
        values = []
        self.assertIsNotNone(runner.submit(lambda: 7, values.append))
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertEqual(values, [7])
        self.assertIsNotNone(runner.submit(lambda: (_ for _ in ()).throw(ValueError("坏")), values.append, errors.append))
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)

    def test_all_ordinary_exceptions_are_delivered_and_runner_can_be_reused(self):
        runner = BackgroundTaskRunner()
        self.addCleanup(runner.shutdown)

        class ServiceFailure(Exception):
            pass

        for failure in (KeyError("missing"), ServiceFailure("service failed")):
            with self.subTest(error=type(failure).__name__):
                errors = []
                values = []
                runner.submit(
                    lambda error=failure: (_ for _ in ()).throw(error),
                    values.append,
                    errors.append,
                )
                self.assertTrue(pump_until(lambda: not runner.busy))
                self.assertEqual(values, [])
                self.assertEqual(errors, [failure])
                self.assertIsNone(runner._thread)
                self.assertEqual(runner._callbacks, {})

        values = []
        runner.submit(lambda: "recovered", values.append)
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertEqual(values, ["recovered"])

    def test_busy_rejects_second_submission(self):
        runner = BackgroundTaskRunner()
        self.addCleanup(runner.shutdown)
        release = threading.Event()
        started = threading.Event()
        called = []

        def work():
            started.set()
            release.wait(3000)
            return "first"

        runner.submit(work, called.append)
        self.assertTrue(started.wait(1000))
        self.assertIsNone(runner.submit(lambda: called.append(True), called.append))
        release.set()
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertEqual(called, ["first"])

    def test_cancel_discards_result_and_runner_can_be_reused(self):
        runner = BackgroundTaskRunner()
        self.addCleanup(runner.shutdown)
        release = threading.Event()
        started = threading.Event()
        called = []

        def work():
            started.set()
            release.wait(3000)
            return "old"

        runner.submit(work, called.append)
        self.assertTrue(started.wait(1000))
        runner.cancel()
        release.set()
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertEqual(called, [])
        runner.submit(lambda: "new", called.append)
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertEqual(called, ["new"])

    def test_shutdown_timeout_retains_reference_and_retry_succeeds(self):
        runner = BackgroundTaskRunner()
        started, release = threading.Event(), threading.Event()

        def work():
            started.set()
            release.wait(3000)

        runner.submit(work, lambda _value: None)
        self.assertTrue(started.wait(1000))
        thread = runner._thread
        self.assertFalse(runner.shutdown(1))
        self.assertIs(runner._thread, thread)
        release.set()
        self.assertTrue(pump_until(lambda: not runner.busy or runner.shutdown(1000)))

    def test_start_failure_clears_references_and_releases_busy_ui(self):
        runner = BackgroundTaskRunner()
        finished = []
        with patch("presentation.qt.background_task._TaskThread.start", side_effect=RuntimeError("no thread")):
            generation = runner.submit(lambda: None, lambda _value: None,
                                       on_finished=lambda: finished.append(True))
        self.assertIsNone(generation)
        self.assertFalse(runner.busy)
        self.assertIsNone(runner._thread)
        self.assertEqual(runner._callbacks, {})
        self.assertEqual(finished, [True])

    def test_shutdown_timeout_discards_all_late_signal_delivery(self):
        runner = BackgroundTaskRunner()
        started, release = threading.Event(), threading.Event()
        delivered = []

        def work():
            started.set()
            release.wait(3000)
            raise ValueError("late")

        runner.submit(work, lambda value: delivered.append(("success", value)),
                      lambda error: delivered.append(("error", error)),
                      lambda: delivered.append(("finished", None)))
        self.assertTrue(started.wait(1000))
        thread = runner._thread
        self.assertFalse(runner.shutdown(1))
        self.assertIs(runner._thread, thread)
        release.set()
        self.assertTrue(pump_until(lambda: not thread.isRunning()))
        self.app.processEvents()
        self.assertEqual(delivered, [])
        self.assertTrue(runner.shutdown(1000))
        self.assertFalse(runner.busy)

    def test_finished_callback_failure_still_releases_thread(self):
        runner = BackgroundTaskRunner()
        self.addCleanup(runner.shutdown)

        def finished():
            raise RuntimeError("callback failed")

        runner.submit(lambda: None, lambda _value: None, on_finished=finished)
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertIsNone(runner._thread)
        self.assertEqual(runner._callbacks, {})

    def test_shutdown_deletes_finished_thread_after_deferred_delete(self):
        runner = BackgroundTaskRunner()
        runner.submit(lambda: None, lambda _value: None)
        self.assertTrue(pump_until(lambda: not runner.busy))
        flush_deferred_deletes()
        self.assertIsNone(runner._thread)


if __name__ == "__main__":
    unittest.main()
