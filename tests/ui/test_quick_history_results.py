"""Qt Quick 历史结果选择：后台读取、身份校验与有界关闭。"""

import os
import threading
import unittest
from datetime import datetime

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QMetaObject, QObject, QTimer
from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import QApplication, QDialog
from shiboken6 import isValid

from application.dto import AmplifierFrequencyResult, AmplifierMeasurementResult
from application.ports.gui_data_service import LoadedResultDto, ResultFileDto
from presentation.qt.history_view_model import HistoryViewModel
from presentation.qt.quick.history_results import QuickHistoryResultsDialog
from tests.support.background_task_controls import pump_until
from tests.support.qt_cleanup import destroy_widgets


def _wait_until(predicate, timeout_ms=3000):
    return pump_until(predicate, timeout_ms=timeout_ms)


RESULT_ID = "run::quick-history::results/amplifier_measurement.json"


def _loaded_result() -> LoadedResultDto:
    result = AmplifierMeasurementResult(
        run_id="quick-history",
        frequencies=(
            AmplifierFrequencyResult(
                frequency_ghz="5.0",
                sweep_data={"input_power_dut": [-10.0], "output_power_dut": [1.0]},
            ),
        ),
    )
    return LoadedResultDto(RESULT_ID, "amplifier_measurement.json", result)


class _Query:
    def __init__(self):
        self.rows = [
            ResultFileDto(
                result_id=RESULT_ID,
                filename="amplifier_measurement.json",
                file_type="功放测试",
                modified_at=datetime(2026, 12, 2, 12, 0, 0),
                run_id="quick-history",
            )
        ]
        self.list_calls = 0
        self.load_calls = 0
        self.loaded_ids: list[str] = []
        self.list_failure = None
        self.load_failure = None

    def list_results(self):
        self.list_calls += 1
        if self.list_failure is not None:
            raise self.list_failure
        return list(self.rows)

    def load(self, result_id):
        self.load_calls += 1
        self.loaded_ids.append(result_id)
        if self.load_failure is not None:
            raise self.load_failure
        return self._load_result()

    def _load_result(self):
        return _loaded_result()


class _BlockingListQuery(_Query):
    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def list_results(self):
        self.list_calls += 1
        self.started.set()
        try:
            self.release.wait(3.0)
            return list(self.rows)
        finally:
            self.finished.set()


class _BlockingLoadQuery(_Query):
    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def load(self, result_id):
        self.load_calls += 1
        self.loaded_ids.append(result_id)
        self.started.set()
        try:
            self.release.wait(3.0)
            return self._load_result()
        finally:
            self.finished.set()


class _WrongIdentityQuery(_Query):
    def _load_result(self):
        return LoadedResultDto("run::other::result.json", "other.json", _loaded_result().result)


class _WrongTypeQuery(_Query):
    def _load_result(self):
        return {"result_id": RESULT_ID}


class QuickHistoryResultsDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.logs: list[str] = []

    def _cleanup_dialog(self, dialog, query):
        release = getattr(query, "release", None)
        if release is not None:
            release.set()
        if not _wait_until(lambda: not dialog._runner.busy):
            raise AssertionError("Quick 历史对话框测试任务未在有界时间内退出")
        if not dialog.done(QDialog.Rejected):
            raise AssertionError("Quick 历史对话框拒绝关闭；不得强制销毁")
        destroy_widgets(dialog)
        self.assertFalse(isValid(dialog))

    def _track_dialog(self, query):
        dialog = QuickHistoryResultsDialog(
            HistoryViewModel(query), log_callback=self.logs.append
        )
        self.addCleanup(self._cleanup_dialog, dialog, query)
        return dialog

    def _dialog(self, query):
        dialog = self._track_dialog(query)
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)
        return dialog

    def _button(self, dialog, name):
        self.assertTrue(
            _wait_until(
                lambda: dialog.host.status() == QQuickWidget.Status.Ready
            ),
            dialog.host.errors(),
        )
        button = dialog.host.rootObject().findChild(QObject, name)
        self.assertIsNotNone(button)
        return button

    def _assert_gui_responsive(self):
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        self.assertTrue(_wait_until(lambda: bool(ticks)))

    def test_load_selected_returns_the_selected_formal_result(self):
        query = _Query()
        dialog = self._dialog(query)

        self.assertEqual(dialog.host.status(), QQuickWidget.Status.Ready, dialog.host.errors())
        self.assertEqual(len(dialog.adapter.rows), 1)
        dialog.adapter.select(0)
        self.app.processEvents()

        # Invoke the actual QML button's click slot, including its enabled binding
        # and onClicked handler, rather than calling the Python adapter directly.
        load_button = self._button(dialog, "historyLoad")
        self.assertTrue(load_button.property("enabled"))
        self.assertTrue(QMetaObject.invokeMethod(load_button, "click"))

        self.assertTrue(_wait_until(lambda: dialog.result() == QDialog.Accepted))
        self.assertEqual(query.loaded_ids, [RESULT_ID])
        self.assertEqual(dialog.loaded_result.result_id, RESULT_ID)

    def test_slow_list_keeps_gui_responsive_and_disables_conflicting_actions(self):
        query = _BlockingListQuery()
        dialog = self._track_dialog(query)
        self.assertTrue(query.started.wait(1.0), self.logs)

        refresh_button = self._button(dialog, "historyRefresh")
        load_button = self._button(dialog, "historyLoad")
        busy_label = dialog.host.rootObject().findChild(QObject, "historyBusy")
        self.assertIsNotNone(busy_label)
        self.assertTrue(dialog.adapter.busy)
        self.assertTrue(busy_label.property("visible"))
        self.assertFalse(refresh_button.property("enabled"))
        self.assertFalse(load_button.property("enabled"))
        self._assert_gui_responsive()

        QMetaObject.invokeMethod(refresh_button, "click")
        dialog.refresh()
        dialog.adapter.refresh()
        self.assertEqual(query.list_calls, 1)

        query.release.set()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)
        self.assertEqual(len(dialog.adapter.rows), 1)
        self.assertFalse(busy_label.property("visible"))
        self.assertTrue(refresh_button.property("enabled"))

    def test_slow_load_keeps_gui_responsive_and_duplicate_clicks_submit_once(self):
        query = _BlockingLoadQuery()
        dialog = self._dialog(query)
        dialog.adapter.select(0)
        load_button = self._button(dialog, "historyLoad")
        self.assertTrue(load_button.property("enabled"))

        self.assertTrue(QMetaObject.invokeMethod(load_button, "click"))
        self.assertTrue(query.started.wait(1.0), self.logs)
        self.assertTrue(dialog.adapter.busy)
        self.assertFalse(load_button.property("enabled"))
        self._assert_gui_responsive()

        QMetaObject.invokeMethod(load_button, "click")
        dialog.adapter.loadSelected()
        dialog._load_selected()
        self.assertEqual(query.load_calls, 1)

        query.release.set()
        self.assertTrue(_wait_until(lambda: dialog.result() == QDialog.Accepted), self.logs)
        self.assertEqual(query.loaded_ids, [RESULT_ID])
        self.assertEqual(dialog.loaded_result.result_id, RESULT_ID)

    def test_mismatched_loaded_identity_keeps_dialog_open(self):
        query = _WrongIdentityQuery()
        dialog = self._dialog(query)
        dialog.adapter.select(0)
        dialog._load_selected()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)

        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNone(dialog.loaded_result)
        self.assertIn("其他结果", dialog.adapter.errorText)

    def test_non_dto_load_result_keeps_dialog_open(self):
        dialog = self._dialog(_WrongTypeQuery())
        dialog.adapter.select(0)
        dialog._load_selected()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)

        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNone(dialog.loaded_result)
        self.assertIn("LoadedResultDto", dialog.adapter.errorText)

    def test_load_failure_restores_actions_and_can_be_retried(self):
        query = _Query()
        query.load_failure = OSError("结果不可读")
        dialog = self._dialog(query)
        dialog.adapter.select(0)
        dialog._load_selected()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)

        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNone(dialog.loaded_result)
        self.assertIn("结果不可读", dialog.adapter.errorText)
        self.assertFalse(dialog.adapter.busy)
        self.assertTrue(self._button(dialog, "historyLoad").property("enabled"))

        query.load_failure = None
        dialog._load_selected()
        self.assertTrue(_wait_until(lambda: dialog.result() == QDialog.Accepted), self.logs)
        self.assertEqual(query.load_calls, 2)

    def test_reject_timeout_keeps_dialog_retryable_and_drops_late_load(self):
        query = _BlockingLoadQuery()
        dialog = self._dialog(query)
        dialog.adapter.select(0)
        dialog._load_selected()
        self.assertTrue(query.started.wait(1.0), self.logs)

        dialog.reject()
        self.assertFalse(dialog._closed)
        self.assertTrue(dialog._runner.busy)
        query.release.set()
        self.assertTrue(query.finished.wait(1.0), self.logs)
        self.app.processEvents()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNone(dialog.loaded_result)

        dialog.reject()
        self.assertEqual(dialog.result(), QDialog.Rejected)
        self.assertTrue(dialog._closed)

    def test_done_timeout_keeps_dialog_retryable_and_drops_late_load(self):
        query = _BlockingLoadQuery()
        dialog = self._dialog(query)
        dialog.adapter.select(0)
        dialog._load_selected()
        self.assertTrue(query.started.wait(1.0), self.logs)

        self.assertFalse(dialog.done(QDialog.Rejected))
        self.assertFalse(dialog._closed)
        self.assertTrue(dialog._runner.busy)
        query.release.set()
        self.assertTrue(query.finished.wait(1.0), self.logs)
        self.app.processEvents()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNone(dialog.loaded_result)

        self.assertTrue(dialog.done(QDialog.Rejected))
        self.assertEqual(dialog.result(), QDialog.Rejected)
        self.assertTrue(dialog._closed)

    def test_close_event_timeout_keeps_dialog_retryable_and_drops_late_load(self):
        query = _BlockingLoadQuery()
        dialog = self._dialog(query)
        dialog.adapter.select(0)
        dialog._load_selected()
        self.assertTrue(query.started.wait(1.0), self.logs)

        self.assertFalse(dialog.close())
        self.assertFalse(dialog._closed)
        self.assertTrue(dialog._runner.busy)
        query.release.set()
        self.assertTrue(query.finished.wait(1.0), self.logs)
        self.app.processEvents()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNone(dialog.loaded_result)

        self.assertTrue(dialog.close())
        self.assertEqual(dialog.result(), QDialog.Rejected)
        self.assertTrue(dialog._closed)

    def test_destroyed_dialog_receives_no_late_adapter_callbacks(self):
        query = _BlockingLoadQuery()
        dialog = QuickHistoryResultsDialog(
            HistoryViewModel(query), log_callback=self.logs.append
        )
        self.addCleanup(self._cleanup_dialog, dialog, query)
        notifications = []
        try:
            self.assertTrue(_wait_until(lambda: not dialog._runner.busy), self.logs)
            dialog.adapter.select(0)
            dialog.adapter.changed.connect(lambda: notifications.append(True))
            dialog._load_selected()
            self.assertTrue(query.started.wait(1.0), self.logs)

            # Release the worker but do not process its queued success before close.
            query.release.set()
            self.assertTrue(query.finished.wait(1.0), self.logs)
            dialog.reject()
            self.assertEqual(dialog.result(), QDialog.Rejected)
            self.assertIsNone(dialog.loaded_result)
            destroy_widgets(dialog)
            self.assertFalse(isValid(dialog))

            count = len(notifications)
            self.app.processEvents()
            self.assertEqual(len(notifications), count)
        finally:
            query.release.set()
            if dialog._runner.busy:
                dialog._runner.shutdown()
            destroy_widgets(dialog)


if __name__ == "__main__":
    unittest.main()
