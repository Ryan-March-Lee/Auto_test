"""PG-04 D1：运行流程状态枚举归属与流程状态契约。"""

import ast
import unittest
from pathlib import Path

from presentation.qt import application_coordinator
from presentation.qt.run_flow_state import RunFlowState


ROOT = Path(__file__).resolve().parents[2]


class RunFlowStateTests(unittest.TestCase):
    def test_enum_values_and_order_are_unchanged(self):
        self.assertEqual(
            [(state.name, state.value) for state in RunFlowState],
            [
                ("DEVICE_SELECTION", "device_selection"),
                ("CONFIGURING", "configuring"),
                ("FINALIZING", "finalizing"),
                ("CONNECTED", "connected"),
                ("RECONNECT_REQUIRED", "reconnect_required"),
                ("MANUAL_CLEANUP_REQUIRED", "manual_cleanup_required"),
            ],
        )
        self.assertTrue(all(isinstance(state.value, str) for state in RunFlowState))

    def test_coordinator_uses_the_single_enum_definition(self):
        self.assertIs(application_coordinator.RunFlowState, RunFlowState)
        self.assertNotIn("RunFlowState", application_coordinator.__all__)

    def test_peripheral_modules_import_state_from_its_owner(self):
        offenders = []
        for path in (ROOT / "presentation" / "qt").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom):
                    continue
                if not node.module or not node.module.endswith("application_coordinator"):
                    continue
                if any(alias.name == "RunFlowState" for alias in node.names):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(offenders, [])
