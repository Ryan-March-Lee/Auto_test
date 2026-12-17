import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QObject

from presentation.qt.quick.test_edit_session import TestEditSession as QuickTestEditor


def _plan(start, step, stop):
    return {"start_power": start, "step": step, "stop_power": stop}


_ORIGINAL_PLANS = [_plan(-38, 1, -30), _plan(-30, 1, -2), _plan(-2, 1, -1)]
_EDITED_PLANS = [_plan(0, 5, 20), _plan(20, 1, 30), _plan(30, 1, 35)]


class _EditableWizard(QObject):
    page = "test"

    def write_block_reason(self):
        return None


class QuickPowerScanEditTests(unittest.TestCase):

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
