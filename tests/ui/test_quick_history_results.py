"""Qt Quick 历史结果选择：选中结果必须能经“加载选中结果”按钮返回。"""

import os
import threading
import unittest
from datetime import datetime

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QElapsedTimer, QEvent, QMetaObject, QObject
from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import QApplication, QDialog

from application.dto import AmplifierFrequencyResult, AmplifierMeasurementResult
from application.ports.gui_data_service import LoadedResultDto, ResultFileDto
from presentation.qt.history_view_model import HistoryViewModel
from presentation.qt.quick.history_results import QuickHistoryResultsDialog
from tests.support.qt_cleanup import destroy_widgets


def _wait_until(predicate, timeout_ms=3000):
    app = QApplication.instance()
    timer = QElapsedTimer()
    timer.start()
    while not predicate() and timer.elapsed() < timeout_ms:
        app.processEvents()
        threading.Event().wait(1)
    return predicate()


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
        self.loaded_ids: list[str] = []

    def list_results(self):
        return [
            ResultFileDto(
                result_id=RESULT_ID,
                filename="amplifier_measurement.json",
                file_type="功放测试",
                modified_at=datetime(2026, 12, 2, 12, 0, 0),
                run_id="quick-history",
            )
        ]

    def load(self, result_id):
        self.loaded_ids.append(result_id)
        return _loaded_result()


class _BlockingQuery(_Query):
    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def load(self, result_id):
        self.started.set()
        self.release.wait(3000)
        return super().load(result_id)


class _WrongIdentityQuery(_Query):
    def load(self, result_id):
        self.loaded_ids.append(result_id)
        return LoadedResultDto("run::other::result.json", "other.json", _loaded_result().result)


class QuickHistoryResultsDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_load_selected_returns_the_selected_formal_result(self):
        query = _Query()
        dialog = QuickHistoryResultsDialog(HistoryViewModel(query))
        self.addCleanup(dialog._runner.shutdown)
        self.addCleanup(destroy_widgets, dialog)
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy))

        self.assertEqual(dialog.host.status(), QQuickWidget.Status.Ready, dialog.host.errors())
        self.assertEqual(len(dialog.adapter.rows), 1)
        dialog.adapter.select(0)
        self.app.processEvents()

        # Invoke the actual QML button's click slot, including its enabled binding
        # and onClicked handler, rather than calling the Python adapter directly.
        load_button = dialog.host.rootObject().findChild(QObject, "historyLoad")
        self.assertIsNotNone(load_button)
        self.assertTrue(load_button.property("enabled"))
        self.assertTrue(QMetaObject.invokeMethod(load_button, "click"))

        self.assertTrue(_wait_until(lambda: dialog.result() == QDialog.Accepted))
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(query.loaded_ids, [RESULT_ID])
        self.assertEqual(dialog.loaded_result.result_id, RESULT_ID)
    def test_mismatched_loaded_identity_keeps_dialog_open(self):
        query = _WrongIdentityQuery()
        dialog = QuickHistoryResultsDialog(HistoryViewModel(query))
        self.addCleanup(dialog._runner.shutdown)
        self.addCleanup(destroy_widgets, dialog)
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy))
        dialog.adapter.select(0)
        dialog._load_selected()
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy))
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNone(dialog.loaded_result)
        self.assertIn("其他结果", dialog.adapter.errorText)

    def test_close_timeout_keeps_dialog_retryable_and_drops_late_load(self):
        query = _BlockingQuery()
        self.addCleanup(query.release.set)
        dialog = QuickHistoryResultsDialog(HistoryViewModel(query))
        self.addCleanup(dialog._runner.shutdown)
        self.addCleanup(destroy_widgets, dialog)
        self.assertTrue(_wait_until(lambda: not dialog._runner.busy))
        dialog.adapter.select(0)
        dialog._load_selected()
        self.assertTrue(query.started.wait(1000))

        dialog.reject()
        self.assertFalse(dialog._closed)
        self.assertTrue(dialog._runner.busy)
        query.release.set()
        self.assertTrue(_wait_until(lambda: not dialog._runner._thread.isRunning()))
        dialog.reject()
        self.assertEqual(dialog.result(), QDialog.Rejected)
        self.assertIsNone(dialog.loaded_result)


if __name__ == "__main__":
    unittest.main()
