"""门禁：测试入口保留分层、门禁顺序和并行排除清单。

``tools/run_tests.py`` 的规则仍必须是可断言的数据：纯界面改动不跑全量、UI 层先过仓库
门禁、硬件测试不进入并行全量。
"""

from collections import Counter
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.run_tests import (  # noqa: E402  (需先补齐 sys.path)
    GATE_MODULES,
    LAYERS,
    PARALLEL_EXCLUSIONS,
    PARALLEL_SERIAL_MODULES,
    Step,
    build_plan,
    execute_plan,
)


def _labels(plan):
    return [step.label for step in plan]


def _flatten(plan):
    return [argument for step in plan for argument in step.arguments]


class TestRunnerPlanTests(unittest.TestCase):
    """每个改动面的步骤顺序。"""

    def _assert_integration_coverage(self, plan):
        expected = Counter(
            ".".join(path.relative_to(ROOT).with_suffix("").parts)
            for path in (ROOT / "tests" / "integration").rglob("test_*.py")
        )
        actual = Counter()
        for step in plan:
            modules = tuple(arg for arg in step.arguments if arg.startswith("tests.integration."))
            if modules:
                self.assertEqual(len(modules), 1)
                self.assertEqual(step.arguments, ("-m", "unittest", modules[0], "-v"))
                actual.update(modules)
        self.assertTrue(expected)
        self.assertEqual(actual, expected)
        self.assertFalse(any(arg.startswith("tests.hardware.") for arg in _flatten(plan)))

    def test_every_layer_runs_compile_then_dependency_checks_first(self):
        for layer in LAYERS:
            with self.subTest(layer=layer):
                plan = build_plan(layer=layer)
                self.assertEqual(_labels(plan)[:2], ["编译检查", "依赖核对"])
                self.assertIn("tools/compile_check.py", plan[0].arguments)
                self.assertIn("tools/export_dependency_lock.py", plan[1].arguments)

    def test_compile_source_discovery_prunes_only_repository_output_roots(self):
        from tools.compile_check import python_sources

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            included = root / 'package' / 'artifacts' / 'source.py'
            included.parent.mkdir(parents=True)
            included.write_text('x = 1', encoding='utf-8')
            excluded = []
            for relative in ('artifacts/probe.py', 'test_results/probe.py', 'runs/probe.py', '.git/probe.py'):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('x = 1', encoding='utf-8')
                excluded.append(path)
            sources = set(python_sources(root))
            self.assertIn(included, sources)
            self.assertTrue(set(excluded).isdisjoint(sources))

    def test_default_layer_is_the_full_offline_suite(self):
        plan = build_plan()
        self.assertEqual(_labels(plan)[:2], ["编译检查", "依赖核对"])
        self._assert_integration_coverage(plan)
        self.assertNotIn("--parallel", _flatten(plan))
        # 每个测试目录都会被访问到：根目录模块、unit、simulation、ui、integration。
        flattened = _flatten(plan)
        self.assertTrue(any(argument.startswith("tests.") for argument in flattened))
        self.assertIn("tests/ui", flattened)
        self.assertIn("tests/unit", flattened)
        self.assertIn("tests/simulation", flattened)

    def test_a_ui_change_runs_all_gates_and_only_the_presentation_tests(self):
        plan = build_plan(layer="ui")
        self.assertEqual(_labels(plan), ["编译检查", "依赖核对", "仓库门禁", "表现层测试"])
        for module in GATE_MODULES:
            self.assertIn(module, plan[2].arguments)
        self.assertIn("tests.test_qml_release_gate", GATE_MODULES)
        self.assertIn("tests.test_qt_widget_cleanup", plan[2].arguments)
        self.assertIn("tests/ui", plan[3].arguments)
        self.assertNotIn("tests/integration", _flatten(plan))

    def test_the_integration_layer_runs_each_module_in_its_own_process(self):
        """接线层按模块分进程：一次离屏 Qt 会话跑完所有接线模块会偶发访问冲突。"""
        plan = build_plan(layer="integration")
        self.assertEqual(_labels(plan)[:3], ["编译检查", "依赖核对", "仓库门禁"])
        self.assertIn("tests.test_qt_widget_cleanup", plan[2].arguments)
        self.assertIn("tests/ui", plan[3].arguments)
        self._assert_integration_coverage(plan[4:])

    def test_integration_layer_can_select_only_affected_modules(self):
        first = "tests.integration.device_discovery.test_discovery_phase"
        second = "tests.integration.test_main_window_flow"
        plan = build_plan(layer="integration", integration_modules=(second, first, first))
        self.assertEqual(plan[:4], build_plan(layer="ui"))
        self.assertCountEqual([step.arguments for step in plan[4:]], [
            ("-m", "unittest", first, "-v"), ("-m", "unittest", second, "-v"),
        ])

    def test_module_selection_cannot_skip_gates_or_narrow_offline(self):
        selected = ("tests.integration.test_main_window_flow",)
        for options in ({}, {"layer": "ui"}, {"layer": "integration", "parallel": True},
                        {"layer": "integration", "unittest_arguments": ("-V",)}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                build_plan(integration_modules=selected, **options)
        four = [step.arguments[2] for step in build_plan(layer="integration")[4:8]]
        with self.assertRaises(ValueError):
            build_plan(layer="integration", integration_modules=four)

    def test_integration_layer_rejects_unknown_selected_modules(self):
        with self.assertRaisesRegex(ValueError, "未知接线测试模块"):
            build_plan(layer="integration", integration_modules=("tests.integration.missing",))

    def test_parallel_plan_excludes_hardware_qt_flow_and_global_scan(self):
        plan = build_plan(parallel=True, workers=2)
        self.assertEqual(_labels(plan)[2:4], ["并行离线测试", "串行补跑"])
        parallel = plan[2].arguments
        self.assertIn("pytest", parallel)
        self.assertIn("2", parallel)
        for directory in ("tests/hardware", "tests/integration"):
            self.assertIn(("--ignore", directory), tuple(zip(parallel, parallel[1:])))
        for exclusion in PARALLEL_EXCLUSIONS:
            self.assertIn(exclusion, parallel)
        for module in PARALLEL_SERIAL_MODULES:
            self.assertIn(module, plan[3].arguments)
        self._assert_integration_coverage(plan)

    def test_the_hardware_layer_never_runs_through_parallel_discovery(self):
        plan = build_plan(layer="hardware")
        self.assertEqual(_labels(plan)[-1], "硬件冒烟")
        self.assertIn("tests/hardware", plan[-1].arguments)


class TestRunnerInterpreterTests(unittest.TestCase):
    def test_the_runner_can_be_started_without_powershell(self):
        completed = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "run_tests.py"), "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        for layer in LAYERS:
            self.assertIn(layer, completed.stdout)
        self.assertIn("--integration-module", completed.stdout)

    def test_execute_plan_records_both_channels_and_exit_code(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'evidence'
            environment = dict(os.environ, AUTO_TEST_RUN_ID='test-run')
            result = execute_plan(
                (Step('probe', ('-c', "import sys; print('out'); print('err', file=sys.stderr)")),),
                environment,
                output,
            )
            self.assertEqual(result, 0)
            self.assertIn('out', (output / 'stdout.log').read_text(encoding='utf-8').splitlines())
            self.assertIn('err', (output / 'stderr.log').read_text(encoding='utf-8').splitlines())
            self.assertEqual((output / 'exit-code.txt').read_text(encoding='utf-8'), '0\n')
            self.assertIn('"status": "passed"', (output / 'metadata.json').read_text(encoding='utf-8'))

    def test_execute_plan_preserves_failed_step_exit_code(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'evidence'
            result = execute_plan(
                (Step('failure', ('-c', 'raise SystemExit(7)')),
                 Step('must-not-run', ('-c', 'raise SystemExit(0)'))),
                dict(os.environ, AUTO_TEST_RUN_ID='test-run'),
                output,
            )
            self.assertEqual(result, 7)
            self.assertEqual((output / 'exit-code.txt').read_text(encoding='utf-8'), '7\n')
            metadata = json.loads((output / 'metadata.json').read_text(encoding='utf-8'))
            self.assertEqual(metadata['steps'], [
                {'label': 'failure', 'arguments': ['-c', 'raise SystemExit(7)'], 'exit_code': 7},
            ])


if __name__ == "__main__":
    unittest.main()
