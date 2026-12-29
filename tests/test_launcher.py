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


CONFIG_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "config_driver_enabled_no_assignment.json"
)
RUN_ID = "20261022T153000Z_a1b2c3d4"


def _create_legacy_run(repository, version):
    return repository.create_run(
        {
            "schema_version": 1,
            "test_plan": {"schema_version": version},
            "run_mapping": {"schema_version": version},
        },
        run_id=RUN_ID,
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

    def test_run_id_lists_registered_files_without_reading_config(self):
        from infrastructure.persistence.run_repository import RunRepository

        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory) / "runs")
            layout, _ = _create_legacy_run(repository, "1.0")
            result = layout.results_dir / "historical.json"
            result.write_text('{"schema_version": "1.0"}', encoding="utf-8")
            repository.register_file(RUN_ID, result)
            output, error = io.StringIO(), io.StringIO()
            with patch.object(
                RunRepository, "read_config", side_effect=AssertionError("不应读取配置")
            ), patch.object(
                RunRepository, "verify_file", side_effect=AssertionError("不应校验登记文件")
            ), redirect_stdout(output), redirect_stderr(error):
                code = launcher.main(["--run-id", RUN_ID, "--runs-root", str(repository.root)])
            self.assertEqual(code, launcher.EXIT_SUCCESS, error.getvalue())
            self.assertEqual(error.getvalue(), "")
            self.assertIn("状态: created", output.getvalue())
            self.assertIn("config.json", output.getvalue())
            self.assertIn("results/historical.json", output.getvalue())
            self.assertNotIn("文件校验", output.getvalue())
            self.assertNotIn("恢复", output.getvalue())

    def test_run_id_preserves_missing_run_exit_code(self):
        error = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(error):
            code = launcher.main(["--run-id", RUN_ID, "--runs-root", directory])
        self.assertEqual(code, launcher.EXIT_RUN_NOT_FOUND)
        self.assertIn("运行不存在", error.getvalue())

    def test_verify_completed_run_checks_registered_files_but_never_loads_config(self):
        from domain.run.models import RunStatus, StageStatus
        from infrastructure.persistence.run_repository import RunRepository

        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory) / "runs")
            layout, _ = _create_legacy_run(repository, "1.0")
            result = layout.results_dir / "historical.json"
            result.write_text('{"schema_version": "1.0"}', encoding="utf-8")
            repository.register_file(RUN_ID, result)
            created = repository.load_manifest(RUN_ID)
            running = repository.update_manifest(
                RUN_ID, created.with_status(RunStatus.RUNNING), baseline=created
            )
            completed = running.with_status(RunStatus.COMPLETED)
            for name in running.stages:
                completed = completed.transition_stage(name, StageStatus.SKIPPED)
            repository.update_manifest(RUN_ID, completed, baseline=running)
            before = layout.manifest_path.read_bytes()
            verify = ["--verify-run", RUN_ID, "--runs-root", str(repository.root)]
            with patch.object(
                RunRepository, "read_config", side_effect=AssertionError("不应读取配置")
            ), patch(
                "application.run_service.load_run_configuration",
                side_effect=AssertionError("不应加载配置"),
            ):
                output, error = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(error):
                    code = launcher.main(verify)
                self.assertEqual(code, launcher.EXIT_RUN_NOT_RESUMABLE)
                self.assertIn("已处于终态 completed", error.getvalue())
                self.assertIn("results/historical.json: 通过", output.getvalue())

                result.write_text("{}", encoding="utf-8")
                output, error = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(error):
                    code = launcher.main(verify)
                self.assertEqual(code, launcher.EXIT_RUN_INTEGRITY_ERROR)
                self.assertIn("results/historical.json: 失败", output.getvalue())
                self.assertIn("文件完整性错误", error.getvalue())
            self.assertEqual(layout.manifest_path.read_bytes(), before)

    def test_verify_and_resume_reject_created_legacy_runs_with_version_attribution(self):
        from infrastructure.persistence.run_repository import RunRepository

        for version, instruction in (("1.0", "重新创建"), ("1.1", "重新保存")):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                repository = RunRepository(Path(directory) / "runs")
                layout, _ = _create_legacy_run(repository, version)
                before = layout.manifest_path.read_bytes()
                for option in ("--verify-run", "--resume-run"):
                    with self.subTest(option=option):
                        error = io.StringIO()
                        with redirect_stdout(io.StringIO()), redirect_stderr(error):
                            code = launcher.main([option, RUN_ID, "--runs-root", str(repository.root)])
                        self.assertEqual(code, launcher.EXIT_RUN_INTEGRITY_ERROR)
                        self.assertIn("运行使用旧版配置，不能继续测量", error.getvalue())
                        self.assertIn(instruction, error.getvalue())
                self.assertEqual(layout.manifest_path.read_bytes(), before)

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

    def test_validate_config_reports_retired_1_0_root_with_rebuild_instruction(self):
        """根 1.0 配置给出“停止支持 + 重新创建”的明确失败（S1.4 契约）。"""
        document = json.loads(CONFIG_FIXTURE.read_text(encoding="utf-8"))
        for section in (document, document["test_plan"], document["run_mapping"]):
            section["schema_version"] = "1.0"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            with patch("infrastructure.config.json_io.CONFIG_FILE", path):
                error = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(error):
                    code = launcher.main(["--validate-config"])
        self.assertEqual(code, launcher.EXIT_CONFIG_ERROR)
        self.assertIn("配置版本 1.0 已停止支持", error.getvalue())
        self.assertIn("重新创建", error.getvalue())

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

    def test_help_does_not_advertise_retired_widgets_argument(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(launcher.main(["--help"]), launcher.EXIT_SUCCESS)
        help_text = output.getvalue()
        self.assertNotIn("--widgets", help_text)
        self.assertIn("默认启动独立 Qt Quick 窗口", help_text)
        self.assertIn("与默认入口相同", help_text)
        parser = launcher.build_argument_parser()
        parser_help = parser.format_help()
        self.assertNotIn("--widgets", parser_help)
        with redirect_stdout(io.StringIO()):
            parsed = parser.parse_args([])
        self.assertFalse(hasattr(parsed, "widgets"))

    def test_show_help_does_not_advertise_retired_widgets_argument(self):
        output = io.StringIO()
        with redirect_stdout(output):
            launcher.show_help()
        help_text = output.getvalue()
        self.assertNotIn("--widgets", help_text)
        self.assertIn("独立 Qt Quick", help_text)
        self.assertIn("--quick-preview", help_text)

    def test_widgets_entry_is_retired_with_explicit_nonzero_exit(self):
        for arguments in (["--widgets"], ["--widgets", "--quick-preview"], ["--silent", "--widgets"]):
            with self.subTest(arguments=arguments):
                error = io.StringIO()
                with redirect_stderr(error):
                    code = launcher.main(arguments)
                self.assertNotEqual(code, 0)
                self.assertEqual(code, 2)
                self.assertIn("--widgets", error.getvalue())
                self.assertIn("已退役", error.getvalue())
                self.assertIn("独立 Qt Quick", error.getvalue())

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

    def test_gui_entry_defaults_to_independent_qml_window(self):
        self.assertFalse(hasattr(launcher, "get_gui_version"))
        self.assertFalse(hasattr(launcher, "launch_gui_version"))
        parameters = inspect.signature(launcher.launch_gui).parameters
        self.assertEqual(list(parameters), ["silent", "quick_preview"])
        self.assertIs(parameters["silent"].default, False)
        self.assertIs(parameters["quick_preview"].default, False)
        self.assertIn("presentation.qt.quick.configuration_window", inspect.getsource(launcher))

    def test_default_entry_starts_the_independent_qml_window(self):
        preview = types.ModuleType("presentation.qt.quick.configuration_window")
        preview.run_application = Mock(return_value=0)
        with patch.dict(sys.modules, {preview.__name__: preview}):
            self.assertTrue(launcher.launch_gui(silent=True))
            preview.run_application.assert_called_once_with([])

    def test_quick_preview_starts_qml_and_preserves_diagnostics(self):
        preview = types.ModuleType("presentation.qt.quick.configuration_window")
        preview.run_application = Mock(return_value=0)
        with patch.dict(sys.modules, {preview.__name__: preview}):
            self.assertTrue(launcher.launch_gui(quick_preview=True, silent=True))
            preview.run_application.assert_called_once_with([])
            preview.run_application.side_effect = RuntimeError("ConfigurationWindow.qml:4:5: MissingPage")
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertFalse(launcher.launch_gui(quick_preview=True, silent=True))
            self.assertIn("ConfigurationWindow.qml:4:5", stderr.getvalue())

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

    def test_default_and_quick_preview_route_only_gui_commands(self):
        with (patch.object(launcher, "check_environment", return_value=True),
              patch.object(launcher, "check_packages", return_value={}),
              patch.object(launcher, "check_dependency_lock"),
              patch.object(launcher, "setup_logging"),
              patch.object(launcher, "launch_gui", return_value=True) as launch):
            for args, preview in (
                ([], False),
                (["--quick-preview"], True),
            ):
                self.assertEqual(launcher.main(["--silent", *args]), launcher.EXIT_SUCCESS)
                launch.assert_called_with(
                    silent=True, quick_preview=preview
                )
            launch.reset_mock()
            for args in (["--widgets"], ["--widgets", "--quick-preview"],
                         ["--widgets", "--check"], ["--check", "--widgets"],
                         ["--widgets", "--validate-config"], ["--widgets", "--list-runs"],
                         ["--widgets", "--run-id", "run"], ["--widgets", "--verify-run", "run"],
                         ["--widgets", "--resume-run", "run"]):
                error = io.StringIO()
                with redirect_stderr(error):
                    self.assertEqual(launcher.main(["--silent", *args]), 2)
                self.assertIn("--widgets", error.getvalue())
                self.assertIn("已退役", error.getvalue())
                self.assertIn("独立 Qt Quick", error.getvalue())
            launch.assert_not_called()

    def test_launch_gui_has_no_widgets_fallback_keyword(self):
        with self.assertRaises(TypeError):
            launcher.launch_gui(silent=True, widgets=True)

    def test_gui_entry_keeps_silent_mode_quiet(self):
        preview = types.ModuleType("presentation.qt.quick.configuration_window")
        preview.run_application = Mock(side_effect=RuntimeError("boom"))
        output = io.StringIO()
        error = io.StringIO()
        with patch.dict(sys.modules, {preview.__name__: preview}), redirect_stdout(
            output
        ), redirect_stderr(error):
            self.assertFalse(launcher.launch_gui(silent=True))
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

    def test_environment_name_uses_python_prefix_when_no_environment_variable_is_set(self):
        with patch.dict("os.environ", {}, clear=True), patch.object(sys, "prefix", r"D:\project\.venv"):
            self.assertEqual(launcher.environment_name(), ".venv")

    def test_virtual_env_variable_takes_precedence_over_python_prefix(self):
        with patch.dict("os.environ", {"VIRTUAL_ENV": r"D:\project\.venv"}), patch.object(
            sys, "prefix", r"D:\other"
        ):
            self.assertEqual(launcher.environment_name(), ".venv")

    def test_environment_check_rejects_base_interpreter(self):
        with (
            patch.object(launcher, "python_version_supported", return_value=(True, "3.11.16")),
            patch.object(launcher, "validate_python_interpreter", return_value=(True, "ok")),
            patch.object(sys, "prefix", r"C:\Python311"),
            patch.object(sys, "base_prefix", r"C:\Python311"),
            redirect_stdout(io.StringIO()),
        ):
            self.assertFalse(launcher.check_environment(silent=True))

    def test_environment_check_accepts_project_uv_environment(self):
        with (
            patch.object(launcher, "python_version_supported", return_value=(True, "3.11.16")),
            patch.object(launcher, "validate_python_interpreter", return_value=(True, "ok")),
            patch.object(sys, "prefix", r"D:\project\.venv"),
            patch.object(sys, "base_prefix", r"C:\Users\dell\AppData\Roaming\uv\python\cpython-3.11"),
            redirect_stdout(io.StringIO()),
        ):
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




class LauncherRepairArtifactsS42Tests(unittest.TestCase):
    def test_repair_artifacts_signature_has_no_stage_argument(self):
        self.assertNotIn("stage", inspect.signature(launcher.repair_artifacts).parameters)

    def test_single_stage_cli_stdout_stderr_and_exit_codes_byte_identical(self):
        from application.dto.archival import ArtifactRepairFailure, ArtifactRepairOutcome, StageArtifactRepairOutcome
        from domain.run.models import ArtifactKind

        run_id = "20261227T010203Z_abcdef12"
        for label, outcome, expected_code, expected_out, expected_err in (
            (
                "repaired",
                ArtifactRepairOutcome.from_stages(run_id, (StageArtifactRepairOutcome(
                    run_id=run_id, stage="cable_loss", repaired=(ArtifactKind.CSV,)
                ),)),
                launcher.EXIT_SUCCESS,
                f"已修复产物: csv\n运行 {run_id} 的归档产物修复完成。\n",
                "",
            ),
            (
                "unchanged",
                ArtifactRepairOutcome.from_stages(run_id, (StageArtifactRepairOutcome(
                    run_id=run_id, stage="cable_loss", unchanged=(ArtifactKind.CSV,)
                ),)),
                launcher.EXIT_SUCCESS,
                f"运行 {run_id} 的交付产物均已完整，无需修复。\n",
                "",
            ),
            (
                "skipped_only",
                ArtifactRepairOutcome(run_id=run_id, skipped=(ArtifactKind.CSV,)),
                launcher.EXIT_RUN_INVALID,
                "",
                "没有可修复的已登记交付产物。\n",
            ),
            (
                "failed",
                ArtifactRepairOutcome(run_id=run_id, failures=(ArtifactRepairFailure(ArtifactKind.CSV, "写盘失败"),)),
                launcher.EXIT_RUN_INTEGRITY_ERROR,
                "",
                "产物 csv 修复失败: 写盘失败\n部分产物未修复，需人工核查。\n",
            ),
        ):
            with self.subTest(case=label):
                fake = Mock()
                fake.repair_artifacts.return_value = outcome
                out, err = io.StringIO(), io.StringIO()
                with (
                    patch.object(launcher, "_artifact_repair_service", return_value=fake),
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    code = launcher.repair_artifacts(run_id, retry_failed=True)
                self.assertEqual(code, expected_code)
                self.assertEqual(out.getvalue(), expected_out)
                self.assertEqual(err.getvalue(), expected_err)

    def test_multi_stage_cli_appends_stage_details_keeps_top_summary_and_failure_exit(self):
        from application.dto.archival import ArtifactRepairFailure, ArtifactRepairOutcome, StageArtifactRepairOutcome
        from domain.run.models import ArtifactKind

        run_id = "20261227T010203Z_abcdef12"
        s_cable = StageArtifactRepairOutcome(
            run_id=run_id, stage="cable_loss", repaired=(ArtifactKind.CSV,)
        )
        s_amp = StageArtifactRepairOutcome(
            run_id=run_id, stage="amplifier",
            failures=(ArtifactRepairFailure(ArtifactKind.REPORT, "渲染失败"),),
        )
        outcome = ArtifactRepairOutcome.from_stages(run_id, (s_cable, s_amp))
        # 顶层 repaired=(csv,) 而 failures=(report failure,)。
        self.assertEqual(outcome.repaired, (ArtifactKind.CSV,))
        fake = Mock()
        fake.repair_artifacts.return_value = outcome
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(launcher, "_artifact_repair_service", return_value=fake),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = launcher.repair_artifacts(run_id, retry_failed=True)
        self.assertEqual(code, launcher.EXIT_RUN_INTEGRITY_ERROR)
        self.assertIn("已修复产物: csv", out.getvalue())
        self.assertIn("[cable_loss] 已修复产物: csv", out.getvalue())
        self.assertIn("产物 report 修复失败: 渲染失败", err.getvalue())
        self.assertIn("[amplifier] 产物 report 修复失败: 渲染失败", err.getvalue())
        self.assertIn("部分产物未修复，需人工核查。", err.getvalue())
        self.assertLess(out.getvalue().index("[cable_loss]"), out.getvalue().index("部分") if "部分" in out.getvalue() else len(out.getvalue()))


if __name__ == "__main__":
    unittest.main()
