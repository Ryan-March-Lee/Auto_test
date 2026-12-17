"""门禁：测试入口定向模式（--focus / --review）的验证、共用计划与混用拒绝。"""

from contextlib import redirect_stderr
import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import run_tests as runner  # noqa: E402  (需先补齐 sys.path)
from tools.run_tests import (  # noqa: E402
    GATE_MODULES,
    build_plan,
    build_plan_with_scope,
)


def _labels(plan):
    return [step.label for step in plan]


def _flatten(plan):
    return [argument for step in plan for argument in step.arguments]


class TestTargetedPlanTests(unittest.TestCase):
    """定向模式共用计划：先编译与依赖，再逐模块分进程，不带门禁/全 UI。"""

    module = "tests.test_evidence_paths"
    nested = "tests.integration.device_discovery.test_discovery_phase"

    def test_focus_and_review_share_targeted_plan_dedup_and_order(self):
        modules = (
            self.module,
            self.nested,
            "tests.ui.test_action_button_style",
            "tests.unit.test_instrument_discovery",
            "tests.simulation.test_normal_measurement_flow",
            self.module,
            self.nested,
        )
        expected = list(dict.fromkeys(modules))
        focus_plan, focus_scope = build_plan_with_scope(focus_modules=modules)
        review_plan, review_scope = build_plan_with_scope(review_modules=modules)
        self.assertEqual(focus_plan, review_plan)
        self.assertEqual(_labels(focus_plan)[:2], ["编译检查", "依赖核对"])
        self.assertEqual(focus_plan[0].arguments, ("tools/compile_check.py", "."))
        self.assertEqual(
            focus_plan[1].arguments, ("tools/export_dependency_lock.py", "--check")
        )
        steps = focus_plan[2:]
        self.assertEqual(len(steps), len(expected))
        for step, module in zip(steps, expected):
            self.assertEqual(step.arguments, ("-m", "unittest", module, "-v"))
            self.assertEqual(step.label, f"定向测试（{module}）")
        flat = _flatten(focus_plan)
        self.assertNotIn("discover", flat)
        self.assertNotIn("pytest", flat)
        self.assertFalse(any("hardware" in argument for argument in flat))
        for gate in GATE_MODULES:
            self.assertNotIn(gate, flat)
        self.assertEqual(focus_scope["mode"], "focus")
        self.assertEqual(focus_scope["selection"], "targeted")
        self.assertEqual(focus_scope["modules"], expected)
        self.assertIn("不能替代正式验收", focus_scope["note"])
        self.assertEqual(review_scope["mode"], "review")
        self.assertEqual(review_scope["selection"], "targeted")
        self.assertEqual(review_scope["modules"], expected)
        self.assertIn("独立复审", review_scope["note"])
        self.assertIn("不能替代正式验收", review_scope["note"])

    def test_targeted_modules_reject_empty_paths_unknown_non_tests_hardware_and_args(self):
        invalid = [
            "",
            " ",
            "tests",
            "tests.ui",
            "tests.integration",
            "tests.test_missing",
            "tests.ui.test_missing",
            "tests.integration.missing",
            "tests/ui/test_action_button_style.py",
            "tests.ui.test_action_button_style.py",
            "tests.ui.test_action_button_style/extra",
            "tests.ui.test_action_button_style extra",
            "tests.ui.test_action_button_style -v",
            "tests.ui.test_action_button_style.TestClass",
            "tests.support.qt_cleanup",
            "tests.integration.__init__",
            "tests.hardware.test_smoke_entry",
            "-V",
        ]
        for key in ("focus_modules", "review_modules"):
            for module in invalid:
                with self.subTest(key=key, module=module), self.assertRaises(ValueError):
                    build_plan_with_scope(**{key: (module,)})

    def test_targeted_modes_reject_mixing_and_mutual_exclusion(self):
        selected = (self.module,)
        conflicts = [
            {"layer": "offline"},
            {"layer": "ui"},
            {"layer": "integration"},
            {"integration_modules": ("tests.integration.test_independent_configuration_wizard",)},
            {"parallel": True},
            {"workers": 0},
            {"workers": 2},
            {"hardware_options": True},
            {"unittest_arguments": ("-m", "unittest", self.module, "-v")},
            {"passthrough": True},
        ]
        for key in ("focus_modules", "review_modules"):
            for conflict in conflicts:
                with self.subTest(key=key, conflict=conflict), self.assertRaises(ValueError):
                    build_plan_with_scope(**{key: selected, **conflict})
        with self.assertRaises(ValueError):
            build_plan_with_scope(
                focus_modules=selected, review_modules=selected
            )
        self.assertEqual(
            _labels(build_plan(focus_modules=selected)),
            ["编译检查", "依赖核对", f"定向测试（{self.module}）"],
        )


class TestRunnerCliValidationTests(unittest.TestCase):
    module = "tests.test_evidence_paths"

    def _assert_cli_rejects(self, argv):
        with (
            patch.object(runner, "reexec_with_configured_python", return_value=None),
            patch.object(
                runner, "execute_plan", side_effect=AssertionError("不应执行测试")
            ),
        ):
            error = io.StringIO()
            with redirect_stderr(error), self.assertRaises(SystemExit) as caught:
                runner.main(argv)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("error:", error.getvalue())

    def test_cli_rejects_conflicts_missing_evidence_and_invalid_modules_before_running(self):
        cases = [
            ["--focus", self.module, "--layer", "offline"],
            ["--focus", self.module, "--layer", "ui"],
            ["--review", self.module, "--evidence", "runner-tier/probe", "--layer", "offline"],
            ["--focus", self.module, "--integration-module",
             "tests.integration.test_independent_configuration_wizard"],
            ["--focus", self.module, "--parallel"],
            ["--focus", self.module, "--workers", "0"],
            ["--review", self.module, "--evidence", "runner-tier/probe", "--workers", "2"],
            ["--focus", self.module, "--config", "hardware/smoke_config.local.json"],
            ["--focus", self.module, "--confirm-hardware-smoke"],
            ["--focus", self.module, "--", "-m", "unittest", self.module, "-v"],
            ["--focus", self.module, "--"],
            ["--focus", self.module, "--review", self.module, "--evidence", "runner-tier/probe"],
            ["--review", self.module],
            ["--review", self.module, "--evidence", ""],
            ["--review", self.module, "--evidence", "   "],
            ["--focus", ""],
            ["--focus", "tests.ui.test_missing"],
            ["--focus", "tests.hardware.test_smoke_entry"],
            ["--focus", "tests/ui/test_action_button.py"],
            ["--focus"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self._assert_cli_rejects(argv)

    def test_cli_exits_two_for_invalid_targeted_arguments_without_output(self):
        cases = [
            ["--focus", self.module, "--layer", "offline"],
            ["--review", self.module],
            ["--focus", self.module, "--", "-m", "unittest", self.module, "-v"],
            ["--focus", "tests.hardware.test_smoke_entry"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                completed = subprocess.run(
                    [sys.executable, str(ROOT / "tools" / "run_tests.py"), *argv],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                )
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertNotIn("==>", completed.stdout)
                self.assertIn("error:", completed.stderr)


if __name__ == "__main__":
    unittest.main()
