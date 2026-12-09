"""最小后台执行器：真实线程、generation 身份与有界关窗。"""

import os
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from presentation.qt.background_task import BackgroundTaskRunner
from tests.support.background_task_controls import pump_until
from tests.support.qt_cleanup import flush_deferred_deletes


class BackgroundTaskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _cleanup_runner(self, runner, release=None):
        if release is not None:
            release.set()
        if not pump_until(lambda: not runner.busy, timeout_ms=3000):
            raise AssertionError("后台测试任务未在有界时间内退出")
        self.assertTrue(runner.shutdown(1000))

    def test_work_and_all_callbacks_run_on_their_assigned_threads(self):
        runner = BackgroundTaskRunner()
        started, release = threading.Event(), threading.Event()
        self.addCleanup(self._cleanup_runner, runner, release)
        work_threads = []
        success_threads = []
        error_threads = []
        finished_threads = []
        ticks = []

        def work():
            work_threads.append(QThread.currentThread())
            started.set()
            release.wait(3.0)
            return "value"

        def on_success(value):
            success_threads.append(QThread.currentThread())

        def on_error(error):
            error_threads.append(QThread.currentThread())

        def on_finished():
            finished_threads.append(QThread.currentThread())

        generation = runner.submit(work, on_success, on_error, on_finished)
        self.assertIsNotNone(generation)
        self.assertTrue(started.wait(1.0))
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, lambda: ticks.append(True))
        self.assertTrue(pump_until(lambda: bool(ticks)))
        self.assertFalse(success_threads)
        release.set()
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertEqual(len(work_threads), 1)
        self.assertIsNot(work_threads[0], self.app.thread())
        self.assertEqual(success_threads, [self.app.thread()])
        self.assertEqual(finished_threads, [self.app.thread()])
        self.assertEqual(error_threads, [])

        self.assertIsNotNone(runner.submit(
            lambda: (_ for _ in ()).throw(ValueError("bad")),
            on_success, on_error, on_finished,
        ))
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertEqual(error_threads, [self.app.thread()])
        self.assertEqual(finished_threads, [self.app.thread()] * 2)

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
            release.wait(3.0)
            return "first"

        runner.submit(work, called.append)
        self.assertTrue(started.wait(1.0))
        self.addCleanup(release.set)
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
            release.wait(3.0)
            return "old"

        runner.submit(work, called.append)
        self.assertTrue(started.wait(1.0))
        self.addCleanup(release.set)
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
            release.wait(3.0)

        runner.submit(work, lambda _value: None)
        self.assertTrue(started.wait(1.0))
        self.addCleanup(release.set)
        thread = runner._thread
        self.assertFalse(runner.shutdown(1))
        self.assertIs(runner._thread, thread)
        self.assertTrue(isValid(thread))
        release.set()
        self.assertTrue(pump_until(lambda: not thread.isRunning()))
        self.assertTrue(isValid(thread), "线程退出后、shutdown 清理前不得删除")
        self.assertTrue(runner.shutdown(1000))
        flush_deferred_deletes()
        self.assertFalse(isValid(thread), "shutdown 必须安排并交付 DeferredDelete")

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
            release.wait(3.0)
            raise ValueError("late")

        runner.submit(work, lambda value: delivered.append(("success", value)),
                      lambda error: delivered.append(("error", error)),
                      lambda: delivered.append(("finished", None)))
        self.assertTrue(started.wait(1.0))
        self.addCleanup(release.set)
        thread = runner._thread
        self.assertFalse(runner.shutdown(1))
        self.assertIs(runner._thread, thread)
        release.set()
        self.assertTrue(pump_until(lambda: not thread.isRunning()))
        self.app.processEvents()
        self.assertEqual(delivered, [])
        self.assertTrue(runner.shutdown(1000))
        self.assertFalse(runner.busy)
        flush_deferred_deletes()
        self.assertFalse(isValid(thread))

    def test_finished_callback_failure_still_releases_thread(self):
        runner = BackgroundTaskRunner()
        self.addCleanup(runner.shutdown)

        def finished():
            raise RuntimeError("callback failed")

        runner.submit(lambda: None, lambda _value: None, on_finished=finished)
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertIsNone(runner._thread)
        self.assertEqual(runner._callbacks, {})

    def test_normal_completion_deletes_finished_thread_after_deferred_delete(self):
        runner = BackgroundTaskRunner()
        self.addCleanup(runner.shutdown)
        threads = []
        runner.submit(lambda: threads.append(QThread.currentThread()), lambda _value: None)
        self.assertTrue(pump_until(lambda: not runner.busy))
        self.assertIsNone(runner._thread)
        self.assertEqual(runner._callbacks, {})
        thread = threads[0]
        flush_deferred_deletes()
        self.assertFalse(isValid(thread), "正常完成必须真正销毁 QThread")

    def test_shutdown_deletes_finished_thread_after_deferred_delete(self):
        runner = BackgroundTaskRunner()
        started, release = threading.Event(), threading.Event()

        def work():
            started.set()
            release.wait(3.0)

        runner.submit(work, lambda _value: None)
        self.assertTrue(started.wait(1.0))
        self.addCleanup(release.set)
        thread = runner._thread
        release.set()
        # 有意在 GUI 线程做有界等待，保持 finished 回调仍排队，由 shutdown
        # 而非正常完成路径收尾；此时不能泵事件，否则执行器会先自行清理。
        self.assertTrue(thread.wait(1000))
        self.assertTrue(runner.shutdown(1000))
        self.assertIsNone(runner._thread)
        self.assertTrue(isValid(thread), "shutdown 只安排删除，尚未交付 DeferredDelete")
        flush_deferred_deletes()
        self.assertFalse(isValid(thread), "shutdown 后必须真正销毁 QThread")


if __name__ == "__main__":
    unittest.main()
