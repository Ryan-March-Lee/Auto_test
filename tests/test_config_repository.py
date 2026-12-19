import copy
import json
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from application.configuration_authoring import (
    ConfigurationAuthoringService,
    EDITING_SECTION_FIELDS,
)
from application.ports.gui_data_service import ConfigurationBackupError
from infrastructure.config.json_config_repository import (
    ConfigurationRepository,
    JsonConfigurationRepository,
    load_combined_configuration,
)
from tests.config_fixtures import complete_combined_config


BACKUP_NAME = re.compile(r"^config\.json\.(1\.0|unknown)\.\d{8}T\d{6}Z\.json$")


class ConfigurationRepositoryTests(unittest.TestCase):
    def test_loads_combined_official_config_without_conversion(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(complete_combined_config()), encoding="utf-8")

            result = ConfigurationRepository().load(path)

        self.assertTrue(result.valid, result.validation.errors)
        self.assertEqual(result.configuration.test_plan.frequencies, [2.4])
        self.assertEqual(
            result.configuration.run_mapping.power_supplies["DP8B1519"].visa_address,
            "sim::ps1",
        )
        # 单数电源条目只读兼容：新配置不再写它。
        self.assertNotIn("power_supply", result.configuration.run_mapping.instruments)

    def test_old_power_range_semantics_is_rejected(self):
        config = complete_combined_config()
        # 旧组合文档缺少新语义标记与驱动增益键：不再提供兼容读取。
        for section in (config, config["test_plan"]):
            section.get("signal_source", {}).pop("power_reference", None)
            section.get("driver_mode", {}).pop("estimated_gain_db", None)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")

            result = ConfigurationRepository().load(path)

        self.assertFalse(result.valid)
        self.assertTrue(
            any(
                issue.path.endswith("signal_source.power_reference")
                for issue in result.validation.errors
            ),
            result.validation.messages(),
        )

    def test_flat_legacy_config_is_rejected_instead_of_converted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "test_frequencies": [2.4],
                        "signal_source": {"start_power": -10.0, "stop_power": 0.0, "step": 1.0},
                    }
                ),
                encoding="utf-8",
            )

            result = ConfigurationRepository().load(path)

        self.assertFalse(result.valid)
        self.assertTrue(
            any(issue.path == "test_plan" for issue in result.validation.errors),
            [issue.path for issue in result.validation.errors],
        )

    def test_loads_split_models_and_validates_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            plan_path = Path(directory) / "plan.json"
            mapping_path = Path(directory) / "mapping.json"
            plan_path.write_text(json.dumps({"schema_version": "9.0"}), encoding="utf-8")
            mapping_path.write_text(json.dumps({"schema_version": "1.0"}), encoding="utf-8")

            result = ConfigurationRepository().load(plan_path, mapping_path)

        self.assertFalse(result.valid)
        self.assertTrue(any(issue.path == "schema_version" for issue in result.validation.errors))

    def test_config_page_save_output_is_directly_readable(self):
        """配置页面保存出的组合配置无需任何旧格式转换即可被正式仓储读取。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(complete_combined_config()), encoding="utf-8")

            result = ConfigurationRepository().load(path)

        self.assertTrue(result.valid, result.validation.errors)
        self.assertEqual(
            result.configuration.test_plan.drain_channel,
            {"supply_id": "DP8B1519", "channel": "CH2"},
        )
        self.assertEqual(
            [
                (item["supply_id"], item["channel"])
                for item in result.configuration.test_plan.channel_settings
            ],
            [("DP8B1519", "CH1"), ("DP8B1519", "CH2")],
        )

    def test_hand_edited_formal_sections_are_reported_as_stale(self):
        document = complete_combined_config()
        document["test_plan"]["frequencies"]["values"] = [9.9]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            result = ConfigurationRepository().load(path)

        self.assertFalse(result.valid)
        self.assertIn("test_plan", {issue.path for issue in result.validation.errors})

    def test_editing_section_with_both_scan_shapes_is_rejected(self):
        """当前版本文档的编辑段不能同时保留计划列表与旧标量。"""
        document = complete_combined_config()
        document["signal_source"].update(
            {"start_power": -10.0, "stop_power": 0.0, "step": 1.0}
        )

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            result = ConfigurationRepository().load(path)

        self.assertFalse(result.valid)
        self.assertTrue(
            any(
                issue.path == "signal_source" and "power_scan_plans" in issue.message
                for issue in result.validation.errors
            ),
            [f"{issue.path}: {issue.message}" for issue in result.validation.errors],
        )

    def test_saved_current_document_contains_only_the_plan_list(self):
        document = complete_combined_config()

        self.assertEqual(
            document["test_plan"]["signal_source"]["power_scan_plans"],
            [{"start_power": -10.0, "step": 1.0, "stop_power": 0.0}],
        )
        for section in (document, document["test_plan"]):
            for key in ("start_power", "stop_power", "step"):
                self.assertNotIn(key, section["signal_source"])

    def test_stale_check_does_not_depend_on_a_single_editing_field(self):
        """只要是带编辑段的 1.1 组合文件就比对，不能拿 test_frequencies 当开关。"""
        document = complete_combined_config()
        document.pop("test_frequencies")
        document["test_plan"]["dut"]["channel_settings"] = []

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            result = ConfigurationRepository().load(path)

        self.assertFalse(result.valid)
        self.assertIn("test_plan", {issue.path for issue in result.validation.errors})
        self.assertTrue(
            any(
                issue.path == "test_plan" and "正式段" in issue.message
                for issue in result.validation.errors
            ),
            [issue.message for issue in result.validation.errors],
        )


class ConfigurationBackupTests(unittest.TestCase):
    """版本变化写回前先备份原文件；备份失败在写入前中止（S1.4 契约）。

    断言只绑定可观察契约：备份目录位置、备份文件名与逐字节内容、原文件在被拒绝时
    保持原样，以及“备份失败”与“写回失败”两种 ``OSError`` 可判别。
    """

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "config.json"
        self.repository = JsonConfigurationRepository()

    def _backup_entries(self) -> list[Path]:
        backups = self.directory / "config_backups"
        return sorted(backups.iterdir()) if backups.is_dir() else []

    def _write_disk_document(self, payload: str) -> bytes:
        self.path.write_text(payload, encoding="utf-8")
        return self.path.read_bytes()

    def test_same_version_save_creates_no_backup(self):
        self._write_disk_document(json.dumps({"schema_version": "1.2", "note": "旧"}))

        self.repository.save_document(self.path, {"schema_version": "1.2", "note": "新"})

        self.assertEqual(self._backup_entries(), [])
        self.assertEqual(
            json.loads(self.path.read_text(encoding="utf-8")), {"schema_version": "1.2", "note": "新"}
        )

    def test_initial_save_creates_no_backup(self):
        self.repository.save_document(self.path, {"schema_version": "1.2"})

        self.assertEqual(self._backup_entries(), [])

    def test_retired_1_0_document_is_backed_up_byte_for_byte(self):
        original = self._write_disk_document(json.dumps({"schema_version": "1.0"}))

        self.repository.save_document(self.path, {"schema_version": "1.2"})

        entries = self._backup_entries()
        self.assertEqual(len(entries), 1)
        self.assertRegex(entries[0].name, BACKUP_NAME)
        self.assertIn(".1.0.", entries[0].name)
        self.assertEqual(entries[0].read_bytes(), original)
        self.assertEqual(
            json.loads(self.path.read_text(encoding="utf-8")), {"schema_version": "1.2"}
        )

    def test_upgradable_1_1_document_is_backed_up_on_version_change(self):
        original = self._write_disk_document(json.dumps({"schema_version": "1.1"}))

        self.repository.save_document(self.path, {"schema_version": "1.2"})

        entries = self._backup_entries()
        self.assertEqual(len(entries), 1)
        self.assertIn(".1.1.", entries[0].name)
        self.assertEqual(entries[0].read_bytes(), original)

    def test_unreadable_disk_document_is_backed_up_as_unknown_version(self):
        for payload in ("{不是 JSON", "[1, 2]"):
            with self.subTest(payload=payload):
                directory = tempfile.TemporaryDirectory()
                self.addCleanup(directory.cleanup)
                self.directory = Path(directory.name)
                self.path = self.directory / "config.json"
                original = self._write_disk_document(payload)

                self.repository.save_document(self.path, {"schema_version": "1.2"})

                entries = self._backup_entries()
                self.assertEqual(len(entries), 1)
                self.assertIn(".unknown.", entries[0].name)
                self.assertRegex(entries[0].name, BACKUP_NAME)
                self.assertEqual(entries[0].read_bytes(), original)

    def test_backup_failure_aborts_before_writing(self):
        original = self._write_disk_document(json.dumps({"schema_version": "1.0"}))

        with patch(
            "infrastructure.config.json_config_repository.shutil.copy2",
            side_effect=OSError("备份磁盘已满"),
        ), patch(
            "infrastructure.config.json_config_repository.write_json_atomic"
        ) as write_json_atomic:
            with self.assertRaises(ConfigurationBackupError) as caught:
                self.repository.save_document(self.path, {"schema_version": "1.2"})

        self.assertIn("备份磁盘已满", str(caught.exception))
        write_json_atomic.assert_not_called()
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self._backup_entries(), [])

    def test_write_failure_keeps_original_bytes_and_the_completed_backup(self):
        original = self._write_disk_document(json.dumps({"schema_version": "1.0"}))

        with patch(
            "infrastructure.filesystem.atomic_json.os.replace",
            side_effect=OSError("替换失败"),
        ):
            with self.assertRaises(OSError) as caught:
                self.repository.save_document(self.path, {"schema_version": "1.2"})

        self.assertNotIsInstance(caught.exception, ConfigurationBackupError)
        self.assertIn("替换失败", str(caught.exception))
        self.assertEqual(self.path.read_bytes(), original)
        entries = self._backup_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].read_bytes(), original)

    def test_existing_backup_for_the_same_timestamp_fails_closed(self):
        """同名备份已存在时失败关闭：不覆盖既有副本、不写回、原文件与副本都不变。"""
        original = self._write_disk_document(json.dumps({"schema_version": "1.0"}))
        backups = self.directory / "config_backups"
        backups.mkdir()
        existing = backups / "config.json.1.0.20261219T084807Z.json"
        previous_generation = b'{"schema_version": "1.0", "generation": "previous"}'
        existing.write_bytes(previous_generation)

        with patch(
            "infrastructure.config.json_config_repository.datetime"
        ) as clock, patch(
            "infrastructure.config.json_config_repository.write_json_atomic"
        ) as write_json_atomic:
            clock.now.return_value = datetime(2026, 12, 19, 8, 48, 7, tzinfo=timezone.utc)
            with self.assertRaises(ConfigurationBackupError) as caught:
                self.repository.save_document(self.path, {"schema_version": "1.2"})

        self.assertIn("备份文件已存在", str(caught.exception))
        self.assertIn("拒绝覆盖", str(caught.exception))
        write_json_atomic.assert_not_called()
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(existing.read_bytes(), previous_generation)
        self.assertEqual(self._backup_entries(), [existing])

    def test_backup_name_keeps_the_utc_timestamp_format(self):
        """正常备份仍用 ``YYYYMMDDTHHMMSSZ`` 命名，不因冲突检查改变格式。"""
        self._write_disk_document(json.dumps({"schema_version": "1.0"}))

        with patch(
            "infrastructure.config.json_config_repository.datetime"
        ) as clock:
            clock.now.return_value = datetime(2026, 12, 19, 8, 48, 7, tzinfo=timezone.utc)
            self.repository.save_document(self.path, {"schema_version": "1.2"})

        entries = self._backup_entries()
        self.assertEqual(
            [entry.name for entry in entries],
            ["config.json.1.0.20261219T084807Z.json"],
        )
        self.assertRegex(entries[0].name, BACKUP_NAME)

    def test_non_mapping_payload_is_rejected_without_backup(self):
        original = self._write_disk_document(json.dumps({"schema_version": "1.0"}))

        with self.assertRaises(ValueError) as caught:
            self.repository.save_document(self.path, [("schema_version", "1.0")])

        self.assertEqual(str(caught.exception), "JSON 根节点必须是映射")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse((self.directory / "config_backups").exists())


class CombinedConfigurationRootVersionTests(unittest.TestCase):
    """根 1.0 只给“停止支持 + 重新创建”；未知/更高版本保留原通用文案。"""

    def test_retired_1_0_root_points_at_recreating_the_configuration(self):
        document = complete_combined_config()
        for section in (document, document["test_plan"], document["run_mapping"]):
            section["schema_version"] = "1.0"

        result = load_combined_configuration(document)

        retired = [
            issue
            for issue in result.validation.errors
            if issue.path == "schema_version"
            and "配置版本 1.0 已停止支持" in issue.message
        ]
        self.assertEqual(len(retired), 1, result.validation.messages())
        self.assertIn("重新创建", retired[0].message)
        self.assertFalse(result.valid)

    def test_unknown_and_newer_root_versions_keep_the_generic_message(self):
        for version in ("9.0", "2.0"):
            with self.subTest(version=version):
                result = load_combined_configuration({"schema_version": version})

                root_errors = [
                    issue
                    for issue in result.validation.errors
                    if issue.path == "schema_version"
                    and "配置根节点" in issue.message
                ]
                self.assertEqual(len(root_errors), 1, result.validation.messages())
                self.assertIn("必须是 1.1 或 1.2", root_errors[0].message)
                self.assertNotIn("停止支持", root_errors[0].message)


class TemplateDocumentValidationTests(unittest.TestCase):
    """模板副本校验：结构/版本/解析/域规则 + 含编辑段模板的只读 stale 比对（S1.4 委托入口，S3.1 契约）。"""

    def setUp(self):
        self.service = ConfigurationAuthoringService()

    def _validate_template_read_only(self, template):
        before = copy.deepcopy(template)
        with patch.object(
            JsonConfigurationRepository, "save_document"
        ) as save_document, patch(
            "infrastructure.config.json_config_repository.write_json_atomic"
        ) as write_json_atomic:
            result = self.service.validate_template_document(template)
        save_document.assert_not_called()
        write_json_atomic.assert_not_called()
        self.assertEqual(template, before, "模板校验不得改写输入文档")
        return result

    def test_current_template_has_no_issues(self):
        result = self._validate_template_read_only(complete_combined_config())

        self.assertEqual(result.issues, ())

    def test_non_mapping_document_is_reported_at_the_configuration_path(self):
        result = self.service.validate_template_document([("schema_version", "1.2")])

        self.assertEqual(len(result.issues), 1)
        issue = result.issues[0]
        self.assertEqual((issue.path, issue.code, issue.severity), ("configuration", "configuration.template", "error"))

    def test_missing_formal_sections_are_reported_per_section(self):
        result = self.service.validate_template_document({})

        self.assertEqual(
            {(issue.path, issue.code) for issue in result.issues},
            {("test_plan", "configuration.template"), ("run_mapping", "configuration.template")},
        )

    def test_test_plan_version_must_match_the_current_root_version(self):
        template = complete_combined_config()
        template["test_plan"]["schema_version"] = "1.1"
        before = copy.deepcopy(template)

        with patch("application.configuration_authoring.TestPlan.from_dict") as from_dict:
            result = self.service.validate_template_document(template)

        from_dict.assert_not_called()
        self.assertEqual(
            [(issue.path, issue.code) for issue in result.issues],
            [("test_plan.schema_version", "configuration.template")],
        )
        self.assertFalse(result.valid)
        self.assertIn("必须同为当前 1.2", result.issues[0].message)
        self.assertEqual(template, before, "模板校验不得改写版本字段")

    def test_run_mapping_version_must_match_the_current_root_version(self):
        template = complete_combined_config()
        template["run_mapping"]["schema_version"] = "1.1"

        result = self.service.validate_template_document(template)

        self.assertEqual(
            [(issue.path, issue.code) for issue in result.issues],
            [("run_mapping.schema_version", "configuration.template")],
        )

    def test_root_version_must_be_current_even_when_sections_are(self):
        template = complete_combined_config()
        template["schema_version"] = "1.1"

        result = self.service.validate_template_document(template)

        self.assertEqual(
            [(issue.path, issue.code) for issue in result.issues],
            [("schema_version", "configuration.template")],
        )

    def test_three_inconsistent_versions_are_reported_at_each_section(self):
        template = complete_combined_config()
        template["schema_version"] = "1.2"
        template["test_plan"]["schema_version"] = "1.1"
        template["run_mapping"]["schema_version"] = "1.0"

        result = self.service.validate_template_document(template)

        self.assertEqual(
            {issue.path for issue in result.issues},
            {"test_plan.schema_version", "run_mapping.schema_version"},
        )
        self.assertTrue(
            all(issue.code == "configuration.template" for issue in result.issues)
        )

    def test_missing_root_or_section_version_is_rejected(self):
        for target in (None, "test_plan", "run_mapping"):
            with self.subTest(target=target):
                template = complete_combined_config()
                if target is None:
                    template.pop("schema_version")
                    expected = "schema_version"
                else:
                    template[target].pop("schema_version")
                    expected = f"{target}.schema_version"

                result = self.service.validate_template_document(template)

                self.assertEqual([issue.path for issue in result.issues], [expected])

    def test_domain_problems_are_projected_without_authoring_the_document(self):
        template = complete_combined_config()
        template["test_plan"]["frequencies"]["values"] = []
        before = json.loads(json.dumps(template))

        result = self.service.validate_template_document(template)

        self.assertTrue(
            any(issue.path == "frequencies.values" and issue.code == "configuration.template" for issue in result.issues),
            [f"{issue.path}: {issue.message}" for issue in result.issues],
        )
        self.assertEqual(template, before, "模板校验不得改写输入文档")
        self.assertEqual(template["schema_version"], "1.2")

    def test_unparseable_section_is_converted_to_a_structured_issue(self):
        template = complete_combined_config()

        with patch(
            "application.configuration_authoring.TestPlan.from_dict",
            side_effect=ValueError("段无法解析"),
        ):
            result = self.service.validate_template_document(template)

        plan_issues = [issue for issue in result.issues if issue.path == "test_plan"]
        self.assertEqual(len(plan_issues), 1, [issue.path for issue in result.issues])
        self.assertEqual(plan_issues[0].code, "configuration.template")
        self.assertIn("段无法解析", plan_issues[0].message)

    def test_stale_formal_frequencies_conflict_is_rejected_as_template_issue(self):
        template = complete_combined_config()
        template["test_plan"]["frequencies"]["values"] = [9.9]

        result = self._validate_template_read_only(template)

        self.assertFalse(result.valid)
        self.assertEqual(
            [(issue.path, issue.code, issue.severity) for issue in result.issues],
            [("test_plan", "configuration.template", "error")],
        )
        self.assertIn("正式段", result.issues[0].message)

    def test_stale_editing_channel_settings_conflict_is_rejected_as_template_issue(self):
        template = complete_combined_config()
        template["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH1"][
            "voltage"
        ]["value"] = 9.9

        result = self._validate_template_read_only(template)

        self.assertFalse(result.valid)
        self.assertEqual(
            [(issue.path, issue.code) for issue in result.issues],
            [("test_plan", "configuration.template")],
        )

    def test_stale_editing_instrument_address_is_reported_at_run_mapping(self):
        template = complete_combined_config()
        template["instruments"]["signal_generator"]["address"] = "sim::other"

        result = self._validate_template_read_only(template)

        self.assertFalse(result.valid)
        self.assertEqual(
            [(issue.path, issue.code) for issue in result.issues],
            [("run_mapping", "configuration.template")],
        )

    def test_pure_formal_template_without_editing_section_skips_stale_check(self):
        template = complete_combined_config()
        for field in EDITING_SECTION_FIELDS:
            template.pop(field, None)
        self.assertTrue(EDITING_SECTION_FIELDS.isdisjoint(template))
        template["test_plan"]["frequencies"]["values"] = [9.9]

        result = self._validate_template_read_only(template)

        self.assertEqual(result.issues, ())

    def test_non_derived_and_unknown_fields_do_not_make_template_stale(self):
        template = complete_combined_config()
        template["retained_top"] = {"version": "site"}
        template["test_plan"]["plan_id"] = "site-plan"
        template["test_plan"]["other_parameters"] = {
            "settle_delay_s": 0,
            "site": {"enabled": True},
        }
        template["test_plan"]["retained_unknown"] = True
        template["test_plan"]["signal_source"]["retained_unknown"] = "kept"
        template["test_plan"]["dut"]["retained_unknown"] = "kept"
        template["run_mapping"]["notes"] = "现场备注"
        template["run_mapping"]["run_id"] = "run-1"
        template["run_mapping"]["run_datetime"] = "2026-12-19T10:00:00"
        template["run_mapping"]["operator"] = "tester"
        template["run_mapping"]["instruments"]["signal_generator"]["retained"] = True
        template["run_mapping"]["instruments"]["power_supplies"]["DP8B1519"][
            "retained"
        ] = True
        template["run_mapping"]["retained_unknown"] = {"kept": True}

        result = self._validate_template_read_only(template)

        self.assertEqual(result.issues, ())

    def test_unrewritable_editing_section_is_projected_as_template_issue(self):
        template = complete_combined_config()
        template["signal_source"].update(
            {"start_power": -10.0, "stop_power": 0.0, "step": 1.0}
        )

        result = self._validate_template_read_only(template)

        self.assertFalse(result.valid)
        self.assertEqual(
            [(issue.path, issue.code) for issue in result.issues],
            [("signal_source", "configuration.template")],
        )
        self.assertIn("power_scan_plans", result.issues[0].message)


if __name__ == "__main__":
    unittest.main()
