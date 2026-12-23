"""门禁：测试入口默认 fast、显式 --serial 等价性、参数冲突与并发执行契约。

默认无参数和显式 ``--layer offline`` 都进入 fast；只有显式 ``--serial`` 才保留原始串行
计划。验证两计划等价时必须用显式 serial 作为基准，避免拿默认 fast 自比。
"""

from collections import Counter
from contextlib import redirect_stdout
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import fast_scheduler  # noqa: E402
from tools import run_tests as runner  # noqa: E402
from tools.run_tests import (  # noqa: E402
    Step,
    build_plan,
    build_plan_with_scope,
    execute_plan,
)


WIZARD = "tests.integration.test_independent_configuration_wizard"


def _py(code):
    return ("-c", code)


def _base_steps():
    return (
        Step("base-compile", _py("print('base-compile')")),
        Step("base-deps", _py("print('base-deps')")),
    )


def _fast_scope():
    return {
        "mode": "offline",
        "selection": "full",
        "modules": [],
        "schedule": "fast",
    }


def _execution_environment():
    return dict(os.environ, AUTO_TEST_RUN_ID="test-fast-run")


class TestFastPlanContract(unittest.TestCase):
    """fast 计划从默认离线计划派生：模块动态覆盖恰好一次，顺序满足优先级。"""

    def _coverage(self, plan):
        counter = Counter()
        for step in plan:
            args = step.arguments
            if args[:2] == ("-m", "unittest") and "discover" in args:
                start = args[args.index("-s") + 1]
                top = args[args.index("-t") + 1] if "-t" in args else None
                counter[("discover", start, top)] += 1
            elif args[:2] == ("-m", "unittest"):
                counter.update(("module", module) for module in args[2:-1])
        return counter

    def test_fast_plan_is_equivalent_to_serial_plan_and_never_collects_hardware(self):
        serial_plan, serial_scope = build_plan_with_scope(serial=True)
        fast_plan, fast_scope = build_plan_with_scope()
        self.assertEqual(serial_plan[:2], fast_plan[:2])
        self.assertEqual(self._coverage(serial_plan), self._coverage(fast_plan))
        self.assertFalse(
            any(
                token in argument.casefold()
                for step in fast_plan
                for argument in (str(item).casefold() for item in step.arguments)
                for token in ("tests.hardware", "tests/hardware", "tests\\hardware")
            )
        )
        flattened_modules = [
            argument
            for step in fast_plan
            for argument in step.arguments
            if argument.startswith("tests.")
        ]
        self.assertEqual(
            Counter(argument for argument in flattened_modules if argument.startswith("tests.test_")),
            Counter(runner.root_test_modules()),
        )
        integration_modules = {
            ".".join(path.relative_to(ROOT).with_suffix("").parts)
            for path in (ROOT / "tests" / "integration").rglob("test_*.py")
        }
        integration_steps = [
            step
            for step in fast_plan
            if len(step.arguments) == 4
            and step.arguments[:2] == ("-m", "unittest")
            and step.arguments[2] in integration_modules
        ]
        self.assertEqual(
            Counter(step.arguments[2] for step in integration_steps),
            Counter(integration_modules),
        )
        for step in integration_steps:
            self.assertEqual(step.arguments, ("-m", "unittest", step.arguments[2], "-v"))
        self.assertEqual(fast_scope["mode"], "offline")
        self.assertEqual(fast_scope["selection"], "full")
        self.assertEqual(fast_scope["schedule"], "fast")
        self.assertGreaterEqual(fast_scope["concurrency"], 1)
        self.assertLessEqual(fast_scope["concurrency"], fast_scheduler.MAX_FAST_WORKERS)
        self.assertEqual(serial_scope["schedule"], "serial")

    def test_fast_plan_prioritises_wizard_splits_roots_and_keeps_step_roles(self):
        plan = build_plan()
        self.assertEqual(plan[:2], build_plan(serial=True)[:2])
        self.assertEqual(plan[2].arguments, ("-m", "unittest", WIZARD, "-v"))
        labels = [step.label for step in plan]
        self.assertEqual(
            labels[3:5],
            ["全量离线测试（根目录普通模块 A）", "全量离线测试（根目录普通模块 B）"],
        )
        self.assertEqual(labels[5], "表现层测试")
        self.assertEqual(labels[6], "仓库门禁（QML 发布）")
        self.assertEqual(labels[7], "仓库门禁（架构与表现层边界）")
        self.assertEqual(labels[8], "仓库门禁（其余门禁）")
        self.assertEqual(labels[-2:], ["单元测试", "仿真测试"])
        for step in plan:
            if step.label.startswith("全量离线测试（根目录普通模块"):
                self.assertTrue(set(runner.GATE_MODULES).isdisjoint(step.arguments))
                self.assertNotIn("discover", step.arguments)

    def test_default_and_explicit_offline_use_fast_while_serial_is_original(self):
        default_plan, default_scope = build_plan_with_scope()
        explicit_offline_plan, explicit_offline_scope = build_plan_with_scope(
            layer="offline"
        )
        explicit_fast_plan, explicit_fast_scope = build_plan_with_scope(fast=True)
        serial_plan, serial_scope = build_plan_with_scope(serial=True)
        serial_offline_plan, serial_offline_scope = build_plan_with_scope(
            layer="offline", serial=True
        )
        self.assertEqual(default_plan, explicit_offline_plan)
        self.assertEqual(default_plan, explicit_fast_plan)
        self.assertEqual(default_scope, explicit_offline_scope)
        self.assertEqual(serial_plan, serial_offline_plan)
        self.assertEqual(serial_scope, serial_offline_scope)
        self.assertEqual(default_scope["schedule"], "fast")
        self.assertEqual(explicit_offline_scope["schedule"], "fast")
        self.assertEqual(explicit_fast_scope["schedule"], "fast")
        self.assertEqual(serial_scope["schedule"], "serial")
        self.assertEqual(
            self._coverage(serial_plan), self._coverage(default_plan)
        )
        serial_labels = [step.label for step in serial_plan]
        self.assertIn(runner.OFFLINE_ROOT_LABEL, serial_labels)
        self.assertIn("tests/ui", [arg for step in serial_plan for arg in step.arguments])
        self.assertNotIn(runner.OFFLINE_ROOT_LABEL, [step.label for step in default_plan])

    def test_fast_plan_tracks_dynamic_root_modules_exactly_once(self):
        original = runner.root_test_modules()
        dynamic = (*original, "tests.test_zz_dynamic_schedule_probe")
        with patch.object(runner, "root_test_modules", return_value=dynamic):
            serial_plan = build_plan(serial=True)
            fast_plan = build_plan()
        self.assertEqual(self._coverage(serial_plan), self._coverage(fast_plan))
        root_modules = [
            argument
            for step in fast_plan
            for argument in step.arguments
            if argument.startswith("tests.test_")
        ]
        self.assertEqual(root_modules.count("tests.test_zz_dynamic_schedule_probe"), 1)

    def test_fast_and_serial_reject_conflicting_options(self):
        conflicts = [
            {"parallel": True},
            {"workers": 2},
            {"workers": 0},
            {"layer": "ui"},
            {"layer": "unit"},
            {"layer": "simulation"},
            {"layer": "integration"},
            {"layer": "hardware"},
            {"integration_modules": (WIZARD,)},
            {"hardware_options": True},
            {"unittest_arguments": ("-m", "unittest", "tests.test_evidence_paths", "-v")},
            {"passthrough": True},
        ]
        for flag in ("fast", "serial"):
            for conflict in conflicts:
                with self.subTest(flag=flag, conflict=conflict), self.assertRaises(ValueError):
                    build_plan_with_scope(**{flag: True, **conflict})
        with self.assertRaises(ValueError):
            build_plan_with_scope(fast=True, serial=True)
        # 用确实存在的模块验证 focus/review 与 fast/serial 的混用拒绝。
        existing = "tests.test_evidence_paths"
        for key in ("focus_modules", "review_modules"):
            for flag in ("fast", "serial"):
                with self.subTest(key=key, flag=flag), self.assertRaises(ValueError):
                    build_plan_with_scope(**{key: (existing,), flag: True})
        self.assertEqual(
            build_plan(layer="offline", fast=True), build_plan(fast=True)
        )

    def test_default_and_explicit_offline_reject_silently_ignored_options(self):
        cases = (
            {"workers": 2},
            {"workers": 0},
            {"hardware_options": True},
            {"passthrough": True},
        )
        for layer in (None, "offline"):
            for case in cases:
                with self.subTest(layer=layer, case=case), self.assertRaises(ValueError):
                    build_plan_with_scope(layer=layer, **case)

    def test_legal_counterparts_of_guarded_options_stay_available(self):
        parallel_plan, parallel_scope = build_plan_with_scope(parallel=True, workers=2)
        self.assertEqual(parallel_scope["mode"], "parallel")
        self.assertEqual(parallel_plan[2].arguments, runner.parallel_arguments(2))
        hardware_plan, hardware_scope = build_plan_with_scope(
            layer="hardware", hardware_options=True
        )
        self.assertEqual(hardware_scope["mode"], "hardware")
        self.assertEqual(
            hardware_plan[-1].arguments,
            runner.discover_arguments(runner.HARDWARE_DIRECTORY),
        )
        raw = ("-m", "unittest", "tests.test_evidence_paths", "-v")
        custom_plan, custom_scope = build_plan_with_scope(
            unittest_arguments=raw, passthrough=True
        )
        self.assertEqual(custom_scope["mode"], "custom")
        self.assertEqual(custom_plan[-1].arguments, raw)

    def test_non_offline_and_other_modes_never_opt_into_fast(self):
        module = "tests.test_evidence_paths"
        cases = (
            {"layer": "ui"},
            {"layer": "unit"},
            {"layer": "simulation"},
            {"layer": "integration"},
            {"layer": "hardware"},
            {"parallel": True},
            {"focus_modules": (module,)},
            {"review_modules": (module,)},
            {"unittest_arguments": ("-m", "unittest", module, "-v")},
        )
        for options in cases:
            with self.subTest(options=options):
                plan, scope = build_plan_with_scope(**options)
                self.assertTrue(plan)
                self.assertNotEqual(scope.get("schedule"), "fast")

    def test_fast_plan_builder_rejects_hardware_steps(self):
        plan = build_plan()
        hardware = (*plan[:2], Step("硬件", ("-m", "unittest", "tests.hardware.test_smoke_entry")), *plan[2:])
        with self.assertRaises(ValueError):
            fast_scheduler.build_fast_plan(
                hardware,
                step_factory=Step,
                unit_arguments=runner.unit_arguments,
                gate_modules=runner.GATE_MODULES,
                root_label=runner.OFFLINE_ROOT_LABEL,
            )

    def test_fast_plan_builder_keeps_every_repeated_discovery_step(self):
        plan = (
            *_base_steps(),
            Step(runner.OFFLINE_ROOT_LABEL, runner.unit_arguments("tests.test_alpha")),
            Step("单元一", runner.discover_arguments("tests/unit")),
            Step("仿真一", runner.discover_arguments("tests/simulation")),
            Step("单元二", runner.discover_arguments("tests/unit")),
            Step("仿真二", runner.discover_arguments("tests/simulation")),
        )
        fast_plan = fast_scheduler.build_fast_plan(
            plan,
            step_factory=Step,
            unit_arguments=runner.unit_arguments,
            gate_modules=runner.GATE_MODULES,
            root_label=runner.OFFLINE_ROOT_LABEL,
        )
        self.assertEqual(self._coverage(plan), self._coverage(fast_plan))
        labels = [step.label for step in fast_plan]
        self.assertEqual(labels[-4:], ["单元一", "仿真一", "单元二", "仿真二"])
        self.assertNotIn(runner.OFFLINE_ROOT_LABEL, labels)

    def test_fast_plan_builder_does_not_guess_root_step_by_label_or_modules(self):
        plan = (
            *_base_steps(),
            Step(runner.OFFLINE_ROOT_LABEL, runner.unit_arguments("tests.test_alpha")),
            Step(runner.OFFLINE_ROOT_LABEL, runner.unit_arguments("tests.test_beta")),
            Step("单元测试", runner.discover_arguments("tests/unit")),
        )
        with self.assertRaises(ValueError):
            fast_scheduler.build_fast_plan(
                plan,
                step_factory=Step,
                unit_arguments=runner.unit_arguments,
                gate_modules=runner.GATE_MODULES,
                root_label=runner.OFFLINE_ROOT_LABEL,
            )

    def test_fast_scheduler_does_not_import_entry_module(self):
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from tools import fast_scheduler; "
                "print('tools.run_tests' in sys.modules)",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "False")


