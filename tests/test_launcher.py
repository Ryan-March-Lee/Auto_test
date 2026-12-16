import inspect
import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import launcher
import launch_qml


CONFIG_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "config_driver_enabled_no_assignment.json"
)


class LauncherTests(unittest.TestCase):
    def test_run_inspection_prints_failure_stage_and_error(self):
        from domain.run.models import RunManifest, RunStatus, StageRecord, StageStatus

        manifest = RunManifest(
            run_id="20261022T153000Z_a1b2c3d4",
            created_at="2026-10-22T15:30:00Z",
            status=RunStatus.FAILED,
            stages={
                "cable_loss": StageRecord("cable_loss", StageStatus.FAILED, error="仪器超时"),
                "driver_mapping": StageRecord("driver_mapping"),
                "amplifier": StageRecord("amplifier"),
            },
        )
        output = io.StringIO()
        with patch("infrastructure.persistence.run_repository.RunRepository") as repository_type:
            repository_type.return_value.load_manifest.return_value = manifest
            with redirect_stdout(output):
                self.assertEqual(launcher.inspect_run(manifest.run_id), launcher.EXIT_SUCCESS)
        self.assertIn("状态: failed", output.getvalue())
        self.assertIn("阶段 cable_loss: failed", output.getvalue())
        self.assertIn("错误: 仪器超时", output.getvalue())

    def test_bad_manifest_fails_closed_for_list_inspect_and_pending_recovery(self):
        from infrastructure.persistence.operation_log import iter_operations
        from infrastructure.persistence.run_coordinator import run_lock_identity
        from infrastructure.persistence.run_repository import RunRepository

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            runs = RunRepository(root)
            run_id = "20261207T010203Z_abcdef12"
            layout, _ = runs.create_run({}, run_id=run_id)
            target = layout.results_dir / "result.json"
            target.write_text('{"ok": true}', encoding="utf-8")
            runs.register_file(run_id, target)
            with patch(
                "infrastructure.persistence.run_repository.save_run_manifest",
                side_effect=KeyboardInterrupt("process crashed"),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    runs.discard_file(run_id, "results/result.json")
            identity = run_lock_identity(root, "recovery")
            _path, record = next(iter_operations(identity))
            operation_id = record["operation_id"]
            quarantine = Path(record["details"]["quarantine"])
            layout.manifest_path.write_text("{bad", encoding="utf-8")
            corrupt_manifest = layout.manifest_path.read_bytes()

            output = io.StringIO()
            error = io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                code = launcher.main(["--list-runs", "--runs-root", str(root)])
            self.assertEqual(code, launcher.EXIT_SUCCESS, error.getvalue())
            self.assertIn(f"{run_id}\t无效:", output.getvalue())
            self.assertNotIn(f"{run_id}\tcreated", output.getvalue())

            error = io.StringIO()
            with redirect_stderr(error):
                code = launcher.main(["--run-id", run_id, "--runs-root", str(root)])
            self.assertEqual(code, launcher.EXIT_RUN_INVALID)
            self.assertIn("运行无效", error.getvalue())

            error = io.StringIO()
            with redirect_stderr(error):
                code = launcher.main(["--recover-pending", "--runs-root", str(root)])
            self.assertEqual(code, launcher.EXIT_RUN_INTEGRITY_ERROR)
            self.assertIn(operation_id, error.getvalue())
            self.assertIn("人工核查", error.getvalue())
            self.assertTrue(quarantine.is_file())
            self.assertFalse(target.exists())
            self.assertEqual(layout.manifest_path.read_bytes(), corrupt_manifest)

    def test_resume_run_does_not_allow_completed_run(self):
        from domain.run.models import RunManifest, RunStatus, StageRecord

        manifest = RunManifest(
            run_id="20261022T153000Z_a1b2c3d4",
            created_at="2026-10-22T15:30:00Z",
            status=RunStatus.COMPLETED,
            stages={name: StageRecord(name) for name in ("cable_loss", "driver_mapping", "amplifier")},
        )
        error = io.StringIO()
        with patch("infrastructure.persistence.run_repository.RunRepository") as repository_type:
            repository_type.return_value.load_manifest.return_value = manifest
            with redirect_stderr(error):
                self.assertEqual(
                    launcher.inspect_run(manifest.run_id, resume=True), launcher.EXIT_RUN_NOT_RESUMABLE
                )
        self.assertIn("已处于终态 completed", error.getvalue())
        repository_type.return_value.verify_file.assert_not_called()

    def test_resume_run_rejects_running_manifest(self):
        from domain.run.models import RunManifest, RunStatus, StageRecord

        manifest = RunManifest(
            run_id="20261022T153000Z_a1b2c3d4",
            created_at="2026-10-22T15:30:00Z",
            status=RunStatus.RUNNING,
            stages={name: StageRecord(name) for name in ("cable_loss", "driver_mapping", "amplifier")},
        )
        error = io.StringIO()
        with patch("infrastructure.persistence.run_repository.RunRepository") as repository_type:
            repository_type.return_value.load_manifest.return_value = manifest
            with redirect_stderr(error):
                code = launcher.inspect_run(manifest.run_id, resume=True)
        self.assertEqual(code, launcher.EXIT_RUN_NOT_RESUMABLE)
        self.assertIn("仍处于 running", error.getvalue())
        repository_type.return_value.update_manifest.assert_not_called()

    def test_inspection_can_use_external_runs_root(self):
        from domain.run.models import RunManifest, RunStatus, StageRecord

        manifest = RunManifest(
            run_id="20261022T153000Z_a1b2c3d4",
            created_at="2026-10-22T15:30:00Z",
            status=RunStatus.CREATED,
            stages={name: StageRecord(name) for name in ("cable_loss", "driver_mapping", "amplifier")},
        )
        with patch("infrastructure.persistence.run_repository.RunRepository") as repository_type:
            repository_type.return_value.load_manifest.return_value = manifest
            with redirect_stdout(io.StringIO()):
                launcher.inspect_run(manifest.run_id, runs_root="archive/runs")
        repository_type.assert_called_once_with(root="archive/runs")

    def test_cli_dispatches_verify_run_and_runs_root(self):
        with patch.object(launcher, "inspect_run", return_value=launcher.EXIT_SUCCESS) as inspect:
            with redirect_stdout(io.StringIO()):
                code = launcher.main(["--verify-run", "run-a", "--runs-root", "archive/runs"])
        self.assertEqual(code, launcher.EXIT_SUCCESS)
        inspect.assert_called_once_with("run-a", verify=True, runs_root="archive/runs")

    def test_recovery_commands_dispatch_before_gui_checks(self):
        for option, function in (
            ("--list-pending-recovery", "list_pending_recovery"),
            ("--recover-pending", "recover_pending"),
        ):
            with patch.object(launcher, function, return_value=launcher.EXIT_SUCCESS) as command, patch.object(
                launcher, "check_environment", side_effect=AssertionError("不应检查 GUI 环境")
            ), patch.object(
                launcher, "setup_logging", side_effect=AssertionError("不应初始化日志")
            ):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        launcher.main([option, "--runs-root", "archive/runs"]),
                        launcher.EXIT_SUCCESS,
                    )
            command.assert_called_once_with(runs_root="archive/runs")

    def test_terminal_accounting_commands_dispatch_before_gui_checks(self):
        cases = (
            (["--pending-terminal", "run-a", "--runs-root", "archive/runs"],
             "list_pending_terminal", ("run-a",), {"runs_root": "archive/runs"}),
            (["--retry-terminal", "run-a", "--runs-root", "archive/runs"],
             "retry_terminal", ("run-a",), {"operation_id": None, "runs_root": "archive/runs"}),
            (["--retry-terminal", "run-a", "--operation-id", "op-1"],
             "retry_terminal", ("run-a",), {"operation_id": "op-1", "runs_root": None}),
        )
        for arguments, function, positional, expected in cases:
            with patch.object(launcher, function, return_value=launcher.EXIT_SUCCESS) as command, patch.object(
                launcher, "check_environment", side_effect=AssertionError("不应检查 GUI 环境")
            ), patch.object(
                launcher, "setup_logging", side_effect=AssertionError("不应初始化日志")
            ), patch.object(
                launcher, "recover_pending", side_effect=AssertionError("不得进入删除恢复")
            ):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(launcher.main(arguments), launcher.EXIT_SUCCESS)
            command.assert_called_once_with(*positional, **expected)

    def test_artifact_repair_commands_dispatch_before_gui_checks(self):
        cases = (
            (["--repair-artifacts", "run-a", "--runs-root", "archive/runs"],
             {"retry_failed": False, "runs_root": "archive/runs"}),
            (["--repair-artifacts", "run-a", "--retry-failed"],
             {"retry_failed": True, "runs_root": None}),
        )
        for arguments, expected in cases:
            with patch.object(
                launcher, "repair_artifacts", return_value=launcher.EXIT_SUCCESS
            ) as command, patch.object(
                launcher, "check_environment", side_effect=AssertionError("不应检查 GUI 环境")
            ), patch.object(
                launcher, "setup_logging", side_effect=AssertionError("不应初始化日志")
            ), patch.object(
                launcher, "recover_pending", side_effect=AssertionError("不得进入删除恢复")
            ):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(launcher.main(arguments), launcher.EXIT_SUCCESS)
            command.assert_called_once_with("run-a", **expected)

    def test_empty_artifact_repair_run_id_is_dispatched_for_validation(self):
        with patch.object(
            launcher, "repair_artifacts", return_value=launcher.EXIT_RUN_INVALID
        ) as command, patch.object(
            launcher, "check_environment", side_effect=AssertionError("不得启动 GUI")
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    launcher.main(["--repair-artifacts", ""]), launcher.EXIT_RUN_INVALID
                )
        command.assert_called_once_with("", retry_failed=False, runs_root=None)

    def test_retry_failed_requires_repair_artifacts(self):
        error = io.StringIO()
        with redirect_stderr(error):
            self.assertEqual(launcher.main(["--retry-failed"]), 2)
        self.assertIn("--retry-failed", error.getvalue())
        self.assertIn("--repair-artifacts", error.getvalue())

    def test_operation_id_requires_retry_terminal(self):
        error = io.StringIO()
        with redirect_stderr(error):
            self.assertEqual(launcher.main(["--pending-terminal", "run-a", "--operation-id", "op-1"]), 2)
        self.assertIn("--operation-id", error.getvalue())

    def test_read_only_run_commands_never_enter_recovery(self):
        commands = (
            (["--list-runs"], "list_runs", {}),
            (["--run-id", "run"], "inspect_run", {"run_id": "run", "runs_root": None}),
            (["--verify-run", "run"], "inspect_run", {"run_id": "run", "verify": True, "runs_root": None}),
            (["--resume-run", "run"], "inspect_run", {"run_id": "run", "resume": True, "runs_root": None}),
        )
        for arguments, function, expected in commands:
            with patch.object(launcher, function, return_value=launcher.EXIT_SUCCESS), patch.object(
                launcher, "recover_pending", side_effect=AssertionError("只读命令不得续清")
            ), patch.object(
                launcher, "list_pending_recovery", side_effect=AssertionError("只读命令不得发现待恢复项")
            ), patch.object(
                launcher, "retry_terminal", side_effect=AssertionError("只读命令不得重放终态")
            ), patch.object(
                launcher, "repair_artifacts", side_effect=AssertionError("只读命令不得修复产物")
            ):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(launcher.main(arguments), launcher.EXIT_SUCCESS)

    def test_help_returns_success(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(launcher.main(["--help"]), launcher.EXIT_SUCCESS)

    def test_validate_config_returns_success_for_current_config(self):
        with patch.object(launcher, "validate_config_file", return_value=launcher.ConfigValidationResult([], [])):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(launcher.main(["--validate-config"]), launcher.EXIT_SUCCESS)

    def test_validate_config_returns_config_error_without_importing_gui(self):
        from domain.configuration.types import ConfigIssue

        invalid_result = launcher.ConfigValidationResult(
            errors=[ConfigIssue("error", "test", "invalid")],
            warnings=[],
        )
        with patch.object(launcher, "validate_config_file", return_value=invalid_result):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(launcher.main(["--validate-config"]), launcher.EXIT_CONFIG_ERROR)

    def test_validate_missing_file_returns_file_error(self):
        with patch.object(launcher, "validate_config_file", side_effect=FileNotFoundError):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(launcher.validate_default_config(), launcher.EXIT_CONFIG_FILE_ERROR)

    def test_validate_config_falls_back_to_the_shipped_template(self):
        valid_result = launcher.ConfigValidationResult([], [])
        stdout = io.StringIO()
        with patch.object(
            launcher,
            "validate_config_file",
            side_effect=[FileNotFoundError, valid_result],
        ) as validate, patch.object(
            launcher,
            "selected_config_template",
            return_value=Path("config.default.json"),
        ) as template:
            with redirect_stdout(stdout):
                code = launcher.validate_default_config()

        self.assertEqual(code, launcher.EXIT_SUCCESS)
        self.assertEqual(validate.call_count, 2)
        template.assert_called_once_with(launcher.PROJECT_ROOT)
        self.assertIn("config.default.json", stdout.getvalue())

    def test_validate_config_accepts_the_official_fixture_config(self):
        with patch("infrastructure.config.json_io.CONFIG_FILE", CONFIG_FIXTURE):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(launcher.validate_default_config(), launcher.EXIT_SUCCESS)

    def test_validate_config_rejects_invalid_formal_settle_delay(self):
        document = json.loads(CONFIG_FIXTURE.read_text(encoding="utf-8"))
        document["test_plan"]["other_parameters"]["settle_delay_s"] = 61
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            with patch("infrastructure.config.json_io.CONFIG_FILE", path):
                error = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(error):
                    code = launcher.main(["--validate-config"])
        self.assertEqual(code, launcher.EXIT_CONFIG_ERROR)
        self.assertIn("other_parameters.settle_delay_s", error.getvalue())

    def test_validate_config_rejects_flat_config_without_official_sections(self):
        """只有扁平硬件字段的配置不能被 ``--validate-config`` 放行（步骤 5 契约）。"""
        document = json.loads(CONFIG_FIXTURE.read_text(encoding="utf-8"))
        for key in ("schema_version", "test_plan", "run_mapping"):
            document.pop(key, None)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            with patch("infrastructure.config.json_io.CONFIG_FILE", path):
                error = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(error):
                    code = launcher.validate_default_config()
        self.assertEqual(code, launcher.EXIT_CONFIG_ERROR)
        self.assertIn("test_plan", error.getvalue())

    def test_unknown_argument_returns_argument_error(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(launcher.main(["--unknown-option"]), 2)

    def test_retired_gui_argument_is_rejected_as_argument_error(self):
        """技术债步骤 12：--gui 已退役，未知参数按 argparse 标准错误退出。"""
        standard_error = io.StringIO()
        with redirect_stderr(standard_error):
            self.assertEqual(launcher.main(["--gui"]), 2)
        self.assertIn("--gui", standard_error.getvalue())

    def test_argument_parser_has_no_retired_gui_flag(self):
        parser = launcher.build_argument_parser()
        with redirect_stdout(io.StringIO()):
            parsed = parser.parse_args([])
        self.assertFalse(hasattr(parsed, "gui"))
        self.assertNotIn("--gui", parser.format_help())
        self.assertIn("--silent", parser.format_help())

    def test_help_does_not_advertise_retired_arguments(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(launcher.main(["--help"]), launcher.EXIT_SUCCESS)
        self.assertNotIn("--gui", output.getvalue())

    def test_help_documents_the_widgets_rollback_entry(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(launcher.main(["--help"]), launcher.EXIT_SUCCESS)
        help_text = output.getvalue()
        self.assertIn("--widgets", help_text)
        self.assertIn("回退", help_text)
        self.assertIn("原 Widgets 混合窗口", help_text)
        self.assertIn("默认启动独立 Qt Quick 窗口", help_text)
        self.assertIn("与默认入口相同", help_text)
        self.assertIn("--widgets", launcher.build_argument_parser().format_help())

    def test_widgets_rollback_and_quick_preview_are_mutually_exclusive(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(
                launcher.main(["--widgets", "--quick-preview"]),
                2,
            )

    def test_check_and_validate_config_are_mutually_exclusive(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(launcher.main(["--check", "--validate-config"]), 2)

    def test_validate_config_does_not_check_packages(self):
        with patch.object(launcher, "validate_config_file", return_value=launcher.ConfigValidationResult([], [])), patch.object(
            launcher, "check_packages", side_effect=AssertionError("不应检查依赖")
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(launcher.main(["--validate-config"]), launcher.EXIT_SUCCESS)

    def test_normal_start_with_missing_dependency_does_not_validate_or_launch(self):
        packages = {"required": {"required": True, "installed": False, "version": "", "error": "未找到模块"}}
        with patch.object(launcher, "check_environment", return_value=True), patch.object(
            launcher, "check_packages", return_value=packages
        ), patch.object(launcher, "validate_default_config", side_effect=AssertionError("不应校验配置")), patch.object(
            launcher, "launch_gui", side_effect=AssertionError("不应启动 GUI")
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(launcher.main(["--silent"]), launcher.EXIT_DEPENDENCY_ERROR)

    def test_gui_entry_defaults_to_mixed_window_and_exposes_qml_preview(self):
        self.assertFalse(hasattr(launcher, "get_gui_version"))
        self.assertFalse(hasattr(launcher, "launch_gui_version"))
        parameters = inspect.signature(launcher.launch_gui).parameters
        self.assertEqual(list(parameters), ["silent", "quick_preview", "widgets"])
        self.assertIs(parameters["silent"].default, False)
        self.assertIs(parameters["quick_preview"].default, False)
        self.assertIs(parameters["widgets"].default, False)

    def test_default_entry_starts_the_original_mixed_window(self):
        mixed = types.ModuleType("presentation.qt.main_window")
        mixed.main = Mock()
        preview = types.ModuleType("presentation.qt.quick.configuration_window")
        preview.run_application = Mock(return_value=0)
        with patch.dict(sys.modules, {mixed.__name__: mixed, preview.__name__: preview}):
            self.assertTrue(launcher.launch_gui(silent=True))
            mixed.main.assert_called_once_with()
            preview.run_application.assert_not_called()

    def test_quick_preview_starts_qml_and_preserves_diagnostics(self):
        mixed = types.ModuleType("presentation.qt.main_window")
        mixed.main = Mock()
        preview = types.ModuleType("presentation.qt.quick.configuration_window")
        preview.run_application = Mock(return_value=0)
        with patch.dict(sys.modules, {mixed.__name__: mixed, preview.__name__: preview}):
            self.assertTrue(launcher.launch_gui(quick_preview=True, silent=True))
            preview.run_application.assert_called_once_with([])
            mixed.main.assert_not_called()
            preview.run_application.side_effect = RuntimeError("ConfigurationWindow.qml:4:5: MissingPage")
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertFalse(launcher.launch_gui(quick_preview=True, silent=True))
            self.assertIn("ConfigurationWindow.qml:4:5", stderr.getvalue())
            mixed.main.assert_not_called()

    def test_default_and_quick_preview_report_nonzero_qml_exit(self):
        preview = types.ModuleType("presentation.qt.quick.configuration_window")
        preview.run_application = Mock(return_value=1)
        diagnostics = []
        with patch.dict(sys.modules, {preview.__name__: preview}), patch.object(
            launcher, "check_environment", return_value=True
        ), patch.object(launcher, "check_packages", return_value={}), patch.object(
            launcher, "check_dependency_lock"
        ), patch.object(launcher, "setup_logging"):
            for entry_args in ([], ["--quick-preview"]):
                stderr = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    self.assertEqual(
                        launcher.main(["--silent", *entry_args]),
                        launcher.EXIT_GUI_ERROR,
                    )
                diagnostics.append(stderr.getvalue())

        self.assertEqual(diagnostics[0], diagnostics[1])
        self.assertIn("GUI 启动失败: 独立 QML 窗口返回退出码 1", diagnostics[0])
        self.assertEqual(preview.run_application.call_count, 2)

    def test_widgets_fallback_and_quick_preview_route_only_gui_commands(self):
        with (patch.object(launcher, "check_environment", return_value=True),
              patch.object(launcher, "check_packages", return_value={}),
              patch.object(launcher, "check_dependency_lock"),
              patch.object(launcher, "setup_logging"),
              patch.object(launcher, "launch_gui", return_value=True) as launch):
            for args, preview, widgets in (
                ([], True, False),
                (["--quick-preview"], True, False),
                (["--widgets"], False, True),
            ):
                self.assertEqual(launcher.main(["--silent", *args]), launcher.EXIT_SUCCESS)
                launch.assert_called_with(
                    silent=True, quick_preview=preview, widgets=widgets
                )
            launch.reset_mock()
            with redirect_stderr(io.StringIO()):
                for args in (["--check"], ["--validate-config"], ["--list-runs"],
                             ["--run-id", "run"], ["--verify-run", "run"], ["--resume-run", "run"]):
                    self.assertEqual(launcher.main(["--widgets", *args]), 2)
            launch.assert_not_called()

    def test_launch_qml_wrapper_uses_the_default_launcher_entry(self):
        interpreter = Path(__file__).resolve()
        with patch.object(launch_qml, "configured_python", return_value=interpreter), patch.object(
            launch_qml.subprocess, "run", return_value=Mock(returncode=0)
        ) as run:
            self.assertEqual(launch_qml.main(), 0)
        run.assert_called_once_with(
            [str(interpreter), str(launch_qml.PROJECT_ROOT / "launcher.py")],
            cwd=launch_qml.PROJECT_ROOT,
            check=False,
        )

    def test_widgets_fallback_starts_the_main_window_module(self):
        fake_gui = types.ModuleType("presentation.qt.main_window")
        fake_gui.main = Mock()
        with patch.dict(sys.modules, {"presentation.qt.main_window": fake_gui}):
            self.assertTrue(launcher.launch_gui(silent=True, widgets=True))
        fake_gui.main.assert_called_once_with()

    def test_widgets_fallback_reports_a_missing_main_window_module(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            launcher, "PROJECT_ROOT", Path(directory)
        ):
            error = io.StringIO()
            with redirect_stderr(error):
                self.assertFalse(launcher.launch_gui(widgets=True))
        self.assertIn("GUI 启动失败: presentation/qt/main_window.py 文件不存在", error.getvalue())

    def test_widgets_fallback_reports_start_failure(self):
        fake_gui = types.ModuleType("presentation.qt.main_window")
        fake_gui.main = Mock(side_effect=RuntimeError("boom"))
        error = io.StringIO()
        with patch.dict(sys.modules, {"presentation.qt.main_window": fake_gui}), redirect_stdout(
            io.StringIO()
        ), redirect_stderr(error):
            self.assertFalse(launcher.launch_gui(widgets=True))
        self.assertIn("GUI 启动失败: boom", error.getvalue())

    def test_gui_entry_keeps_silent_mode_quiet(self):
        fake_gui = types.ModuleType("presentation.qt.main_window")
        fake_gui.main = Mock(side_effect=RuntimeError("boom"))
        output = io.StringIO()
        error = io.StringIO()
        with patch.dict(sys.modules, {"presentation.qt.main_window": fake_gui}), redirect_stdout(
            output
        ), redirect_stderr(error):
            self.assertFalse(launcher.launch_gui(silent=True, widgets=True))
        self.assertEqual(output.getvalue(), "")
        self.assertIn("GUI 启动失败: boom", error.getvalue())

    def test_silent_config_error_is_written_to_standard_error(self):
        from domain.configuration.types import ConfigIssue

        invalid_result = launcher.ConfigValidationResult(
            errors=[ConfigIssue("error", "test", "invalid")],
            warnings=[],
        )
        standard_error = io.StringIO()
        with patch.object(launcher, "validate_config_file", return_value=invalid_result), redirect_stdout(
            io.StringIO()
        ), redirect_stderr(standard_error):
            self.assertEqual(launcher.main(["--silent", "--validate-config"]), launcher.EXIT_CONFIG_ERROR)
        self.assertIn("错误 [test]: invalid", standard_error.getvalue())

    def test_missing_required_package_returns_dependency_error_for_check(self):
        packages = {"required": {"required": True, "installed": False, "version": ""}}
        with patch.object(launcher, "check_environment", return_value=True), patch.object(
            launcher, "check_packages", return_value=packages
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(launcher.main(["--check"]), launcher.EXIT_DEPENDENCY_ERROR)

    def test_check_packages_reports_standard_library_module_as_available(self):
        original_packages = launcher.check_packages
        with patch.object(launcher, "check_packages") as check_packages:
            check_packages.side_effect = original_packages
            packages = launcher.check_packages(silent=True)
        self.assertTrue(packages["numpy"]["installed"])

    def test_environment_name_uses_python_prefix_when_conda_variable_is_missing(self):
        with patch.dict("os.environ", {}, clear=True), patch.object(sys, "prefix", r"C:\envs\Auto_test"):
            self.assertEqual(launcher.get_conda_environment_name(), "Auto_test")

    def test_environment_variable_takes_precedence_over_python_prefix(self):
        with patch.dict("os.environ", {"CONDA_DEFAULT_ENV": "Auto_test"}), patch.object(
            sys, "prefix", r"C:\envs\other"
        ):
            self.assertEqual(launcher.get_conda_environment_name(), "Auto_test")

    def test_environment_check_rejects_non_project_environment(self):
        with patch.dict("os.environ", {"CONDA_DEFAULT_ENV": "base"}, clear=True), redirect_stdout(io.StringIO()):
            self.assertFalse(launcher.check_environment(silent=True))

    def test_environment_check_accepts_auto_test_environment(self):
        with patch.dict("os.environ", {"CONDA_DEFAULT_ENV": "Auto_test"}, clear=True), redirect_stdout(io.StringIO()):
            self.assertTrue(launcher.check_environment(silent=True))

    def test_validate_config_does_not_initialize_logging(self):
        # --validate-config 是只读命令：不得创建日志文件。
        with patch.object(launcher, "validate_config_file", return_value=launcher.ConfigValidationResult([], [])), patch.object(
            launcher, "setup_logging", side_effect=AssertionError("不应初始化日志")
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(launcher.main(["--validate-config"]), launcher.EXIT_SUCCESS)

    def test_check_does_not_initialize_logging(self):
        # --check 是只读命令：不得创建日志文件。
        with patch.object(launcher, "check_environment", return_value=True), patch.object(
            launcher, "check_packages"
        ), patch.object(launcher, "setup_logging", side_effect=AssertionError("不应初始化日志")):
            with redirect_stdout(io.StringIO()):
                launcher.main(["--check"])

    def test_gui_start_initializes_logging_before_launch(self):
        # 正常 GUI 启动路径应在启动 GUI 前完成日志初始化。
        calls = []
        with patch.object(launcher, "check_environment", return_value=True), patch.object(
            launcher, "check_packages", return_value={}
        ), patch.object(
            launcher,
            "validate_default_config",
            side_effect=AssertionError("启动 GUI 不应校验配置"),
        ), patch.object(
            launcher, "setup_logging", side_effect=lambda: calls.append("log")
        ), patch.object(
            launcher, "launch_gui", side_effect=lambda **kw: calls.append("gui") or True
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(launcher.main([]), launcher.EXIT_SUCCESS)
        self.assertEqual(calls, ["log", "gui"])

    def test_gui_start_does_not_validate_configuration(self):
        """GUI 是配置编辑器：启动时不校验配置，配置缺失或有问题也要能打开。"""
        with patch.object(launcher, "check_environment", return_value=True), patch.object(
            launcher, "check_packages", return_value={}
        ), patch.object(
            launcher,
            "validate_default_config",
            side_effect=AssertionError("启动 GUI 不应校验配置"),
        ), patch.object(launcher, "setup_logging"), patch.object(
            launcher, "launch_gui", return_value=True
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(launcher.main([]), launcher.EXIT_SUCCESS)

    def test_logging_failure_does_not_block_gui_start(self):
        with patch.object(launcher, "check_environment", return_value=True), patch.object(
            launcher, "check_packages", return_value={}
        ), patch.object(
            launcher,
            "validate_default_config",
            side_effect=AssertionError("启动 GUI 不应校验配置"),
        ), patch.object(
            launcher, "setup_logging", side_effect=OSError("磁盘不可写")
        ), patch.object(
            launcher, "launch_gui", return_value=True
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(launcher.main([]), launcher.EXIT_SUCCESS)

    def test_gui_start_failure_keeps_the_gui_error_exit_code(self):
        with patch.object(launcher, "check_environment", return_value=True), patch.object(
            launcher, "check_packages", return_value={}
        ), patch.object(
            launcher,
            "validate_default_config",
            side_effect=AssertionError("启动 GUI 不应校验配置"),
        ), patch.object(
            launcher, "setup_logging"
        ), patch.object(
            launcher, "launch_gui", return_value=False
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(launcher.main([]), launcher.EXIT_GUI_ERROR)

    def test_main_does_not_reference_silent_mode_before_initialization(self):
        with patch.object(launcher, "check_environment", side_effect=RuntimeError("boom")):
            with patch.object(launcher, "check_packages"):
                self.assertEqual(launcher.main(["--silent"]), launcher.EXIT_GUI_ERROR)


if __name__ == "__main__":
    unittest.main()
