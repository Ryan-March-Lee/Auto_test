import os
import unittest
from threading import Event, Thread

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThread, QTimer
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from tests.support.background_task_controls import (
    BlockingTaskControls,
    ControlledQThread,
    GuiHeartbeat,
    pump_until,
    release_and_wait,
    wait_for_thread_exit,
    wait_for_thread_start,
)
from tests.support.qt_cleanup import flush_deferred_deletes


class BackgroundTaskControlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # UI/Quick tests need a QGuiApplication, not a Core-only application.
        cls.app = QApplication.instance() or QApplication([])
        if not isinstance(cls.app, QApplication):
            raise RuntimeError("UI tests require an existing QApplication")

    def _start_thread(self, controls):
        thread = ControlledQThread(controls)
        self.addCleanup(self._cleanup_thread, thread, controls)
        thread.start()
        self.assertTrue(
            wait_for_thread_start(thread, controls),
            "worker did not start",
        )
        return thread

    def _cleanup_thread(self, thread, controls):
        if not isValid(thread):
            return
        self.assertTrue(
            release_and_wait(thread, controls),
            "worker did not exit during cleanup",
        )
        self.assertTrue(controls.finished.is_set())
        self.assertFalse(thread.isRunning())
        thread.deleteLater()
        flush_deferred_deletes()
        self.assertFalse(isValid(thread))

    def _finish_thread(self, thread, controls):
        self.assertTrue(
            release_and_wait(thread, controls),
            "worker did not exit after release",
        )
        self.assertTrue(controls.finished.is_set())
        self.assertFalse(thread.isRunning())
        thread.deleteLater()
        flush_deferred_deletes()
        self.assertFalse(isValid(thread))

    def test_blocking_controls_require_explicit_release(self):
        controls = BlockingTaskControls()
        thread = self._start_thread(controls)

        self.assertTrue(controls.started.is_set())
        self.assertFalse(controls.finished.is_set())
        self.assertFalse(controls.wait_finished(0))
        self.assertFalse(wait_for_thread_exit(thread, controls, timeout_ms=10))

        self._finish_thread(thread, controls)
        self.assertIsNone(controls.error)

    def test_gui_timer_runs_while_real_qthread_is_blocked(self):
        controls = BlockingTaskControls()
        thread = self._start_thread(controls)
        heartbeat = GuiHeartbeat()
        heartbeat.start()
        try:
            previous = heartbeat.ticks
            self.assertTrue(
                heartbeat.wait_for_tick(previous),
                "GUI event loop was blocked",
            )
            self.assertFalse(thread.isFinished())
            self.assertTrue(release_and_wait(thread, controls))
            self.assertTrue(controls.wait_finished(1000))
        finally:
            controls.unblock()
            self.assertTrue(wait_for_thread_exit(thread, controls, timeout_ms=3000))
            heartbeat.stop()
            thread.deleteLater()
            flush_deferred_deletes()

    def test_pump_until_times_out_without_claiming_success(self):
        self.assertFalse(pump_until(lambda: False, timeout_ms=10))

    def test_pump_until_runs_queued_gui_callbacks(self):
        called = []
        QTimer.singleShot(0, lambda: called.append(True))
        self.assertTrue(pump_until(lambda: bool(called), timeout_ms=1000))
        self.assertEqual(called, [True])

    def test_wait_for_thread_exit_keeps_gui_responsive_and_retains_timeout(self):
        exit_release = Event()
        controls = BlockingTaskControls(exit_release=exit_release)
        thread = self._start_thread(controls)
        self.assertTrue(release_and_wait(thread, controls, timeout_ms=10) is False)
        self.assertTrue(controls.release.is_set())
        self.assertFalse(controls.finished.is_set())
        self.assertTrue(thread.isRunning())
        self.assertTrue(isValid(thread))

        with GuiHeartbeat() as heartbeat:
            previous = heartbeat.ticks
            self.assertTrue(heartbeat.wait_for_tick(previous))
            self.assertFalse(thread.isFinished())
            ticks_before_wait = heartbeat.ticks
            # Release from the GUI event loop, not before entering the wait, so
            # the wait itself must pump a timer before it can observe exit.
            QTimer.singleShot(20, exit_release.set)
            self.assertTrue(
                wait_for_thread_exit(thread, controls),
                "GUI wait did not observe the real QThread exit",
            )
            self.assertGreater(
                heartbeat.ticks, ticks_before_wait,
                "GUI timer stopped while wait_for_thread_exit() was waiting",
            )
        self.assertTrue(controls.finished.is_set())
        self.assertFalse(thread.isRunning())
        self._finish_thread(thread, controls)

    def test_non_gui_thread_wait_uses_blocking_thread_exit(self):
        controls = BlockingTaskControls()
        thread = ControlledQThread(controls)
        thread.start()
        try:
            self.assertTrue(controls.wait_started(1000))
            self.assertTrue(thread.isRunning())
            results = []

            def wait_in_background():
                results.append(wait_for_thread_exit(thread, controls, timeout_ms=3000))

            waiter = Thread(target=wait_in_background)
            waiter.start()
            self.assertFalse(results)
            controls.unblock()
            waiter.join(3000)
            self.assertFalse(waiter.is_alive())
            self.assertEqual(results, [True])
            self.assertTrue(controls.finished.is_set())
            self.assertFalse(thread.isRunning())
        finally:
            controls.unblock()
            self.assertTrue(wait_for_thread_exit(thread, controls, timeout_ms=3000))
            thread.deleteLater()
            flush_deferred_deletes()
        self.assertFalse(isValid(thread))

    def test_ui_module_does_not_create_a_core_only_application(self):
        self.assertIsInstance(self.app, QApplication)


if __name__ == "__main__":
    unittest.main()
