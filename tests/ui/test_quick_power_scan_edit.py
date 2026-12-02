import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QObject, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from presentation.qt.quick.host import QuickHost
from presentation.qt.quick.test_edit_session import TestEditSession as QuickTestEditor
from presentation.qt.test_configuration_page import TestConfigurationPage as ConfigurationPage
from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import quick_control


def _plan(start, step, stop):
    return {"start_power": start, "step": step, "stop_power": stop}


_ORIGINAL_PLANS = [_plan(-38, 1, -30), _plan(-30, 1, -2), _plan(-2, 1, -1)]
_EDITED_PLANS = [_plan(0, 5, 20), _plan(20, 1, 30), _plan(30, 1, 35)]


class _EditableWizard(QObject):
    page = "test"

    def write_block_reason(self):
        return None


class QuickPowerScanEditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_raising_dut_limit_refreshes_qml_preview_and_saved_values(self):
        window = QWidget()
        self.addCleanup(destroy_widgets, window)
        page = ConfigurationPage({
            "dut_config": {"max_input_power": 10},
            "signal_source": {"power_scan_plans": _ORIGINAL_PLANS},
            "driver_mode": {"enabled": False},
        }, parent=window)
        QVBoxLayout(window).addWidget(page)
        page.use_quick_form()
        window.resize(1000, 800)
        window.show()
        self.app.processEvents()
        host = page.findChild(QuickHost)
        self.assertEqual(host.status(), QuickHost.Status.Ready, host.errors())

        def enter(key, text):
            field = quick_control(host, key + "Input")
            host.setFocus()
            field.forceActiveFocus()
            QTest.keyClick(host, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
            QTest.keyClicks(host, text)
            self.assertEqual(field.property("text"), text)

        for index, plan in enumerate(_EDITED_PLANS):
            for key, value in plan.items():
                enter(f"scan_{index}_{key}", str(value))
        self.assertIn("scan_0_stop_power", page.input_errors())

        enter("max_input_power", "35")

        previews = page._quick_form.previews
        self.assertEqual(previews["scanWarning"], [False, False, False], previews)
        self.assertIn("20 个目标点", previews["scanSummary"])
        self.assertIn("0 → 35 dBm", previews["scanSummary"])
        self.assertEqual(page.input_errors(), {})
        self.assertEqual(page.build_config()["signal_source"]["power_scan_plans"], _EDITED_PLANS)

    def test_independent_editor_uses_newly_valid_values_when_building_config(self):
        wizard = _EditableWizard()
        editor = QuickTestEditor(wizard, None)
        editor.apply_config({
            "dut_config": {"max_input_power": 10},
            "signal_source": {"power_scan_plans": [_plan(0, 5, 10)]},
            "driver_mode": {"enabled": False},
        })
        editor.edit("scan_0_stop_power", "30")
        self.assertIn("scan_0_stop_power", editor.input_errors())

        editor.edit("max_input_power", "35")

        self.assertIn("7 个目标点", editor.previews["scanSummary"])
        self.assertEqual(editor.build_config()["signal_source"]["power_scan_plans"], [_plan(0, 5, 30)])

    def test_independent_editor_loads_plan_with_the_configured_dut_limit(self):
        wizard = _EditableWizard()
        editor = QuickTestEditor(wizard, None)
        editor.apply_config({
            "dut_config": {"max_input_power": 25},
            "signal_source": {"power_scan_plans": [_plan(0, 5, 30)]},
            "driver_mode": {"enabled": False},
        })

        self.assertIn("scan_0_stop_power", editor.input_errors())