class TestFastRunnerCli(unittest.TestCase):
    def _assert_cli_rejects(self, argv):
        with (
            patch.object(runner, "reexec_with_configured_python", return_value=None),
            patch.object(runner, "execute_plan", side_effect=AssertionError("不应执行测试")),
        ):
            error = io.StringIO()
            with patch("sys.stderr", error), self.assertRaises(SystemExit) as caught:
                runner.main(argv)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("error:", error.getvalue())

    def test_cli_rejects_new_flag_conflicts_before_any_test(self):
        cases = [
            ["--fast", "--parallel"],
            ["--fast", "--serial"],
            ["--fast", "--layer", "ui"],
            ["--fast", "--workers", "2"],
            ["--fast", "--integration-module", WIZARD],
            ["--fast", "--focus", "tests.test_evidence_paths"],
            ["--serial", "--parallel"],
            ["--serial", "--layer", "integration"],
            ["--serial", "--review", "tests.test_evidence_paths", "--evidence", "runner-dev/x"],
            ["--fast", "--", "-m", "unittest", "tests.test_evidence_paths", "-v"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self._assert_cli_rejects(argv)

    def test_cli_rejects_ignored_options_before_any_test(self):
        cases = [
            ["--workers", "2"],
            ["--workers", "0"],
            ["--layer", "offline", "--workers", "2"],
            ["--config", "hardware/smoke_config.local.json"],
            ["--config", ""],
            ["--confirm-hardware-smoke"],
            ["--layer", "offline", "--confirm-hardware-smoke"],
            ["--"],
            ["--layer", "offline", "--"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self._assert_cli_rejects(argv)

    def test_cli_keeps_parallel_workers_and_real_passthrough(self):
        cases = (
            (
                ["--parallel", "--workers", "2"],
                build_plan_with_scope(parallel=True, workers=2),
            ),
            (
                ["--", "-m", "unittest", "tests.test_evidence_paths", "-v"],
                build_plan_with_scope(
                    unittest_arguments=("-m", "unittest", "tests.test_evidence_paths", "-v"),
                    passthrough=True,
                ),
            ),
        )
        for argv, expected in cases:
            with self.subTest(argv=argv):
                captured = {}

                def fake_execute(plan, environment, output, scope):
                    captured.update(plan=plan, scope=scope)
                    return 0

                with (
                    patch.object(runner, "reexec_with_configured_python", return_value=None),
                    patch.object(runner, "execute_plan", side_effect=fake_execute),
                ):
                    code = runner.main(argv)
                self.assertEqual(code, 0)
                self.assertEqual(captured["plan"], expected[0])
                self.assertEqual(captured["scope"], expected[1])

    def test_cli_forwards_fast_and_serial_schedule_with_scope(self):
        for flag, schedule in (("--fast", "fast"), ("--serial", "serial")):
            with self.subTest(flag=flag):
                captured = {}

                def fake_execute(plan, environment, output, scope):
                    captured.update(plan=plan, output=output, scope=scope)
                    return 0

                output_text = io.StringIO()
                with (
                    patch.object(runner, "reexec_with_configured_python", return_value=None),
                    patch.object(runner, "execute_plan", side_effect=fake_execute),
                    patch.object(runner, "evidence_path", return_value=Path("evidence")),
                    redirect_stdout(output_text),
                ):
                    code = runner.main([flag, "--evidence", "runner-dev/fast"])
                self.assertEqual(code, 0)
                expected_plan, expected_scope = build_plan_with_scope(**{flag[2:]: True})
                self.assertEqual(captured["plan"], expected_plan)
                self.assertEqual(captured["scope"], expected_scope)
                self.assertEqual(captured["scope"]["schedule"], schedule)
                self.assertEqual(captured["output"], Path("evidence"))
                self.assertIn(f"调度: {schedule}", output_text.getvalue())

    def test_cli_help_lists_fast_and_serial(self):
        completed = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "run_tests.py"), "--help"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("--fast", completed.stdout)
        self.assertIn("--serial", completed.stdout)
        self.assertIn("默认路径", completed.stdout)
        self.assertIn("复现/对照", completed.stdout)

    def test_cli_without_flags_uses_fast_schedule(self):
        captured = {}

        def fake_execute(plan, environment, output, scope):
            captured.update(plan=plan, output=output, scope=scope)
            return 0

        output_text = io.StringIO()
        with (
            patch.object(runner, "reexec_with_configured_python", return_value=None),
            patch.object(runner, "execute_plan", side_effect=fake_execute),
            patch.object(runner, "evidence_path", return_value=Path("evidence")),
            redirect_stdout(output_text),
        ):
            code = runner.main(["--evidence", "runner-dev/default"])
        self.assertEqual(code, 0)
        expected_plan, expected_scope = build_plan_with_scope()
        self.assertEqual(captured["plan"], expected_plan)
        self.assertEqual(captured["scope"], expected_scope)
        self.assertEqual(captured["scope"]["schedule"], "fast")
        self.assertIn("调度: fast", output_text.getvalue())

    def test_cli_exits_two_for_fast_conflict_without_output(self):
        completed = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "run_tests.py"), "--fast", "--parallel"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        )
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertNotIn("==>", completed.stdout)
        self.assertIn("error:", completed.stderr)


class TestFastExecution(unittest.TestCase):
    def test_first_failure_stops_dispatch_and_drains_in_flight_with_isolated_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "must-not-run.txt"
            marker_b = root / "in-flight-b.txt"
            output = root / "evidence"
            plan = (
                *_base_steps(),
                Step("failing", _py(
                    "import sys, time; time.sleep(0.05); print('A-out'); "
                    "print('A-err', file=sys.stderr); sys.exit(3)"
                )),
                Step("in-flight", _py(
                    f"import time; from pathlib import Path; time.sleep(0.35); "
                    f"Path({str(marker_b)!r}).write_text('done', encoding='utf-8'); "
                    "print('B-out')"
                )),
                Step("not-dispatched", _py(
                    f"from pathlib import Path; Path({str(marker)!r}).write_text('bad', encoding='utf-8')"
                )),
                Step("also-not-dispatched", _py("print('D-out')")),
            )
            with patch.object(fast_scheduler, "worker_limit", return_value=2):
                code = execute_plan(
                    plan, _execution_environment(), output, _fast_scope()
                )
            self.assertEqual(code, 3)
            self.assertFalse(marker.exists())
            self.assertTrue(marker_b.exists())
            self.assertEqual((output / "exit-code.txt").read_text(encoding="utf-8"), "3\n")
            metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["status"], "failed")
            self.assertEqual(metadata["scope"]["schedule"], "fast")
            self.assertEqual(metadata["max_workers"], 2)
            labels = [step["label"] for step in metadata["steps"]]
            self.assertEqual(labels, ["base-compile", "base-deps", "failing", "in-flight"])
            by_label = {step["label"]: step for step in metadata["steps"]}
            self.assertEqual(by_label["failing"]["exit_code"], 3)
            self.assertEqual(by_label["in-flight"]["exit_code"], 0)
            self.assertGreaterEqual(by_label["in-flight"]["duration_seconds"], 0.3)
            for label in ("failing", "in-flight"):
                step = by_label[label]
                self.assertEqual(step["command"][0], sys.executable)
                self.assertEqual(step["command"][1:], step["arguments"])
                self.assertGreaterEqual(step["duration_seconds"], 0)
                self.assertTrue((output / step["stdout_log"]).is_file())
                self.assertTrue((output / step["stderr_log"]).is_file())
            failing_stdout = (output / by_label["failing"]["stdout_log"]).read_text(encoding="utf-8")
            in_flight_stdout = (output / by_label["in-flight"]["stdout_log"]).read_text(encoding="utf-8")
            self.assertIn("A-out", failing_stdout)
            self.assertNotIn("B-out", failing_stdout)
            self.assertIn("B-out", in_flight_stdout)
            self.assertNotIn("A-out", in_flight_stdout)
            self.assertIn(
                "A-err",
                (output / by_label["failing"]["stderr_log"]).read_text(encoding="utf-8"),
            )
            parent_stdout = (output / "stdout.log").read_text(encoding="utf-8")
            parent_stderr = (output / "stderr.log").read_text(encoding="utf-8")
            self.assertIn("base-compile", parent_stdout)
            self.assertIn("A-out", parent_stdout)
            self.assertIn("B-out", parent_stdout)
            self.assertIn("A-err", parent_stderr)
            self.assertNotIn("D-out", parent_stdout)

    def test_compile_or_dependency_failure_prevents_fast_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "concurrent-marker.txt"
            output = root / "evidence"
            plan = (
                Step("compile-fail", _py("print('compile-bad'); raise SystemExit(9)")),
                Step("deps-never", _py("print('deps')")),
                Step("concurrent-never", _py(
                    f"from pathlib import Path; Path({str(marker)!r}).write_text('bad')"
                )),
            )
            code = execute_plan(plan, _execution_environment(), output, _fast_scope())
            self.assertEqual(code, 9)
            self.assertFalse(marker.exists())
            metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual([step["label"] for step in metadata["steps"]], ["compile-fail"])
            self.assertEqual(metadata["steps"][0]["exit_code"], 9)
            self.assertEqual(metadata["status"], "failed")

    def test_native_exit_code_is_preserved_in_result_metadata_and_file(self):
        # Windows 下 SystemExit(-1073741819) 产生的原生退出码为 0xC0000005。
        expected = 0xC0000005 if os.name == "nt" else 5
        child_status = -1073741819 if os.name == "nt" else 5
        plan = (
            *_base_steps(),
            Step("native-crash", _py(f"raise SystemExit({child_status})")),
        )
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "evidence"
            with patch.object(fast_scheduler, "worker_limit", return_value=2):
                code = execute_plan(plan, _execution_environment(), output, _fast_scope())
            self.assertEqual(code, expected)
            self.assertNotEqual(code, 0)
            metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["steps"][-1]["exit_code"], expected)
            self.assertEqual(metadata["status"], "failed")
            self.assertEqual(
                (output / "exit-code.txt").read_text(encoding="utf-8"), f"{expected}\n"
            )

    def test_successful_parallel_steps_keep_complete_non_interleaved_logs(self):
        code_a = (
            "import time\n"
            "for i in range(3):\n"
            "    print(f'A-{i}')\n"
            "    time.sleep(0.02)\n"
        )
        code_b = (
            "import time\n"
            "for i in range(3):\n"
            "    print(f'B-{i}', file=__import__('sys').stderr)\n"
            "    time.sleep(0.02)\n"
        )
        plan = (
            *_base_steps(),
            Step("step-a", _py(code_a)),
            Step("step-b", _py(code_b)),
        )
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "evidence"
            with patch.object(fast_scheduler, "worker_limit", return_value=2):
                code = execute_plan(plan, _execution_environment(), output, _fast_scope())
            elapsed = time.monotonic() - started
            self.assertEqual(code, 0)
            self.assertLess(elapsed, 10)
            metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["status"], "passed")
            by_label = {step["label"]: step for step in metadata["steps"]}
            self.assertIn("A-0", (output / by_label["step-a"]["stdout_log"]).read_text(encoding="utf-8"))
            self.assertNotIn("B-", (output / by_label["step-a"]["stdout_log"]).read_text(encoding="utf-8"))
            self.assertIn("B-0", (output / by_label["step-b"]["stderr_log"]).read_text(encoding="utf-8"))
            self.assertNotIn("A-", (output / by_label["step-b"]["stderr_log"]).read_text(encoding="utf-8"))
            parent_stdout = (output / "stdout.log").read_text(encoding="utf-8")
            self.assertEqual(parent_stdout.count("A-0"), 1)
            self.assertIn("==> step-a", parent_stdout)
            self.assertIn("==> step-b", parent_stdout)
            self.assertEqual((output / "exit-code.txt").read_text(encoding="utf-8"), "0\n")

    def test_execution_without_evidence_directory_still_returns_status(self):
        plan = (*_base_steps(), Step("step-a", _py("print('A-out')")))
        with patch.object(fast_scheduler, "worker_limit", return_value=2):
            code = execute_plan(plan, _execution_environment(), None, _fast_scope())
        self.assertEqual(code, 0)

    def test_keyboard_interrupt_reclaims_running_processes_and_returns_130(self):
        long_code = "import time; time.sleep(30)"
        plan = (
            *_base_steps(),
            Step("long-a", _py(long_code)),
            Step("long-b", _py(long_code)),
            Step("never", _py("print('never')")),
        )
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "evidence"
            with (
                patch.object(fast_scheduler, "worker_limit", return_value=2),
                patch.object(fast_scheduler, "_wait_step", side_effect=KeyboardInterrupt),
            ):
                started = time.monotonic()
                code = execute_plan(plan, _execution_environment(), output, _fast_scope())
                elapsed = time.monotonic() - started
            self.assertEqual(code, 130)
            self.assertLess(elapsed, 10)
            self.assertEqual((output / "exit-code.txt").read_text(encoding="utf-8"), "130\n")
            metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["status"], "interrupted")
            labels = [step["label"] for step in metadata["steps"]]
            self.assertEqual(labels, ["base-compile", "base-deps", "long-a", "long-b"])
            for step in metadata["steps"][2:]:
                self.assertNotEqual(step["exit_code"], 0)
                self.assertGreaterEqual(step["duration_seconds"], 0)
            self.assertNotIn("never", labels)

    def test_unexpected_scheduler_error_is_not_reported_as_success(self):
        long_code = "import time; time.sleep(30)"
        plan = (*_base_steps(), Step("long-a", _py(long_code)))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "evidence"
            with (
                patch.object(fast_scheduler, "worker_limit", return_value=2),
                patch.object(fast_scheduler, "_wait_step", side_effect=RuntimeError("boom")),
            ):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    execute_plan(plan, _execution_environment(), output, _fast_scope())
            metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["status"], "failed")
            self.assertIn("RuntimeError: boom", metadata["error"])
            self.assertEqual((output / "exit-code.txt").read_text(encoding="utf-8"), "1\n")
            self.assertNotEqual(metadata["steps"][-1]["exit_code"], 0)

    def test_launch_oserror_is_recorded_as_127_and_stops_dispatch(self):
        plan = (*_base_steps(), Step("cannot-start", _py("print('never')")))
        real_popen = subprocess.Popen

        def selective_popen(command, *args, **kwargs):
            if "never" in " ".join(str(part) for part in command):
                raise OSError("simulated launch failure")
            return real_popen(command, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "evidence"
            with (
                patch.object(fast_scheduler, "worker_limit", return_value=2),
                patch.object(fast_scheduler.subprocess, "Popen", side_effect=selective_popen),
            ):
                code = execute_plan(plan, _execution_environment(), output, _fast_scope())
            self.assertEqual(code, 127)
            metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["status"], "failed")
            self.assertEqual(metadata["steps"][-1]["exit_code"], 127)
            stderr_log = output / metadata["steps"][-1]["stderr_log"]
            self.assertIn("无法启动", stderr_log.read_text(encoding="utf-8"))

    def test_missing_step_log_preserves_failure_code_and_other_logs(self):
        plan = (
            *_base_steps(),
            Step("failing", _py(
                "import sys; print('A-out'); print('A-err', file=sys.stderr); sys.exit(3)"
            )),
            Step("in-flight", _py("print('B-out')")),
        )
        real_read_text = Path.read_text

        def damaged_read_text(path, *args, **kwargs):
            if path.parent.name == "02" and path.name == "stdout.log":
                raise OSError("simulated damaged step log")
            return real_read_text(path, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "evidence"
            with (
                patch.object(fast_scheduler, "worker_limit", return_value=2),
                patch.object(Path, "read_text", damaged_read_text),
            ):
                code = execute_plan(plan, _execution_environment(), output, _fast_scope())
            self.assertEqual(code, 3)
            metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["status"], "failed")
            self.assertEqual((output / "exit-code.txt").read_text(encoding="utf-8"), "3\n")
            by_label = {step["label"]: step for step in metadata["steps"]}
            self.assertEqual(by_label["failing"]["exit_code"], 3)
            self.assertIn("读取失败", by_label["failing"]["log_errors"][0])
            self.assertEqual(metadata["log_errors"][0]["label"], "failing")
            parent_stdout = (output / "stdout.log").read_text(encoding="utf-8")
            parent_stderr = (output / "stderr.log").read_text(encoding="utf-8")
            self.assertIn("B-out", parent_stdout)
            self.assertIn("A-err", parent_stderr)

    def test_all_passing_steps_with_unreadable_log_are_not_reported_green(self):
        plan = (*_base_steps(), Step("step-a", _py("print('A-out')")))
        real_read_text = Path.read_text

        def damaged_read_text(path, *args, **kwargs):
            if path.parent.name == "02" and path.name == "stderr.log":
                raise OSError("simulated lost step log")
            return real_read_text(path, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "evidence"
            with (
                patch.object(fast_scheduler, "worker_limit", return_value=2),
                patch.object(Path, "read_text", damaged_read_text),
            ):
                code = execute_plan(plan, _execution_environment(), output, _fast_scope())
            self.assertEqual(code, 1)
            metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["status"], "failed")
            self.assertEqual((output / "exit-code.txt").read_text(encoding="utf-8"), "1\n")
            by_label = {step["label"]: step for step in metadata["steps"]}
            self.assertEqual(by_label["step-a"]["exit_code"], 0)
            self.assertIn("读取失败", by_label["step-a"]["log_errors"][0])
            self.assertIn("A-out", (output / "stdout.log").read_text(encoding="utf-8"))

    def test_non_evidence_console_encoding_replaces_unencodable_characters(self):
        plan = (
            *_base_steps(),
            Step("unicode", _py(
                "print('中文 \\u2713 \\U0001F600')"
            )),
        )
        stdout_buffer = io.BytesIO()
        stderr_buffer = io.BytesIO()
        ascii_stdout = io.TextIOWrapper(stdout_buffer, encoding="ascii", errors="strict")
        ascii_stderr = io.TextIOWrapper(stderr_buffer, encoding="ascii", errors="strict")
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(fast_scheduler, "worker_limit", return_value=2),
                patch.object(sys, "stdout", ascii_stdout),
                patch.object(sys, "stderr", ascii_stderr),
            ):
                code = execute_plan(
                    plan, _execution_environment(), None, _fast_scope()
                )
        ascii_stdout.flush()
        ascii_stderr.flush()
        self.assertEqual(code, 0)
        printed = stdout_buffer.getvalue().decode("ascii")
        self.assertIn("??", printed)
        self.assertIn("unicode", printed)


if __name__ == "__main__":
    unittest.main()
