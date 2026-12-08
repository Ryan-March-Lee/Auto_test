import os
import unittest


class BackgroundTaskControlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QCoreApplication

        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_blocking_controls_require_explicit_release(self):
        from tests.support.background_task_controls import BlockingTaskControls

        controls = BlockingTaskControls()
        self.assertFalse(controls.wait_started(0))
        self.assertFalse(controls.finished.is_set())
        controls.unblock()
        controls()
        self.assertTrue(controls.wait_finished(1000))
        self.assertIsNone(controls.error)

    def test_gui_timer_runs_while_real_qthread_is_blocked(self):
        from tests.support.background_task_controls import (
            BlockingTaskControls,
            ControlledQThread,
            GuiHeartbeat,
            pump_until,
        )

        controls = BlockingTaskControls()
        thread = ControlledQThread(controls)
        heartbeat = GuiHeartbeat()
        heartbeat.start()
        try:
            thread.start()
            self.assertTrue(controls.wait_started(), "worker did not start")
            previous = heartbeat.ticks
            self.assertTrue(heartbeat.wait_for_tick(previous), "GUI event loop was blocked")
            self.assertFalse(thread.isFinished())
            controls.unblock()
            self.assertTrue(pump_until(lambda: thread.isFinished()))
            self.assertTrue(thread.wait(1000))
            self.assertTrue(controls.wait_finished(1000))
        finally:
            controls.unblock()
            thread.wait(3000)
            heartbeat.stop()

    def test_pump_until_times_out_without_claiming_success(self):
        from tests.support.background_task_controls import pump_until

        self.assertFalse(pump_until(lambda: False, timeout_ms=10))


if __name__ == "__main__":
    unittest.main()
