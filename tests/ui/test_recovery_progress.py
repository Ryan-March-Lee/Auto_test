import os
import unittest
import weakref
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

import shiboken6
from PySide6.QtCore import QObject
from PySide6.QtQuick import QQuickWindow
from PySide6.QtWidgets import QApplication, QWidget

from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus, MeasurementViewState
from presentation.qt.recovery_progress import RecoveryProgressWindow
from tests.support.qt_cleanup import destroy_widgets, flush_deferred_deletes
from tests.support.quick_stage_rail import wait_for_quick


class RecoveryProgressWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.owner = QObject()
        self.addCleanup(self._destroy_owner)
        self.stops = []
        self.parent = QWidget()
        self.addCleanup(destroy_widgets, self.parent)

    def _destroy_owner(self):
        self.owner.deleteLater()
        flush_deferred_deletes()

    def recovery(self, *, parent_window=None, run_id_provider=None):
        return RecoveryProgressWindow(
            self.owner,
            parent_window=parent_window if parent_window is not None else lambda: self.parent.windowHandle(),
            request_stop=lambda: self.stops.append(True),
            run_id_provider=run_id_provider if run_id_provider is not None else lambda: "run-1",
        )

    @staticmethod
    def event(phase="reconnecting", *, run_id="run-1", done=0, total=0, attempt=0):
        return SimpleNamespace(
            run_id=run_id, phase=phase, device_kind="power_supply", supply_id="PS1",
            message=phase, done=done, total=total, attempt=attempt,
        )

    @staticmethod
    def running():
        return MeasurementViewState(MeasurementKind.AMPLIFIER, MeasurementStatus.RUNNING)

    def test_clear_hides_and_reuses_window_while_close_is_terminal(self):
        recovery = self.recovery()
        recovery.receive(self.event(done=1, total=3), self.running())
        window = recovery.window
        self.assertIsNotNone(window)
        self.assertTrue(window.isVisible())
        adapter = window.property("recovery")
        self.assertIsNot(adapter, recovery)
        self.assertEqual(adapter.run_id, "run-1")

        recovery.clear()
        self.assertFalse(window.isVisible())
        self.assertEqual((recovery.phaseText, recovery.done, recovery.total), ("", 0, 0))
        recovery.receive(self.event("scanning", run_id="run-1", done=2, total=3), self.running())
        self.assertIs(recovery.window, window)
        self.assertEqual(adapter.run_id, "run-1")

        changes = []
        recovery.changed.connect(lambda: changes.append(True))
        recovery.close()
        recovery.close()
        self.assertEqual(len(changes), 1)
        self.assertTrue(recovery.closed)
        self.assertIsNone(recovery.window)
        self.assertIsNone(recovery.engine)
        self.assertTrue(wait_for_quick(lambda: not shiboken6.isValid(window)))
        self.assertFalse(any(candidate is window for candidate in self.app.topLevelWidgets()))

        recovery.receive(self.event("failed"), self.running())
        recovery.sync_state(self.running())
        recovery.stop()
        self.assertIsNone(recovery.window)
        self.assertEqual(self.stops, [])
        self.assertFalse(window.isVisible() if shiboken6.isValid(window) else False)

    def test_stale_events_cannot_replace_clear_or_recreate_the_current_snapshot(self):
        active_run_id = ["run-1"]
        recovery = self.recovery(run_id_provider=lambda: active_run_id[0])
        recovery.receive(self.event("scanning", run_id="run-1"), self.running())
        window = recovery.window
        adapter = window.property("recovery")

        recovery.receive(self.event("verifying", run_id="old-run", done=4, total=5), self.running())
        self.assertEqual((recovery.phaseText, recovery.done, adapter.run_id), ("正在搜索电源地址", 0, "run-1"))

        recovery.receive(self.event("recovered", run_id="old-run"), self.running())
        self.assertTrue(window.isVisible())
        self.assertIsNotNone(recovery._event)

        recovery.receive(self.event("recovered", run_id="run-1"), self.running())
        self.assertFalse(window.isVisible())
        self.assertIsNone(recovery._event)
        self.assertIsNone(adapter.run_id)

        recovery.receive(self.event("failed", run_id="run-1"), self.running())
        active_run_id[0] = "run-2"
        recovery.receive(self.event("reconnecting", run_id="old-run"), self.running())
        recovery.receive(self.event("recovered", run_id="old-run"), self.running())
        self.assertTrue(window.isVisible())
        self.assertEqual(recovery.phaseText, "电源恢复失败")

        active_run_id[0] = None
        recovery.receive(self.event("recovered", run_id="run-1"), self.running())
        self.assertTrue(window.isVisible())
        self.assertEqual(recovery.phaseText, "电源恢复失败")
        recovery.close()

    def test_retry_attempt_is_visible_and_cleared_with_recovery(self):
        recovery = self.recovery()
        recovery.receive(self.event(attempt=3), self.running())
        window = recovery.window
        adapter = window.property("recovery")
        self.assertEqual(recovery.attempt, 3)
        self.assertEqual(adapter.attempt, 3)
        recovery.receive(self.event("recovered"), self.running())
        self.assertEqual(recovery.attempt, 0)
        self.assertEqual(adapter.attempt, 0)
        recovery.close()

    def test_close_before_first_window_and_stop_after_close_are_noops(self):
        recovery = self.recovery()
        recovery.close()
        recovery.close()
        recovery.receive(self.event(), self.running())
        recovery.sync_state(self.running())
        recovery.stop()
        self.assertIsNone(recovery.window)
        self.assertIsNone(recovery.engine)
        self.assertEqual(self.stops, [])

    def test_stop_is_disabled_after_close_even_with_a_pending_event(self):
        recovery = self.recovery()
        recovery.receive(self.event(), self.running())
        recovery.close()
        recovery.stop()
        self.assertEqual(self.stops, [])

    def test_failed_window_construction_leaves_no_partial_host_and_can_retry(self):
        recovery = self.recovery()
        with patch("presentation.qt.recovery_progress.load_application_window",
                   side_effect=RuntimeError("load failed")):
            with self.assertRaisesRegex(RuntimeError, "load failed"):
                recovery.receive(self.event(), self.running())
        self.assertIsNone(recovery.window)
        self.assertIsNone(recovery.engine)
        self.assertIsNone(recovery._adapter)
        recovery.receive(self.event(), self.running())
        self.assertIsNotNone(recovery.window)
        recovery.close()

    def test_invalid_transient_parent_is_ignored(self):
        invalid_parent = QWidget()
        invalid_parent.deleteLater()
        flush_deferred_deletes()
        self.assertFalse(shiboken6.isValid(invalid_parent))
        recovery = self.recovery(parent_window=lambda: invalid_parent)
        recovery.receive(self.event(), self.running())
        window = recovery.window
        self.assertIsNotNone(window)
        self.assertIsNone(window.transientParent())
        recovery.close()

    def test_six_rounds_release_root_engine_adapter_and_recovery(self):
        for round_index in range(6):
            with self.subTest(round=round_index):
                # QQuickWindow 不在 topLevelWidgets() 中；必须使用 QGuiApplication 的
                # 顶层窗口集合，才能发现另一个残留的 Quick 窗口。
                baseline = tuple(self.app.topLevelWindows())
                owner = QObject()
                recovery = RecoveryProgressWindow(
                    owner, parent_window=lambda: self.parent.windowHandle(),
                    request_stop=lambda: None, run_id_provider=lambda: "run-1",
                )
                recovery.receive(self.event(), self.running())
                window = recovery.window
                self.assertIsNotNone(window)
                self.assertIn(window, tuple(self.app.topLevelWindows()))
                adapter = window.property("recovery")
                root_ref = weakref.ref(window)
                engine_ref = weakref.ref(recovery.engine)
                adapter_ref = weakref.ref(adapter)
                recovery_ref = weakref.ref(recovery)
                recovery.close()
                recovery.close()
                owner.deleteLater()
                flush_deferred_deletes()
                self.assertTrue(wait_for_quick(lambda: not shiboken6.isValid(window)))
                del recovery, window, adapter, owner
                self.assertTrue(wait_for_quick(lambda: root_ref() is None))
                self.assertIsNone(engine_ref())
                self.assertIsNone(adapter_ref())
                self.assertIsNone(recovery_ref())
                remaining = tuple(self.app.topLevelWindows())
                self.assertEqual(
                    [candidate for candidate in remaining if candidate not in baseline], []
                )

    def test_roundtrip_assertion_detects_an_additional_quick_window(self):
        baseline = tuple(self.app.topLevelWindows())
        leaked = QQuickWindow()
        leaked.show()
        try:
            self.assertEqual(
                [candidate for candidate in self.app.topLevelWindows()
                 if candidate not in baseline],
                [leaked],
            )
        finally:
            leaked.close()
            leaked.deleteLater()
            flush_deferred_deletes()


if __name__ == "__main__":
    unittest.main()
