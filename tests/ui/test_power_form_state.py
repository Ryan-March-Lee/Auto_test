"""电源计划与漏极状态的直接用例（不构造页面或 QWidget 容器）。

``PowerPlanState``、``PowerFormState`` 与漏极路由已从 ``config_power_section`` 迁到
:mod:`presentation.qt.power_form_state`。这里直接覆盖计划回填、成员/顺序、设备重绑后
保留未提交编辑、漏极多选，以及独立编辑会话不再经由 QWidget 模块取得这些状态。
"""

import ast
import os
import unittest
from pathlib import Path

from tests.support.presentation_imports import presentation_closure

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from presentation.qt.config_power_assignments import POWER_SUPPLY_CHANNELS
from presentation.qt.power_form_state import PowerFormState

ROOT = Path(__file__).resolve().parents[2]
QT_ROOT = ROOT / "presentation" / "qt"
STATE_SOURCE = QT_ROOT / "power_form_state.py"
QUICK_EDITOR = QT_ROOT / "quick" / "power_edit_session.py"
STATE_MODULE = "presentation.qt.power_form_state"
QUICK_EDITOR_MODULE = "presentation.qt.quick.power_edit_session"
WIDGET_MODULES = {
    "presentation.qt.config_power_section",
    "presentation.qt.power_card",
}

SUPPLIES = ("DP8B1519", "DP8B0885", "DP8B0950")


def _source(*supply_ids):
    return {
        supply_id: {
            "label": supply_id,
            "model": "DP832A",
            "channels": {channel: {} for channel in POWER_SUPPLY_CHANNELS},
        }
        for supply_id in supply_ids
    }


def _choices(*supply_ids):
    return {supply_id: {"label": supply_id} for supply_id in supply_ids}


def _plan(*routes, delay=0.0):
    return {
        "power_sequence": [
            {"supply_id": supply_id, "channel": channel}
            for supply_id, channel in routes
        ],
        "inter_channel_delay_s": delay,
    }


def _document(*, dut=None, driver=None, drain=None):
    assignment = {}
    if dut is not None:
        assignment["dut_amplifier"] = {"power_plan": dut}
    if driver is not None:
        assignment["driver_amplifier"] = {"power_plan": driver}
    return {
        "power_supply_assignment": assignment,
        "dut_config": {"drain_channel": drain},
    }


def _routes(editor):
    return tuple(
        (item["supply_id"], item["channel"])
        for item in editor.read_plan()["power_sequence"]
    )


class PowerFormStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def state(self, *, bound=SUPPLIES, sources=SUPPLIES):
        plans = PowerFormState(
            sources=_source(*sources),
            choices=_choices(*bound),
        )
        self.addCleanup(plans.deleteLater)
        return plans

    def test_candidates_come_from_every_bound_supply(self):
        state = self.state(bound=("DP8B1519", "DP8B0885"))

        self.assertEqual(
            state.dut_power_plan_editor.routes(),
            (
                ("DP8B1519", "CH1"),
                ("DP8B1519", "CH2"),
                ("DP8B0885", "CH1"),
                ("DP8B0885", "CH2"),
            ),
        )
        self.assertEqual(
            state.driver_power_plan_editor.routes(),
            state.dut_power_plan_editor.routes(),
        )

    def test_a_missing_plan_starts_empty(self):
        state = self.state()

        self.assertEqual(
            state.dut_power_plan_editor.read_plan()["power_sequence"], []
        )

    def test_plan_backfill_keeps_order_and_reads_zero_group_delay(self):
        state = self.state()
        state.apply_power_plan_config(
            _document(
                dut=_plan(("DP8B0885", "CH2"), ("DP8B1519", "CH1"), delay=1.5),
                drain={"supply_id": "DP8B1519", "channel": "CH1"},
            ),
            driver_plan_active=False,
        )

        editor = state.dut_power_plan_editor
        self.assertEqual(
            _routes(editor),
            (("DP8B0885", "CH2"), ("DP8B1519", "CH1")),
        )
        self.assertEqual(editor.read_plan()["inter_channel_delay_s"], 0.0)
        self.assertEqual(
            state.read_drain_channels(),
            [{"supply_id": "DP8B1519", "channel": "CH1"}],
        )

    def test_membership_is_added_last_and_removed_without_reordering(self):
        state = self.state()
        state.apply_power_plan_config(
            _document(dut=_plan(("DP8B1519", "CH1"), ("DP8B1519", "CH2")))
        )
        editor = state.dut_power_plan_editor

        self.assertTrue(editor.set_route_checked(("DP8B0885", "CH1"), True))
        self.assertEqual(
            editor.checked_routes(),
            (
                ("DP8B1519", "CH1"),
                ("DP8B1519", "CH2"),
                ("DP8B0885", "CH1"),
            ),
        )
        self.assertTrue(editor.set_route_checked(("DP8B1519", "CH1"), False))
        self.assertEqual(
            editor.checked_routes(),
            (("DP8B1519", "CH2"), ("DP8B0885", "CH1")),
        )

    def test_membership_change_emits_once_per_actual_change(self):
        state = self.state()
        events = []
        state.plan_changed.connect(lambda *args: events.append(args))

        state.dut_power_plan_editor.set_route_checked(("DP8B1519", "CH1"), True)
        state.dut_power_plan_editor.set_route_checked(("DP8B1519", "CH1"), True)

        self.assertEqual(events, [("dut", "DP8B1519", "CH1", True)])

    def test_reordering_changes_the_power_on_sequence(self):
        state = self.state()
        state.apply_power_plan_config(
            _document(dut=_plan(("DP8B0885", "CH2"), ("DP8B1519", "CH1")))
        )
        editor = state.dut_power_plan_editor

        self.assertTrue(editor.set_route_order(("DP8B0885", "CH2"), 2))
        self.assertEqual(
            _routes(editor),
            (("DP8B1519", "CH1"), ("DP8B0885", "CH2")),
        )
        self.assertFalse(editor.set_route_order(("DP8B0950", "CH1"), 1))

    def test_inactive_driver_group_reads_empty_but_keeps_edit(self):
        state = self.state()
        state.apply_power_plan_config(
            _document(driver=_plan(("DP8B0950", "CH1"), delay=3.0)),
            driver_plan_active=False,
        )
        editor = state.driver_power_plan_editor
        editor.set_route_checked(("DP8B0950", "CH1"), True)

        self.assertEqual(
            editor.read_active_plan(),
            {"power_sequence": [], "inter_channel_delay_s": 0.0},
        )
        self.assertTrue(editor.read_plan()["power_sequence"])

    def test_rebinding_preserves_uncommitted_plan_and_drain(self):
        state = self.state(bound=("DP8B1519", "DP8B0885"))
        state.apply_power_plan_config(
            _document(
                dut=_plan(("DP8B0885", "CH2"), ("DP8B1519", "CH1")),
                drain={"supply_id": "DP8B0885", "channel": "CH2"},
            )
        )
        editor = state.dut_power_plan_editor
        editor.set_route_checked(("DP8B1519", "CH2"), True)
        editor.set_route_order(("DP8B1519", "CH2"), 1)
        expected_plan = editor.read_plan()
        expected_drain = state.read_drain_channels()

        state.set_power_choices(_source(*SUPPLIES), _choices(*SUPPLIES))

        self.assertEqual(
            state.dut_power_plan_editor.read_plan(),
            expected_plan,
            "绑定变化刷新候选时保留操作者尚未保存的上电计划",
        )
        self.assertEqual(state.read_drain_channels(), expected_drain)

    def test_multiple_drains_are_read_in_selection_order(self):
        state = self.state()
        state.apply_power_plan_config(
            _document(
                dut=_plan(("DP8B0885", "CH1"), ("DP8B0885", "CH2")),
                drain=[
                    {"supply_id": "DP8B0885", "channel": "CH2"},
                    {"supply_id": "DP8B0885", "channel": "CH1"},
                ],
            )
        )

        self.assertEqual(
            state.read_drain_channels(),
            [
                {"supply_id": "DP8B0885", "channel": "CH2"},
                {"supply_id": "DP8B0885", "channel": "CH1"},
            ],
        )
        self.assertTrue(
            state.select_drain_routes(
                (("DP8B0885", "CH1"), ("DP8B0885", "CH2"))
            )
        )
        self.assertEqual(
            state.read_drain_channels(),
            [
                {"supply_id": "DP8B0885", "channel": "CH1"},
                {"supply_id": "DP8B0885", "channel": "CH2"},
            ],
        )

    def test_an_unresolved_drain_is_preserved_for_validation(self):
        state = self.state()
        state.apply_power_plan_config(
            _document(drain={"supply_id": "DP8B9999", "channel": "CH4"})
        )

        self.assertEqual(
            state.read_drain_channels(),
            [{"supply_id": "DP8B9999", "channel": "CH4"}],
            "不在当前候选里的漏极仍保留给正式校验",
        )


def _presentation_closure(start_file, start_module):
    """沿 ``presentation.qt`` 内的导入边收集传递闭包；包外模块到此为止。"""
    return presentation_closure(start_file, start_module)


class PowerFormImportChainTests(unittest.TestCase):
    def test_state_module_is_the_shared_plan_and_drain_source(self):
        closure = _presentation_closure(STATE_SOURCE, STATE_MODULE)

        self.assertEqual(
            closure & WIDGET_MODULES,
            set(),
            closure & WIDGET_MODULES,
        )
        tree = ast.parse(STATE_SOURCE.read_text(encoding="utf-8"))
        modules = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        self.assertNotIn("PySide6.QtWidgets", modules)

    def test_quick_editor_chain_no_longer_reaches_widget_modules(self):
        closure = _presentation_closure(QUICK_EDITOR, QUICK_EDITOR_MODULE)

        self.assertEqual(
            closure & WIDGET_MODULES,
            set(),
            closure & WIDGET_MODULES,
        )


if __name__ == "__main__":
    unittest.main()
