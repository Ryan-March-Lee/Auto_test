"""Qt Quick 历史结果选择：选中结果必须能经“加载选中结果”按钮返回。"""

import os
import unittest
from datetime import datetime

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QMetaObject, QObject
from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import QApplication, QDialog

from application.dto import AmplifierFrequencyResult, AmplifierMeasurementResult
from application.ports.gui_data_service import LoadedResultDto, ResultFileDto
from presentation.qt.history_view_model import HistoryViewModel
from presentation.qt.quick.history_results import QuickHistoryResultsDialog
from tests.support.qt_cleanup import destroy_widgets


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


class QuickHistoryResultsDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_load_selected_returns_the_selected_formal_result(self):
        query = _Query()
        dialog = QuickHistoryResultsDialog(HistoryViewModel(query))
        self.addCleanup(destroy_widgets, dialog)
        self.app.processEvents()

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

        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(query.loaded_ids, [RESULT_ID])
        self.assertEqual(dialog.loaded_result.result_id, RESULT_ID)


if __name__ == "__main__":
    unittest.main()
