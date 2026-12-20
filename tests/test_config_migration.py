"""PG-06 S3.2：1.1→1.2 纯文档转换与不可变预览差异 DTO。

覆盖真实 1.1 夹具与合成文档的未确认/完整确认差异、保留字段、确认/补全项、
版本分类复用、author_document 注入哨兵、A/B/A，以及纯内存迁移的失败后重试、
坏输入与原始数据保留反证。本文件不涉及后续写盘/备份/审计门禁。
"""

from __future__ import annotations

import copy
import json
import re
import tempfile
import unittest
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from application.configuration_authoring import (
    ConfigurationAuthoringService,
    ConfigurationEditingDocument,
    ConfigurationVersionClassification,
    ConfigurationVersionStatus,
    classify_configuration_version,
)
from application.configuration_migration import (
    configuration_document_fingerprint,
    execute_named_snapshot_configuration_migration,
    execute_root_configuration_migration,
    preview_configuration_migration,
)
from application.dto.configuration_migration import (
    MISSING,
    ConfigurationMigrationFailureStage,
    ConfigurationMigrationOutcome,
    ConfigurationMigrationResultStatus,
    ConfigurationMigrationSourceKind,
    thaw_value,
)
from domain.configuration.document import RunConfiguration
from domain.configuration.mapping import RunResourceMapping
from domain.configuration.migration import (
    MISSING as DOMAIN_MISSING,
    convert_configuration_document,
)
from domain.configuration.plan import TestPlan
from domain.configuration.rules import (
    validate_hardware_connections,
    validate_power_plan,
)
from domain.configuration.rules import (
    validate_hardware_connections as real_validate_hardware_connections,
)
from domain.configuration.validation_document import validate_run_configuration
from domain.configuration.validation_plan import validate_test_plan
from application.ports.configuration_snapshots import ConfigurationSnapshot
from infrastructure.config.json_config_repository import JsonConfigurationRepository
from infrastructure.gui_data_service import JsonConfigurationAdapter
from infrastructure.persistence.configuration_migration_log import (
    FileConfigurationMigrationAuditLog,
)
from infrastructure.persistence.configuration_snapshot_repository import (
    FileConfigurationSnapshotRepository,
)


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "power_supply_identity"
FIXTURE_NAMES = (
    "config_one_supply.json",
    "config_two_supplies.json",
    "config_five_supplies.json",
)
VERSION_PATHS = {
    "schema_version",
    "test_plan.schema_version",
    "run_mapping.schema_version",
}
SHAPE_PATHS = {
    "signal_source.start_power",
    "signal_source.stop_power",
    "signal_source.step",
    "signal_source.power_scan_plans",
    "test_plan.signal_source.start_power",
    "test_plan.signal_source.stop_power",
    "test_plan.signal_source.step",
    "test_plan.signal_source.power_scan_plans",
}


def _load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _diff_paths(left, right, prefix: str = "") -> set[str]:
    """返回两份 JSON 风格文档的差异路径集合（新增/删除/改值）。"""
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        paths: set[str] = set()
        for key in set(left) | set(right):
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in left or key not in right:
                paths.add(path)
            else:
                paths.update(_diff_paths(left[key], right[key], path))
        return paths
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return {prefix}
        paths = set()
        for index, (left_item, right_item) in enumerate(zip(left, right)):
            paths.update(_diff_paths(left_item, right_item, f"{prefix}[{index}]"))
        return paths
    if isinstance(left, bool) or isinstance(right, bool):
        if type(left) is not type(right) or left != right:
            return {prefix}
        return set()
    if type(left) is not type(right) or left != right:
        return {prefix}
    return set()


def _missing_power_paths(document: Mapping) -> set[str]:
    paths: set[str] = set()
    for section, base in (
        (document.get("signal_source"), "signal_source"),
        (
            (document.get("test_plan") or {}).get("signal_source")
            if isinstance(document.get("test_plan"), Mapping)
            else None,
            "test_plan.signal_source",
        ),
    ):
        if isinstance(section, Mapping):
            if "power_reference" not in section or section.get("power_reference") is None:
                paths.add(f"{base}.power_reference")
    return paths


def _driver_enabled(document: Mapping) -> bool:
    for section in (
        document.get("driver_mode"),
        (document.get("test_plan") or {}).get("driver_mode")
        if isinstance(document.get("test_plan"), Mapping)
        else None,
    ):
        if isinstance(section, Mapping) and section.get("enabled") is True:
            return True
    return False


def _missing_driver_paths(document: Mapping) -> set[str]:
    paths: set[str] = set()
    if not _driver_enabled(document):
        return paths
    for section, base in (
        (document.get("driver_mode"), "driver_mode"),
        (
            (document.get("test_plan") or {}).get("driver_mode")
            if isinstance(document.get("test_plan"), Mapping)
            else None,
            "test_plan.driver_mode",
        ),
    ):
        if isinstance(section, Mapping):
            if "max_input_power" not in section or section.get("max_input_power") is None:
                paths.add(f"{base}.max_input_power")
    return paths


def _change_by_path(preview):
    return {change.path: change for change in preview.changes}


class FixtureMigrationPreviewTests(unittest.TestCase):
    """三份真实 1.1 夹具在未确认与完整确认下的精确差异与保留。"""

    def test_real_fixtures_unconfirmed_preview_has_exact_shape_only_diff(self):
        for name in FIXTURE_NAMES:
            with self.subTest(fixture=name):
                document = _load_fixture(name)
                before = copy.deepcopy(document)
                preview = preview_configuration_migration(document, source_kind="root")
                self.assertIs(
                    preview.outcome, ConfigurationMigrationOutcome.UPGRADE_AVAILABLE
                )
                self.assertIs(preview.source_kind, ConfigurationMigrationSourceKind.ROOT)
                self.assertEqual(preview.source_version, "1.1")
                self.assertEqual(preview.target_version, "1.2")
                candidate = thaw_value(preview.candidate_document)
                expected_diff = VERSION_PATHS | SHAPE_PATHS
                self.assertEqual(_diff_paths(document, candidate), expected_diff)
                self.assertEqual({change.path for change in preview.changes}, expected_diff)
                self.assertEqual(candidate["schema_version"], "1.2")
                self.assertEqual(candidate["test_plan"]["schema_version"], "1.2")
                self.assertEqual(candidate["run_mapping"]["schema_version"], "1.2")

                missing_power = _missing_power_paths(document)
                expected_confirm = missing_power
                self.assertEqual(
                    {item.path for item in preview.confirmation_items},
                    expected_confirm,
                )
                expected_driver = _missing_driver_paths(document)
                self.assertEqual(
                    {item.path for item in preview.completion_items},
                    expected_driver,
                )
                self.assertIn("driver_mode.max_input_power", expected_driver)
                self.assertIn("test_plan.driver_mode.max_input_power", expected_driver)
                for path in missing_power:
                    section_path, field = path.rsplit(".", 1)
                    section = candidate
                    for part in section_path.split("."):
                        section = section[part]
                    self.assertNotIn(field, section)
                for section_path in ("driver_mode", "test_plan.driver_mode"):
                    section = candidate
                    for part in section_path.split("."):
                        section = section[part]
                    self.assertNotIn("max_input_power", section)
                self.assertGreater(len(preview.issues), 0)

                # 授权保留的关键非派生字段原样保留。
                self.assertEqual(
                    candidate["test_plan"]["plan_id"],
                    document["test_plan"]["plan_id"],
                )
                self.assertEqual(
                    candidate["test_plan"]["template"],
                    document["test_plan"]["template"],
                )
                self.assertEqual(
                    candidate["test_plan"]["frequencies"]["unit"],
                    document["test_plan"]["frequencies"]["unit"],
                )
                self.assertEqual(
                    candidate["test_plan"]["other_parameters"],
                    document["test_plan"]["other_parameters"],
                )
                self.assertEqual(
                    candidate["run_mapping"]["notes"],
                    document["run_mapping"]["notes"],
                )
                self.assertEqual(
                    candidate["run_mapping"]["template"],
                    document["run_mapping"]["template"],
                )
                for key in ("run_id", "run_datetime", "operator"):
                    self.assertEqual(
                        candidate["run_mapping"][key],
                        document["run_mapping"][key],
                    )
                self.assertEqual(
                    candidate["device_bindings"], document["device_bindings"]
                )
                self.assertIn("test_plan.plan_id", preview.preserved_fields)
                self.assertIn("run_mapping.notes", preview.preserved_fields)
                self.assertIn("test_plan.frequencies.unit", preview.preserved_fields)
                self.assertEqual(document, before)

    def test_real_fixtures_full_confirmation_updates_only_allowed_paths(self):
        for name in FIXTURE_NAMES:
            with self.subTest(fixture=name):
                document = _load_fixture(name)
                before = copy.deepcopy(document)
                preview = preview_configuration_migration(
                    document,
                    source_kind="snapshot",
                    confirm_power_reference=True,
                    driver_max_input_power=12.5,
                )
                self.assertIs(
                    preview.outcome, ConfigurationMigrationOutcome.UPGRADE_AVAILABLE
                )
                self.assertIs(
                    preview.source_kind, ConfigurationMigrationSourceKind.SNAPSHOT
                )
                self.assertEqual(preview.confirmation_items, ())
                self.assertEqual(preview.completion_items, ())
                self.assertEqual(preview.issues, ())
                candidate = thaw_value(preview.candidate_document)
                expected_diff = (
                    VERSION_PATHS
                    | SHAPE_PATHS
                    | _missing_power_paths(document)
                    | _missing_driver_paths(document)
                )
                self.assertEqual(_diff_paths(document, candidate), expected_diff)
                self.assertEqual(
                    {change.path for change in preview.changes}, expected_diff
                )

                self.assertEqual(candidate["schema_version"], "1.2")
                self.assertEqual(candidate["test_plan"]["schema_version"], "1.2")
                self.assertEqual(candidate["run_mapping"]["schema_version"], "1.2")
                self.assertEqual(
                    candidate["signal_source"]["power_reference"], "dut_input"
                )
                self.assertEqual(
                    candidate["test_plan"]["signal_source"]["power_reference"],
                    "dut_input",
                )
                self.assertEqual(
                    candidate["driver_mode"]["max_input_power"], 12.5
                )
                self.assertEqual(
                    candidate["test_plan"]["driver_mode"]["max_input_power"],
                    12.5,
                )
                self.assertEqual(
                    candidate["signal_source"]["power_scan_plans"],
                    [
                        {
                            "start_power": document["signal_source"]["start_power"],
                            "step": document["signal_source"]["step"],
                            "stop_power": document["signal_source"]["stop_power"],
                        }
                    ],
                )
                self.assertEqual(
                    candidate["test_plan"]["signal_source"]["power_scan_plans"],
                    [
                        {
                            "start_power": document["test_plan"]["signal_source"][
                                "start_power"
                            ],
                            "step": document["test_plan"]["signal_source"]["step"],
                            "stop_power": document["test_plan"]["signal_source"][
                                "stop_power"
                            ],
                        }
                    ],
                )
                for path in SHAPE_PATHS:
                    if path.endswith((".start_power", ".stop_power", ".step")):
                        section_path, field = path.rsplit(".", 1)
                        section = candidate
                        for part in section_path.split("."):
                            section = section[part]
                        self.assertNotIn(field, section)

                for key in (
                    "plan_id",
                    "template",
                    "other_parameters",
                ):
                    self.assertEqual(
                        candidate["test_plan"][key], document["test_plan"][key]
                    )
                self.assertEqual(
                    candidate["test_plan"]["frequencies"],
                    document["test_plan"]["frequencies"],
                )
                self.assertEqual(
                    candidate["run_mapping"]["notes"], document["run_mapping"]["notes"]
                )
                for key in ("run_id", "run_datetime", "operator", "template"):
                    self.assertEqual(
                        candidate["run_mapping"][key],
                        document["run_mapping"][key],
                    )
                self.assertEqual(
                    candidate["test_plan"]["signal_source"]["unit"],
                    document["test_plan"]["signal_source"]["unit"],
                )
                self.assertEqual(
                    candidate["device_bindings"], document["device_bindings"]
                )

                changes = _change_by_path(preview)
                for path in _missing_driver_paths(document):
                    self.assertIs(changes[path].old_value, MISSING)
                    self.assertEqual(changes[path].new_value, 12.5)
                for path in _missing_power_paths(document):
                    self.assertIs(changes[path].old_value, MISSING)
                    self.assertEqual(changes[path].new_value, "dut_input")

                stale = ConfigurationAuthoringService().stale_formal_sections(
                    ConfigurationEditingDocument.from_mapping(candidate)
                )
                self.assertEqual(stale, ())
                self.assertEqual(document, before)

    def test_five_supplies_only_formal_power_reference_is_a_confirmation_item(self):
        document = _load_fixture("config_five_supplies.json")
        self.assertEqual(
            document["signal_source"]["power_reference"], "dut_input"
        )
        self.assertNotIn(
            "power_reference", document["test_plan"]["signal_source"]
        )
        unconfirmed = preview_configuration_migration(document)
        self.assertEqual(
            {item.path for item in unconfirmed.confirmation_items},
            {"test_plan.signal_source.power_reference"},
        )
        candidate = thaw_value(unconfirmed.candidate_document)
        self.assertEqual(
            candidate["signal_source"]["power_reference"], "dut_input"
        )
        self.assertNotIn(
            "power_reference", candidate["test_plan"]["signal_source"]
        )
        confirmed = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertEqual(confirmed.issues, ())
        changes = _change_by_path(confirmed)
        self.assertNotIn("signal_source.power_reference", changes)
        self.assertIn("test_plan.signal_source.power_reference", changes)
        self.assertIs(
            changes["test_plan.signal_source.power_reference"].old_value, MISSING
        )
        confirmed_candidate = thaw_value(confirmed.candidate_document)
        self.assertEqual(
            confirmed_candidate["signal_source"]["power_reference"],
            "dut_input",
        )
        self.assertEqual(
            confirmed_candidate["test_plan"]["signal_source"]["power_reference"],
            "dut_input",
        )


class SyntheticMigrationTests(unittest.TestCase):
    """合成样本：保留字段、驱动缺值/关闭/冲突、显式 null 与不可变性。"""

    def _synthetic_retained_document(self) -> dict:
        document = _load_fixture("config_one_supply.json")
        document["retained_root"] = {"template": "site"}
        document["signal_source"]["retained_editing"] = True
        document["test_plan"]["template"] = True
        document["test_plan"]["plan_id"] = "site-plan"
        document["test_plan"]["frequencies"]["unit"] = "MHz"
        document["test_plan"]["other_parameters"] = {
            "settle_delay_s": 0,
            "site": "lab",
        }
        document["test_plan"]["signal_source"]["retained"] = True
        document["test_plan"]["dut"]["retained"] = True
        document["run_mapping"]["template"] = True
        document["run_mapping"]["notes"] = "现场备注"
        document["run_mapping"]["run_id"] = "run-1"
        document["run_mapping"]["run_datetime"] = "2026-12-19T10:00:00"
        document["run_mapping"]["operator"] = "tester"
        document["run_mapping"]["instruments"]["signal_generator"][
            "retained"
        ] = True
        document["run_mapping"]["instruments"]["power_supplies"]["DP8B1519"][
            "retained"
        ] = True
        document["run_mapping"]["retained_unknown"] = {"kept": True}
        return document

    def test_synthetic_unknown_fields_and_retained_metadata_are_preserved(self):
        document = self._synthetic_retained_document()
        before = copy.deepcopy(document)
        preview = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertIs(
            preview.outcome, ConfigurationMigrationOutcome.UPGRADE_AVAILABLE
        )
        candidate = thaw_value(preview.candidate_document)
        expected_diff = (
            VERSION_PATHS
            | SHAPE_PATHS
            | _missing_power_paths(document)
            | _missing_driver_paths(document)
        )
        self.assertEqual(_diff_paths(document, candidate), expected_diff)
        self.assertEqual(candidate["retained_root"], {"template": "site"})
        self.assertIs(candidate["signal_source"]["retained_editing"], True)
        self.assertEqual(candidate["test_plan"]["plan_id"], "site-plan")
        self.assertIs(candidate["test_plan"]["template"], True)
        self.assertEqual(candidate["test_plan"]["frequencies"]["unit"], "MHz")
        self.assertEqual(
            candidate["test_plan"]["other_parameters"],
            {"settle_delay_s": 0, "site": "lab"},
        )
        self.assertIs(candidate["test_plan"]["signal_source"]["retained"], True)
        self.assertIs(candidate["test_plan"]["dut"]["retained"], True)
        self.assertIs(candidate["run_mapping"]["template"], True)
        self.assertEqual(candidate["run_mapping"]["notes"], "现场备注")
        self.assertEqual(candidate["run_mapping"]["run_id"], "run-1")
        self.assertEqual(
            candidate["run_mapping"]["run_datetime"], "2026-12-19T10:00:00"
        )
        self.assertEqual(candidate["run_mapping"]["operator"], "tester")
        self.assertIs(
            candidate["run_mapping"]["instruments"]["signal_generator"][
                "retained"
            ],
            True,
        )
        self.assertIs(
            candidate["run_mapping"]["instruments"]["power_supplies"][
                "DP8B1519"
            ]["retained"],
            True,
        )
        self.assertEqual(
            candidate["run_mapping"]["retained_unknown"], {"kept": True}
        )
        for path in (
            "retained_root",
            "signal_source.retained_editing",
            "test_plan.plan_id",
            "test_plan.signal_source.retained",
            "test_plan.dut.retained",
            "run_mapping.notes",
            "run_mapping.retained_unknown",
        ):
            self.assertIn(path, preview.preserved_fields)

        # 模板/频率单位等由既有 domain 校验报告，不被转换器改写或吞掉。
        issue_paths = {issue.path for issue in preview.issues}
        self.assertIn("template", issue_paths)
        self.assertIn("frequencies.unit", issue_paths)
        stale = ConfigurationAuthoringService().stale_formal_sections(
            ConfigurationEditingDocument.from_mapping(candidate)
        )
        self.assertEqual(stale, ())
        self.assertEqual(document, before)

    def test_driver_disabled_missing_max_is_not_a_completion_item(self):
        document = _load_fixture("config_one_supply.json")
        document["driver_mode"]["enabled"] = False
        document["test_plan"]["driver_mode"]["enabled"] = False
        document["run_mapping"]["driver_mode"]["enabled"] = False
        before = copy.deepcopy(document)
        unconfirmed = preview_configuration_migration(document)
        self.assertEqual(unconfirmed.completion_items, ())
        self.assertGreater(len(unconfirmed.confirmation_items), 0)
        candidate = thaw_value(unconfirmed.candidate_document)
        self.assertNotIn("max_input_power", candidate["driver_mode"])
        self.assertNotIn(
            "max_input_power", candidate["test_plan"]["driver_mode"]
        )

        no_value = preview_configuration_migration(
            document, confirm_power_reference=True
        )
        self.assertEqual(no_value.completion_items, ())
        self.assertEqual(no_value.confirmation_items, ())
        self.assertEqual(no_value.issues, ())
        candidate = thaw_value(no_value.candidate_document)
        self.assertNotIn("max_input_power", candidate["driver_mode"])
        self.assertNotIn(
            "max_input_power", candidate["test_plan"]["driver_mode"]
        )

        # 驱动关闭时即使误传值也不授权写入缺失上限。
        ignored = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=9.5,
        )
        self.assertEqual(ignored.issues, ())
        ignored_candidate = thaw_value(ignored.candidate_document)
        self.assertNotIn("max_input_power", ignored_candidate["driver_mode"])
        self.assertNotIn(
            "max_input_power", ignored_candidate["test_plan"]["driver_mode"]
        )
        self.assertEqual(document, before)

    def test_driver_enabled_missing_max_stays_invalid_until_finite_value(self):
        document = _load_fixture("config_one_supply.json")
        before = copy.deepcopy(document)
        confirmed_without_value = preview_configuration_migration(
            document, confirm_power_reference=True
        )
        self.assertEqual(confirmed_without_value.confirmation_items, ())
        self.assertEqual(
            {item.path for item in confirmed_without_value.completion_items},
            {
                "driver_mode.max_input_power",
                "test_plan.driver_mode.max_input_power",
            },
        )
        validation_paths = {
            issue.path for issue in confirmed_without_value.issues
        }
        self.assertIn("driver_mode.max_input_power", validation_paths)
        candidate = thaw_value(confirmed_without_value.candidate_document)
        self.assertNotIn("max_input_power", candidate["driver_mode"])
        self.assertNotIn(
            "max_input_power", candidate["test_plan"]["driver_mode"]
        )

        with_value = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertEqual(with_value.completion_items, ())
        self.assertEqual(with_value.issues, ())
        candidate = thaw_value(with_value.candidate_document)
        self.assertEqual(candidate["driver_mode"]["max_input_power"], 12.5)
        self.assertEqual(
            candidate["test_plan"]["driver_mode"]["max_input_power"], 12.5
        )
        self.assertEqual(document, before)

    def test_driver_max_conflict_and_unexpected_existing_value_are_not_overwritten(self):
        conflicted = _load_fixture("config_one_supply.json")
        conflicted["driver_mode"]["max_input_power"] = 10.0
        conflicted["test_plan"]["driver_mode"]["max_input_power"] = 20.0
        before = copy.deepcopy(conflicted)
        preview = preview_configuration_migration(
            conflicted,
            confirm_power_reference=True,
            driver_max_input_power=30.0,
        )
        conflict_issues = [
            issue
            for issue in preview.issues
            if issue.code == "configuration.migration.conflict"
            and issue.path == "driver_mode.max_input_power"
        ]
        self.assertEqual(len(conflict_issues), 1)
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(candidate["driver_mode"]["max_input_power"], 10.0)
        self.assertEqual(
            candidate["test_plan"]["driver_mode"]["max_input_power"], 20.0
        )
        self.assertEqual(conflicted, before)

        unexpected = _load_fixture("config_one_supply.json")
        unexpected["driver_mode"]["max_input_power"] = "not-a-number"
        before = copy.deepcopy(unexpected)
        preview = preview_configuration_migration(
            unexpected,
            confirm_power_reference=True,
            driver_max_input_power=30.0,
        )
        invalid_issues = [
            issue
            for issue in preview.issues
            if issue.code == "configuration.migration.invalid_value"
            and issue.path == "driver_mode.max_input_power"
        ]
        self.assertEqual(len(invalid_issues), 1)
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(
            candidate["driver_mode"]["max_input_power"], "not-a-number"
        )
        self.assertNotIn(
            "max_input_power", candidate["test_plan"]["driver_mode"]
        )
        self.assertEqual(unexpected, before)

    def test_driver_max_invalid_provided_values_fail_then_retry_succeeds(self):
        document = _load_fixture("config_one_supply.json")
        before = copy.deepcopy(document)
        for invalid in (float("nan"), float("inf"), -float("inf"), "12", True):
            with self.subTest(value=repr(invalid)):
                first = preview_configuration_migration(
                    document,
                    confirm_power_reference=True,
                    driver_max_input_power=invalid,
                )
                second = preview_configuration_migration(
                    document,
                    confirm_power_reference=True,
                    driver_max_input_power=invalid,
                )
                self.assertEqual(
                    [issue.code for issue in first.issues].count(
                        "configuration.migration.invalid_value"
                    ),
                    1,
                )
                self.assertTrue(
                    any(
                        issue.code == "configuration.migration.invalid_value"
                        and issue.path == "driver_mode.max_input_power"
                        for issue in first.issues
                    )
                )
                self.assertEqual(
                    {item.path for item in first.completion_items},
                    {
                        "driver_mode.max_input_power",
                        "test_plan.driver_mode.max_input_power",
                    },
                )
                self.assertEqual(
                    first.source_fingerprint, second.source_fingerprint
                )
                self.assertEqual(
                    thaw_value(first.candidate_document),
                    thaw_value(second.candidate_document),
                )
                candidate = thaw_value(first.candidate_document)
                self.assertNotIn("max_input_power", candidate["driver_mode"])
                self.assertNotIn(
                    "max_input_power", candidate["test_plan"]["driver_mode"]
                )
                self.assertEqual(document, before)

        recovered = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=7.5,
        )
        self.assertEqual(recovered.issues, ())
        self.assertEqual(recovered.completion_items, ())
        candidate = thaw_value(recovered.candidate_document)
        self.assertEqual(candidate["driver_mode"]["max_input_power"], 7.5)
        self.assertEqual(
            candidate["test_plan"]["driver_mode"]["max_input_power"], 7.5
        )
        self.assertEqual(document, before)

    def test_driver_one_sided_existing_value_records_old_values_and_writes_both(self):
        document = _load_fixture("config_one_supply.json")
        document["driver_mode"]["max_input_power"] = 8.0
        before = copy.deepcopy(document)
        preview = preview_configuration_migration(
            document, confirm_power_reference=True
        )
        self.assertEqual(
            {item.path for item in preview.completion_items},
            {"test_plan.driver_mode.max_input_power"},
        )
        self.assertEqual(
            preview.completion_items[0].current_value, MISSING
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(candidate["driver_mode"]["max_input_power"], 8.0)
        self.assertNotIn(
            "max_input_power", candidate["test_plan"]["driver_mode"]
        )

        confirmed = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertEqual(confirmed.issues, ())
        changes = _change_by_path(confirmed)
        self.assertEqual(
            changes["driver_mode.max_input_power"].old_value, 8.0
        )
        self.assertEqual(
            changes["driver_mode.max_input_power"].new_value, 12.5
        )
        self.assertIs(
            changes["test_plan.driver_mode.max_input_power"].old_value,
            MISSING,
        )
        self.assertEqual(
            changes["test_plan.driver_mode.max_input_power"].new_value, 12.5
        )
        candidate = thaw_value(confirmed.candidate_document)
        self.assertEqual(candidate["driver_mode"]["max_input_power"], 12.5)
        self.assertEqual(
            candidate["test_plan"]["driver_mode"]["max_input_power"], 12.5
        )
        self.assertEqual(document, before)

    def test_driver_existing_equal_max_is_preserved_without_rewrite(self):
        document = _load_fixture("config_one_supply.json")
        document["driver_mode"]["max_input_power"] = 9.0
        document["test_plan"]["driver_mode"]["max_input_power"] = 9.0
        before = copy.deepcopy(document)
        preview = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=99.0,
        )
        self.assertEqual(preview.completion_items, ())
        self.assertEqual(preview.issues, ())
        self.assertNotIn("driver_mode.max_input_power", _change_by_path(preview))
        self.assertNotIn(
            "test_plan.driver_mode.max_input_power", _change_by_path(preview)
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(candidate["driver_mode"]["max_input_power"], 9.0)
        self.assertEqual(
            candidate["test_plan"]["driver_mode"]["max_input_power"], 9.0
        )
        self.assertEqual(document, before)

    def test_driver_mode_non_mapping_reports_each_existing_shape_issue(self):
        both = _load_fixture("config_one_supply.json")
        both["driver_mode"] = "oops"
        both["test_plan"]["driver_mode"] = "oops"
        before = copy.deepcopy(both)
        preview = preview_configuration_migration(
            both,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        issue_keys = {(issue.code, issue.path) for issue in preview.issues}
        self.assertIn(
            ("configuration.migration.invalid_shape", "driver_mode"),
            issue_keys,
        )
        self.assertIn(
            ("configuration.migration.invalid_shape", "test_plan.driver_mode"),
            issue_keys,
        )
        self.assertEqual(preview.completion_items, ())
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(candidate["driver_mode"], "oops")
        self.assertEqual(candidate["test_plan"]["driver_mode"], "oops")
        repeated = preview_configuration_migration(
            both,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertEqual(
            [issue.path for issue in repeated.issues],
            [issue.path for issue in preview.issues],
        )
        self.assertEqual(both, before)

        root_only = _load_fixture("config_one_supply.json")
        root_only["driver_mode"] = "oops"
        root_only["test_plan"].pop("driver_mode", None)
        before = copy.deepcopy(root_only)
        preview = preview_configuration_migration(
            root_only,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        issue_keys = {(issue.code, issue.path) for issue in preview.issues}
        self.assertIn(
            ("configuration.migration.invalid_shape", "driver_mode"),
            issue_keys,
        )
        self.assertNotIn(
            ("configuration.migration.invalid_shape", "test_plan.driver_mode"),
            issue_keys,
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(candidate["driver_mode"], "oops")
        self.assertNotIn("driver_mode", candidate["test_plan"])
        self.assertEqual(root_only, before)

    def test_huge_integer_driver_max_is_structured_invalid_value_without_overflow(self):
        huge = 10**400
        existing = _load_fixture("config_one_supply.json")
        existing["driver_mode"]["max_input_power"] = huge
        before = copy.deepcopy(existing)
        preview = preview_configuration_migration(
            existing, confirm_power_reference=True
        )
        self.assertTrue(
            any(
                issue.code == "configuration.migration.invalid_value"
                and issue.path == "driver_mode.max_input_power"
                for issue in preview.issues
            )
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(candidate["driver_mode"]["max_input_power"], huge)
        self.assertNotIn(
            "max_input_power", candidate["test_plan"]["driver_mode"]
        )
        self.assertEqual(existing, before)

        provided = _load_fixture("config_one_supply.json")
        before = copy.deepcopy(provided)
        preview = preview_configuration_migration(
            provided,
            confirm_power_reference=True,
            driver_max_input_power=huge,
        )
        self.assertTrue(
            any(
                issue.code == "configuration.migration.invalid_value"
                and issue.path == "driver_mode.max_input_power"
                for issue in preview.issues
            )
        )
        self.assertEqual(
            {item.path for item in preview.completion_items},
            {
                "driver_mode.max_input_power",
                "test_plan.driver_mode.max_input_power",
            },
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertNotIn("max_input_power", candidate["driver_mode"])
        self.assertNotIn(
            "max_input_power", candidate["test_plan"]["driver_mode"]
        )
        repeated = preview_configuration_migration(
            provided,
            confirm_power_reference=True,
            driver_max_input_power=huge,
        )
        self.assertEqual(preview.source_fingerprint, repeated.source_fingerprint)
        self.assertEqual(
            thaw_value(preview.candidate_document),
            thaw_value(repeated.candidate_document),
        )
        self.assertEqual(provided, before)

    def test_editing_signal_source_invalid_scan_is_reported_without_guessing(self):
        bad_scalars = _load_fixture("config_one_supply.json")
        bad_scalars["signal_source"]["start_power"] = "abc"
        bad_scalars["signal_source"]["stop_power"] = "def"
        bad_scalars["signal_source"]["step"] = "ghi"
        before = copy.deepcopy(bad_scalars)
        preview = preview_configuration_migration(
            bad_scalars,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        scalar_issues = {
            (issue.code, issue.path)
            for issue in preview.issues
            if issue.path in {
                "signal_source.start_power",
                "signal_source.stop_power",
                "signal_source.step",
            }
        }
        self.assertEqual(
            scalar_issues,
            {
                ("configuration.migration.invalid_value", "signal_source.start_power"),
                ("configuration.migration.invalid_value", "signal_source.stop_power"),
                ("configuration.migration.invalid_value", "signal_source.step"),
            },
        )
        candidate = thaw_value(preview.candidate_document)
        root_plan = candidate["signal_source"]["power_scan_plans"][0]
        self.assertEqual(root_plan["start_power"], "abc")
        self.assertEqual(root_plan["stop_power"], "def")
        self.assertEqual(root_plan["step"], "ghi")
        self.assertNotIn("start_power", candidate["signal_source"])
        self.assertEqual(bad_scalars, before)

        bad_plans = _load_fixture("config_one_supply.json")
        for key in ("start_power", "stop_power", "step"):
            bad_plans["signal_source"].pop(key, None)
        bad_plans["signal_source"]["power_scan_plans"] = "bad"
        bad_plans["signal_source"]["power_reference"] = "dut_input"
        bad_plans["test_plan"]["signal_source"]["power_reference"] = "dut_input"
        before = copy.deepcopy(bad_plans)
        preview = preview_configuration_migration(
            bad_plans,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertTrue(
            any(
                issue.code == "configuration.migration.invalid_shape"
                and issue.path == "signal_source.power_scan_plans"
                for issue in preview.issues
            )
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(candidate["signal_source"]["power_scan_plans"], "bad")
        self.assertEqual(bad_plans, before)

    def test_valid_mixed_scan_shapes_are_preserved_without_scan_issues(self):
        document = _load_fixture("config_one_supply.json")
        root_signal = document["signal_source"]
        for key in ("start_power", "stop_power", "step"):
            root_signal.pop(key, None)
        root_signal["power_scan_plans"] = [
            {"start_power": -40.0, "step": 0.5, "stop_power": -28.0}
        ]
        root_signal["power_reference"] = "dut_input"
        root_signal["retained_root_edge"] = {"x": [1, 2]}
        document["test_plan"]["signal_source"].pop("power_reference", None)
        document["test_plan"]["signal_source"]["retained_formal_edge"] = {
            "y": True
        }
        before = copy.deepcopy(document)
        preview = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertEqual(preview.issues, ())
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(
            candidate["signal_source"]["power_scan_plans"],
            [{"start_power": -40.0, "step": 0.5, "stop_power": -28.0}],
        )
        self.assertEqual(
            candidate["signal_source"]["retained_root_edge"], {"x": [1, 2]}
        )
        self.assertEqual(
            candidate["test_plan"]["signal_source"]["retained_formal_edge"],
            {"y": True},
        )
        self.assertEqual(
            candidate["test_plan"]["signal_source"]["power_reference"],
            "dut_input",
        )
        self.assertEqual(document, before)

    def test_missing_and_explicit_null_are_distinguishable(self):
        document = _load_fixture("config_one_supply.json")
        document["signal_source"]["power_reference"] = None
        document["driver_mode"]["max_input_power"] = None
        before = copy.deepcopy(document)
        unconfirmed = preview_configuration_migration(document)
        confirmations = {
            item.path: item for item in unconfirmed.confirmation_items
        }
        self.assertIsNone(
            confirmations["signal_source.power_reference"].current_value
        )
        self.assertIs(
            confirmations["test_plan.signal_source.power_reference"].current_value,
            MISSING,
        )
        completions = {item.path: item for item in unconfirmed.completion_items}
        self.assertIsNone(completions["driver_mode.max_input_power"].current_value)
        self.assertIs(
            completions["test_plan.driver_mode.max_input_power"].current_value,
            MISSING,
        )

        confirmed = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=11.25,
        )
        self.assertEqual(confirmed.issues, ())
        changes = _change_by_path(confirmed)
        self.assertIsNone(
            changes["signal_source.power_reference"].old_value
        )
        self.assertIs(
            changes["test_plan.signal_source.power_reference"].old_value,
            MISSING,
        )
        self.assertIsNone(changes["driver_mode.max_input_power"].old_value)
        self.assertIs(
            changes["test_plan.driver_mode.max_input_power"].old_value,
            MISSING,
        )
        self.assertEqual(
            changes["signal_source.power_reference"].new_value, "dut_input"
        )
        self.assertEqual(
            changes["test_plan.signal_source.power_reference"].new_value,
            "dut_input",
        )
        self.assertEqual(changes["driver_mode.max_input_power"].new_value, 11.25)
        self.assertEqual(
            changes["test_plan.driver_mode.max_input_power"].new_value, 11.25
        )
        candidate = thaw_value(confirmed.candidate_document)
        self.assertEqual(
            candidate["signal_source"]["power_reference"], "dut_input"
        )
        self.assertEqual(
            candidate["test_plan"]["signal_source"]["power_reference"],
            "dut_input",
        )
        self.assertEqual(candidate["driver_mode"]["max_input_power"], 11.25)
        self.assertEqual(
            candidate["test_plan"]["driver_mode"]["max_input_power"], 11.25
        )
        self.assertEqual(document, before)

    def test_power_reference_unexpected_and_conflict_are_not_overwritten(self):
        unexpected = _load_fixture("config_one_supply.json")
        unexpected["signal_source"]["power_reference"] = "source_output"
        before = copy.deepcopy(unexpected)
        preview = preview_configuration_migration(
            unexpected, confirm_power_reference=True
        )
        self.assertTrue(
            any(
                issue.code == "configuration.migration.unexpected_value"
                and issue.path == "signal_source.power_reference"
                for issue in preview.issues
            )
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(
            candidate["signal_source"]["power_reference"], "source_output"
        )
        self.assertNotIn(
            "power_reference", candidate["test_plan"]["signal_source"]
        )
        self.assertEqual(unexpected, before)

        conflicted = _load_fixture("config_one_supply.json")
        conflicted["signal_source"]["power_reference"] = "dut_input"
        conflicted["test_plan"]["signal_source"]["power_reference"] = (
            "source_output"
        )
        before = copy.deepcopy(conflicted)
        preview = preview_configuration_migration(
            conflicted, confirm_power_reference=True
        )
        self.assertTrue(
            any(
                issue.code == "configuration.migration.conflict"
                and issue.path == "signal_source.power_reference"
                for issue in preview.issues
            )
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(
            candidate["signal_source"]["power_reference"], "dut_input"
        )
        self.assertEqual(
            candidate["test_plan"]["signal_source"]["power_reference"],
            "source_output",
        )
        self.assertEqual(conflicted, before)

    def test_preview_is_deeply_immutable_and_input_mutation_does_not_leak(self):
        document = _load_fixture("config_one_supply.json")
        preview = preview_configuration_migration(document)
        with self.assertRaises(AttributeError):
            preview.changes[0].path = "tampered"
        with self.assertRaises(TypeError):
            preview.candidate_document["schema_version"] = "1.0"
        with self.assertRaises(TypeError):
            preview.candidate_document["test_plan"]["schema_version"] = "1.0"
        changes = _change_by_path(preview)
        shape_change = changes["signal_source.power_scan_plans"]
        self.assertIsInstance(shape_change.new_value, tuple)
        self.assertIs(shape_change.old_value, MISSING)
        with self.assertRaises(TypeError):
            shape_change.new_value[0]["start_power"] = 999
        with self.assertRaises(AttributeError):
            preview.completion_items[0].current_value = 1

        preview_before_mutation = thaw_value(preview.candidate_document)
        document["test_plan"]["plan_id"] = "mutated-after-preview"
        self.assertEqual(
            thaw_value(preview.candidate_document), preview_before_mutation
        )
        self.assertEqual(
            preview.candidate_document["test_plan"]["plan_id"],
            "gui-configuration",
        )


class ClassificationAndInjectionTests(unittest.TestCase):
    """版本分类复用、author_document 注入哨兵与 A/B/A 单变量对照。"""

    def test_version_classification_rules_drive_preview_outcomes(self):
        current = _load_fixture("config_one_supply.json")
        for section in (current, current["test_plan"], current["run_mapping"]):
            section["schema_version"] = "1.2"
        preview = preview_configuration_migration(current)
        self.assertIs(preview.outcome, ConfigurationMigrationOutcome.NOT_REQUIRED)
        self.assertEqual(preview.source_version, "1.2")
        self.assertIsNone(preview.target_version)
        self.assertIsNone(preview.candidate_document)
        self.assertEqual(preview.changes, ())
        self.assertEqual(preview.issues, ())
        self.assertEqual(preview.source_fingerprint, configuration_document_fingerprint(current))

        for version, expected_code in (
            ("1.0", "configuration.version.retired"),
            ("abc", "configuration.version.unknown"),
            ("1.3", "configuration.version.newer"),
        ):
            with self.subTest(version=version):
                document = _load_fixture("config_one_supply.json")
                document["schema_version"] = version
                classification = classify_configuration_version(document)
                self.assertEqual(classification.code, expected_code)
                preview = preview_configuration_migration(document)
                self.assertIs(
                    preview.outcome, ConfigurationMigrationOutcome.REJECTED
                )
                self.assertIsNone(preview.candidate_document)
                self.assertIsNone(preview.target_version)
                self.assertEqual(preview.changes, ())
                self.assertEqual(len(preview.issues), 1)
                issue = preview.issues[0]
                self.assertEqual(issue.code, classification.code)
                self.assertEqual(issue.path, classification.path)
                self.assertEqual(issue.message, classification.message)

        legacy = _load_fixture("config_one_supply.json")
        del legacy["schema_version"]
        classification = classify_configuration_version(legacy)
        self.assertEqual(
            classification.status,
            ConfigurationVersionStatus.MISSING_LEGACY_DOCUMENT,
        )
        preview = preview_configuration_migration(legacy)
        self.assertIs(preview.outcome, ConfigurationMigrationOutcome.REJECTED)
        self.assertEqual(preview.issues[0].code, classification.code)
        self.assertEqual(preview.issues[0].path, classification.path)
        self.assertEqual(preview.issues[0].message, classification.message)

        legacy_field = {
            "instruments": {
                "power_supplies": {
                    "DP8B1519": {
                        "channels": {"CH1": {"role": "drain"}},
                    }
                }
            }
        }
        classification = classify_configuration_version(legacy_field)
        self.assertEqual(
            classification.code, "configuration.version.missing_legacy_field"
        )
        preview = preview_configuration_migration(legacy_field)
        self.assertIs(preview.outcome, ConfigurationMigrationOutcome.REJECTED)
        self.assertEqual(preview.issues[0].code, classification.code)
        self.assertEqual(preview.issues[0].path, classification.path)
        self.assertEqual(preview.issues[0].message, classification.message)

        new_draft = {
            "test_frequencies": [2.4],
            "signal_source": {"start_power": -10.0, "stop_power": 0.0, "step": 1.0},
        }
        classification = classify_configuration_version(new_draft)
        self.assertEqual(
            classification.status, ConfigurationVersionStatus.MISSING_NEW_DRAFT
        )
        preview = preview_configuration_migration(new_draft)
        self.assertIs(preview.outcome, ConfigurationMigrationOutcome.NOT_REQUIRED)
        self.assertIsNone(preview.candidate_document)
        self.assertEqual(preview.changes, ())
        self.assertEqual(preview.issues, ())

        upgradable = _load_fixture("config_one_supply.json")
        self.assertEqual(
            classify_configuration_version(upgradable).status,
            ConfigurationVersionStatus.UPGRADABLE,
        )
        self.assertIs(
            preview_configuration_migration(upgradable).outcome,
            ConfigurationMigrationOutcome.UPGRADE_AVAILABLE,
        )

    def test_mixed_formal_section_versions_are_rejected_without_version_rewrite(self):
        document = _load_fixture("config_one_supply.json")
        document["test_plan"]["schema_version"] = "2.0"
        document["run_mapping"]["schema_version"] = "1.0"
        before = copy.deepcopy(document)
        preview = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        issue_keys = {(issue.code, issue.path) for issue in preview.issues}
        self.assertIn(
            ("configuration.migration.conflict", "test_plan.schema_version"),
            issue_keys,
        )
        self.assertIn(
            ("configuration.migration.conflict", "run_mapping.schema_version"),
            issue_keys,
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(
            (
                candidate["schema_version"],
                candidate["test_plan"]["schema_version"],
                candidate["run_mapping"]["schema_version"],
            ),
            ("1.1", "2.0", "1.0"),
        )
        self.assertEqual(
            [
                change.path
                for change in preview.changes
                if change.path.endswith("schema_version")
            ],
            [],
        )
        repeated = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertEqual(
            [issue.path for issue in repeated.issues],
            [issue.path for issue in preview.issues],
        )
        self.assertEqual(document, before)

    def test_preview_consumes_injected_classification_sentinel(self):
        document = _load_fixture("config_one_supply.json")
        sentinel = ConfigurationVersionClassification(
            ConfigurationVersionStatus.CURRENT,
            "sentinel.current",
            "schema_version",
            "sentinel classification says current",
        )
        with patch(
            "application.configuration_migration.classify_configuration_version",
            return_value=sentinel,
        ) as classifier:
            preview = preview_configuration_migration(document)
        classifier.assert_called_once_with(document)
        self.assertIs(preview.outcome, ConfigurationMigrationOutcome.NOT_REQUIRED)
        self.assertIsNone(preview.candidate_document)
        self.assertEqual(preview.issues, ())

        rejected = ConfigurationVersionClassification(
            ConfigurationVersionStatus.RETIRED,
            "sentinel.retired",
            "schema_version",
            "sentinel classification says retired",
        )
        with patch(
            "application.configuration_migration.classify_configuration_version",
            return_value=rejected,
        ):
            preview = preview_configuration_migration(document)
        self.assertIs(preview.outcome, ConfigurationMigrationOutcome.REJECTED)
        self.assertEqual(preview.issues[0].code, "sentinel.retired")
        self.assertEqual(
            preview.issues[0].message, "sentinel classification says retired"
        )

    def test_preview_never_calls_author_document(self):
        document = _load_fixture("config_one_supply.json")
        with patch.object(
            ConfigurationAuthoringService,
            "author_document",
            side_effect=AssertionError("author_document sentinel must not be called"),
        ) as sentinel:
            unconfirmed = preview_configuration_migration(document)
            confirmed = preview_configuration_migration(
                document,
                confirm_power_reference=True,
                driver_max_input_power=12.5,
            )
        self.assertFalse(sentinel.called)
        self.assertIsNotNone(unconfirmed.candidate_document)
        self.assertIsNotNone(confirmed.candidate_document)
        self.assertEqual(confirmed.issues, ())

    def test_single_variable_confirmation_aba(self):
        document = _load_fixture("config_one_supply.json")
        document["driver_mode"]["enabled"] = False
        document["test_plan"]["driver_mode"]["enabled"] = False
        document["run_mapping"]["driver_mode"]["enabled"] = False
        before = copy.deepcopy(document)

        first = preview_configuration_migration(document)
        self.assertEqual(
            {item.path for item in first.confirmation_items},
            {
                "signal_source.power_reference",
                "test_plan.signal_source.power_reference",
            },
        )
        self.assertEqual(first.completion_items, ())
        first_candidate = thaw_value(first.candidate_document)
        self.assertNotIn(
            "power_reference", first_candidate["signal_source"]
        )
        self.assertNotIn(
            "power_reference", first_candidate["test_plan"]["signal_source"]
        )
        self.assertEqual(
            _diff_paths(document, first_candidate),
            VERSION_PATHS | SHAPE_PATHS,
        )
        self.assertTrue(
            any(
                issue.path == "signal_source.power_reference"
                for issue in first.issues
            )
        )

        confirmed = preview_configuration_migration(
            document, confirm_power_reference=True
        )
        self.assertEqual(confirmed.confirmation_items, ())
        self.assertEqual(confirmed.completion_items, ())
        self.assertEqual(confirmed.issues, ())
        confirmed_candidate = thaw_value(confirmed.candidate_document)
        self.assertEqual(
            confirmed_candidate["signal_source"]["power_reference"],
            "dut_input",
        )
        self.assertEqual(
            confirmed_candidate["test_plan"]["signal_source"]["power_reference"],
            "dut_input",
        )
        self.assertEqual(
            _diff_paths(
                first_candidate,
                confirmed_candidate,
            ),
            {
                "signal_source.power_reference",
                "test_plan.signal_source.power_reference",
            },
        )

        second = preview_configuration_migration(document)
        self.assertEqual(
            {item.path for item in second.confirmation_items},
            {item.path for item in first.confirmation_items},
        )
        self.assertEqual(
            thaw_value(second.candidate_document), first_candidate
        )
        self.assertEqual(
            {issue.path for issue in second.issues},
            {issue.path for issue in first.issues},
        )
        self.assertEqual(
            _diff_paths(document, thaw_value(second.candidate_document)),
            VERSION_PATHS | SHAPE_PATHS,
        )
        self.assertEqual(document, before)


class ResilienceTests(unittest.TestCase):
    """纯内存迁移的重复、坏输入、失败隔离与原始数据保留反证。"""

    def test_repeated_preview_and_domain_conversion_are_deterministic(self):
        document = _load_fixture("config_one_supply.json")
        before = copy.deepcopy(document)
        first = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        second = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertEqual(first.source_fingerprint, second.source_fingerprint)
        reordered = {key: document[key] for key in reversed(list(document))}
        self.assertEqual(
            configuration_document_fingerprint(reordered),
            configuration_document_fingerprint(document),
        )
        changed = copy.deepcopy(document)
        changed["test_plan"]["plan_id"] = "changed-plan"
        self.assertNotEqual(
            configuration_document_fingerprint(changed),
            configuration_document_fingerprint(document),
        )
        self.assertEqual(first.changes, second.changes)
        self.assertEqual(
            thaw_value(first.candidate_document),
            thaw_value(second.candidate_document),
        )
        self.assertEqual(first.issues, second.issues)
        self.assertEqual(document, before)

        domain_first = convert_configuration_document(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        domain_second = convert_configuration_document(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertEqual(
            domain_first.candidate_document, domain_second.candidate_document
        )
        domain_changes = {change.path: change for change in domain_first.changes}
        self.assertIs(
            domain_changes["signal_source.power_reference"].old_value,
            DOMAIN_MISSING,
        )
        self.assertEqual(
            domain_first.candidate_document,
            thaw_value(first.candidate_document),
        )
        domain_first.candidate_document["test_plan"]["plan_id"] = "mutated"
        again = convert_configuration_document(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertEqual(again.candidate_document, domain_second.candidate_document)
        self.assertEqual(document, before)

    def test_malformed_inputs_report_issues_without_mutating_or_guessing(self):
        both_shapes = _load_fixture("config_one_supply.json")
        plan_shape = [{"start_power": -40.0, "step": 0.5, "stop_power": -28.0}]
        both_shapes["signal_source"]["power_scan_plans"] = copy.deepcopy(plan_shape)
        both_shapes["test_plan"]["signal_source"]["power_scan_plans"] = copy.deepcopy(
            plan_shape
        )
        before = copy.deepcopy(both_shapes)
        preview = preview_configuration_migration(
            both_shapes,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertTrue(
            any(
                issue.code == "configuration.migration.conflict"
                and issue.path == "signal_source"
                for issue in preview.issues
            )
        )
        self.assertTrue(
            any(
                issue.code == "configuration.migration.conflict"
                and issue.path == "test_plan.signal_source"
                for issue in preview.issues
            )
        )
        candidate = thaw_value(preview.candidate_document)
        for section_path in ("signal_source", "test_plan.signal_source"):
            section = candidate
            for part in section_path.split("."):
                section = section[part]
            self.assertIn("start_power", section)
            self.assertIn("stop_power", section)
            self.assertIn("step", section)
            self.assertEqual(section["power_scan_plans"], plan_shape)
        self.assertEqual(both_shapes, before)

        partial = _load_fixture("config_one_supply.json")
        del partial["signal_source"]["step"]
        before = copy.deepcopy(partial)
        preview = preview_configuration_migration(
            partial,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertTrue(
            any(
                issue.code == "configuration.migration.invalid_shape"
                and issue.path == "signal_source"
                for issue in preview.issues
            )
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertNotIn("power_scan_plans", candidate["signal_source"])
        self.assertNotIn("step", candidate["signal_source"])
        self.assertIn("start_power", candidate["signal_source"])
        self.assertEqual(partial, before)

        non_mapping_section = _load_fixture("config_one_supply.json")
        non_mapping_section["signal_source"] = "oops"
        before = copy.deepcopy(non_mapping_section)
        preview = preview_configuration_migration(
            non_mapping_section,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertTrue(
            any(
                issue.code == "configuration.migration.invalid_shape"
                and issue.path == "signal_source"
                for issue in preview.issues
            )
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(candidate["signal_source"], "oops")
        self.assertEqual(non_mapping_section, before)

        bad_formal = _load_fixture("config_one_supply.json")
        bad_formal["test_plan"] = "not-a-mapping"
        before = copy.deepcopy(bad_formal)
        preview = preview_configuration_migration(
            bad_formal,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertIs(
            preview.outcome, ConfigurationMigrationOutcome.UPGRADE_AVAILABLE
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertEqual(candidate["test_plan"], "not-a-mapping")
        self.assertTrue(
            any(
                issue.path == "test_plan"
                and issue.code == "configuration.migration.validation"
                for issue in preview.issues
            )
        )
        self.assertEqual(bad_formal, before)

        missing_section_version = _load_fixture("config_one_supply.json")
        del missing_section_version["test_plan"]["schema_version"]
        before = copy.deepcopy(missing_section_version)
        preview = preview_configuration_migration(
            missing_section_version,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertTrue(
            any(
                issue.code == "configuration.migration.invalid_shape"
                and issue.path == "test_plan.schema_version"
                for issue in preview.issues
            )
        )
        candidate = thaw_value(preview.candidate_document)
        self.assertNotIn("schema_version", candidate["test_plan"])
        self.assertEqual(candidate["schema_version"], "1.1")
        self.assertEqual(candidate["run_mapping"]["schema_version"], "1.1")
        self.assertEqual(
            [
                change.path
                for change in preview.changes
                if change.path.endswith("schema_version")
            ],
            [],
        )
        self.assertEqual(missing_section_version, before)

        for bad_document in (None, ["not", "a", "mapping"], "text"):
            preview = preview_configuration_migration(bad_document)  # type: ignore[arg-type]
            self.assertIs(
                preview.outcome, ConfigurationMigrationOutcome.REJECTED
            )
            self.assertIsNone(preview.candidate_document)
            self.assertEqual(preview.changes, ())
            self.assertEqual(
                preview.issues[0].code,
                "configuration.migration.invalid_document",
            )
            self.assertEqual(
                len(preview.source_fingerprint), 64
            )
        with self.assertRaises(TypeError):
            convert_configuration_document(["not", "a", "mapping"])  # type: ignore[arg-type]

    def test_validator_failure_is_isolated_and_retry_succeeds(self):
        document = _load_fixture("config_one_supply.json")
        before = copy.deepcopy(document)
        with patch(
            "application.configuration_migration.validate_test_plan",
            side_effect=ValueError("validator sentinel failure"),
        ):
            failed = preview_configuration_migration(
                document,
                confirm_power_reference=True,
                driver_max_input_power=12.5,
            )
            repeated = preview_configuration_migration(
                document,
                confirm_power_reference=True,
                driver_max_input_power=12.5,
            )
        self.assertIs(
            failed.outcome, ConfigurationMigrationOutcome.UPGRADE_AVAILABLE
        )
        sentinel_issues = [
            issue
            for issue in failed.issues
            if issue.code == "configuration.migration.validation"
            and issue.path == "test_plan"
            and "validator sentinel failure" in issue.message
        ]
        self.assertEqual(len(sentinel_issues), 1)
        self.assertEqual(
            failed.source_fingerprint, repeated.source_fingerprint
        )
        self.assertEqual(
            thaw_value(failed.candidate_document),
            thaw_value(repeated.candidate_document),
        )
        self.assertEqual(document, before)

        recovered = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertEqual(recovered.issues, ())
        self.assertIsNotNone(recovered.candidate_document)
        self.assertEqual(document, before)

    def test_overflow_error_validator_boundary_keeps_other_validators_and_retry(self):
        document = _load_fixture("config_one_supply.json")
        document["test_plan"]["frequencies"]["values"] = [10**400]
        before = copy.deepcopy(document)
        first = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        second = preview_configuration_migration(
            document,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertTrue(
            any(
                issue.code == "configuration.migration.validation"
                and issue.path == "test_plan"
                and "int too large" in issue.message
                for issue in first.issues
            )
        )
        self.assertEqual(first.source_fingerprint, second.source_fingerprint)
        self.assertEqual(
            thaw_value(first.candidate_document),
            thaw_value(second.candidate_document),
        )
        self.assertEqual(document, before)

        clean = _load_fixture("config_one_supply.json")
        with patch(
            "application.configuration_migration.validate_test_plan",
            side_effect=OverflowError("overflow sentinel failure"),
        ), patch(
            "application.configuration_migration.validate_hardware_connections",
            wraps=real_validate_hardware_connections,
        ) as hardware:
            failed = preview_configuration_migration(
                clean,
                confirm_power_reference=True,
                driver_max_input_power=12.5,
            )
        self.assertTrue(hardware.called)
        self.assertTrue(
            any(
                issue.code == "configuration.migration.validation"
                and issue.path == "test_plan"
                and "overflow sentinel failure" in issue.message
                for issue in failed.issues
            )
        )
        recovered = preview_configuration_migration(
            clean,
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertEqual(recovered.issues, ())
        self.assertIsNotNone(recovered.candidate_document)

    def test_preview_does_not_open_or_write_files(self):
        document = _load_fixture("config_one_supply.json")
        with patch(
            "builtins.open",
            side_effect=AssertionError("preview must not perform file I/O"),
        ):
            unconfirmed = preview_configuration_migration(document)
            confirmed = preview_configuration_migration(
                document,
                confirm_power_reference=True,
                driver_max_input_power=12.5,
            )
        self.assertIsNotNone(unconfirmed.candidate_document)
        self.assertIsNotNone(confirmed.candidate_document)
        self.assertEqual(confirmed.issues, ())


class _ScriptedConfigurationPort:
    """在真实配置适配器外包一层可编排的 load 响应与调用计数。"""

    def __init__(self, inner, *, load_overrides=None):
        self._inner = inner
        self._load_overrides = dict(load_overrides or {})
        self.load_calls = 0
        self.save_calls = 0

    def load(self):
        self.load_calls += 1
        if self.load_calls in self._load_overrides:
            return copy.deepcopy(self._load_overrides[self.load_calls])
        return self._inner.load()

    def save(self, configuration):
        self.save_calls += 1
        return self._inner.save(configuration)


class RootConfigurationMigrationExecutionTests(unittest.TestCase):
    """S3.4：临时目录真实配置适配器/审计适配器下的根 1.1→1.2 执行语义。"""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.config_path = self.directory / "config.json"
        self.audit_path = self.directory / "configuration_migration_log.json"
        self.original_document = _load_fixture("config_one_supply.json")
        self.config_path.write_text(
            json.dumps(self.original_document, indent=4, ensure_ascii=False),
            encoding="utf-8",
        )
        self.original_bytes = self.config_path.read_bytes()
        self.adapter = JsonConfigurationAdapter(self.config_path)
        self.audit_log = FileConfigurationMigrationAuditLog(self.audit_path)
        self.preview = preview_configuration_migration(
            self.original_document,
            source_kind="root",
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )

    def _execute(self, preview=None, *, port=None, audit_port=None, **overrides):
        options = {
            "configuration_port": port or self.adapter,
            "audit_port": audit_port or self.audit_log,
            "confirmed": True,
            "confirm_power_reference": True,
            "driver_max_input_power": 12.5,
        }
        options.update(overrides)
        return execute_root_configuration_migration(
            self.preview if preview is None else preview, **options
        )

    def _backup_files(self):
        backup_dir = self.directory / "config_backups"
        if not backup_dir.exists():
            return []
        return sorted(path for path in backup_dir.iterdir() if path.is_file())

    def _audit_events(self):
        if not self.audit_path.exists():
            return []
        return json.loads(self.audit_path.read_text(encoding="utf-8"))["events"]

    def test_explicit_confirmation_writes_1_2_with_backup_audit_and_single_save(self):
        port = _ScriptedConfigurationPort(self.adapter)
        with patch.object(
            ConfigurationAuthoringService,
            "author_document",
            side_effect=AssertionError("execution must not use author_document"),
        ) as author_sentinel:
            result = self._execute(port=port)
        self.assertFalse(author_sentinel.called)

        self.assertIs(result.status, ConfigurationMigrationResultStatus.SUCCEEDED)
        self.assertIs(result.failure_stage, ConfigurationMigrationFailureStage.NONE)
        self.assertIsNone(result.failure_reason)
        self.assertEqual(result.validation_issues, ())
        self.assertEqual(port.save_calls, 1)
        self.assertEqual(port.load_calls, 3)

        repository_methods = {
            name
            for name, value in JsonConfigurationRepository.__dict__.items()
            if callable(value) and not name.startswith("_")
        }
        self.assertEqual(
            repository_methods - {"load", "load_for_run"},
            {"save_document"},
        )

        written = self.adapter.load()
        self.assertEqual(written["schema_version"], "1.2")
        self.assertEqual(written["test_plan"]["schema_version"], "1.2")
        self.assertEqual(written["run_mapping"]["schema_version"], "1.2")
        expected_diff = (
            VERSION_PATHS
            | SHAPE_PATHS
            | _missing_power_paths(self.original_document)
            | _missing_driver_paths(self.original_document)
        )
        self.assertEqual(_diff_paths(self.original_document, written), expected_diff)

        self.assertEqual(validate_test_plan(written["test_plan"]).errors, [])
        configuration = RunConfiguration(
            TestPlan.from_dict(written["test_plan"]),
            RunResourceMapping.from_dict(written["run_mapping"]),
        )
        self.assertEqual(
            validate_run_configuration(
                configuration, require_runnable=False
            ).errors,
            [],
        )
        self.assertEqual(validate_power_plan(written).errors, [])
        self.assertEqual(validate_hardware_connections(written).errors, [])

        backups = self._backup_files()
        self.assertEqual(len(backups), 1)
        self.assertRegex(
            backups[0].name, r"^config\.json\.1\.1\.\d{8}T\d{6}Z\.json$"
        )
        self.assertNotIn(":", backups[0].name)
        self.assertEqual(backups[0].read_bytes(), self.original_bytes)

        events = self._audit_events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["schema"], "auto_test.configuration_migration_audit/1")
        self.assertEqual(event["source"], "root_config")
        self.assertEqual(event["target"], "config.json")
        self.assertEqual(event["source_version"], "1.1")
        self.assertEqual(event["target_version"], "1.2")
        self.assertEqual(
            event["confirmation"],
            {"power_reference": "confirmed", "max_input_power": 12.5},
        )
        self.assertEqual(
            event["result"],
            {
                "status": "succeeded",
                "failure_stage": "none",
                "failure_reason": None,
            },
        )

    def test_driver_disabled_without_max_records_not_applicable_zero_in_audit_summary(self):
        document = copy.deepcopy(self.original_document)
        document["driver_mode"]["enabled"] = False
        document["test_plan"]["driver_mode"]["enabled"] = False
        document["run_mapping"]["driver_mode"]["enabled"] = False
        self.config_path.write_text(
            json.dumps(document, indent=4, ensure_ascii=False), encoding="utf-8"
        )
        original_bytes = self.config_path.read_bytes()
        preview = preview_configuration_migration(
            document,
            source_kind="root",
            confirm_power_reference=True,
            driver_max_input_power=None,
        )
        self.assertIs(
            preview.outcome, ConfigurationMigrationOutcome.UPGRADE_AVAILABLE
        )
        self.assertEqual(preview.completion_items, ())
        self.assertEqual(preview.issues, ())

        result = self._execute(
            preview,
            confirm_power_reference=True,
            driver_max_input_power=None,
        )

        self.assertIs(result.status, ConfigurationMigrationResultStatus.SUCCEEDED)
        written = self.adapter.load()
        self.assertIs(written["driver_mode"]["enabled"], False)
        self.assertNotIn("max_input_power", written["driver_mode"])
        self.assertNotIn("max_input_power", written["test_plan"]["driver_mode"])
        events = self._audit_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(
            events[0]["confirmation"],
            {"power_reference": "confirmed", "max_input_power": 0},
        )
        backups = self._backup_files()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original_bytes)

    def test_unconfirmed_or_unfinished_confirmation_aborts_without_writes(self):
        for overrides in (
            {"confirmed": False},
            {"confirm_power_reference": False},
            {"driver_max_input_power": None},
        ):
            with self.subTest(overrides=overrides):
                port = _ScriptedConfigurationPort(self.adapter)
                result = self._execute(port=port, **overrides)
                self.assertIs(
                    result.status, ConfigurationMigrationResultStatus.ABORTED
                )
                self.assertIs(
                    result.failure_stage,
                    ConfigurationMigrationFailureStage.PRE_WRITE,
                )
                self.assertEqual(port.save_calls, 0)
                self.assertEqual(self.config_path.read_bytes(), self.original_bytes)
                self.assertEqual(self._backup_files(), [])
                self.assertFalse((self.directory / "config_backups").exists())
                self.assertFalse(self.audit_path.exists())

    def test_source_changed_after_preview_aborts_without_writes(self):
        changed = copy.deepcopy(self.original_document)
        changed["test_plan"]["plan_id"] = "changed-after-preview"
        self.config_path.write_text(
            json.dumps(changed, indent=4, ensure_ascii=False), encoding="utf-8"
        )
        changed_bytes = self.config_path.read_bytes()
        port = _ScriptedConfigurationPort(self.adapter)
        result = self._execute(port=port)

        self.assertIs(result.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertEqual(port.save_calls, 0)
        self.assertEqual(self.config_path.read_bytes(), changed_bytes)
        self.assertEqual(self._backup_files(), [])
        self.assertFalse((self.directory / "config_backups").exists())
        self.assertFalse(self.audit_path.exists())

    def test_second_load_mismatch_before_save_aborts_without_writes(self):
        changed = copy.deepcopy(self.original_document)
        changed["run_mapping"]["notes"] = "changed-between-loads"
        port = _ScriptedConfigurationPort(
            self.adapter, load_overrides={2: changed}
        )
        result = self._execute(port=port)

        self.assertIs(result.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertEqual(port.load_calls, 2)
        self.assertEqual(port.save_calls, 0)
        self.assertEqual(self.config_path.read_bytes(), self.original_bytes)
        self.assertEqual(self._backup_files(), [])
        self.assertFalse((self.directory / "config_backups").exists())
        self.assertFalse(self.audit_path.exists())

    def test_backup_failure_aborts_with_backup_stage_and_no_write_or_audit(self):
        port = _ScriptedConfigurationPort(self.adapter)
        with patch(
            "infrastructure.config.json_config_repository.shutil.copy2",
            side_effect=PermissionError(
                "backup token=TOPSECRET_CREDENTIAL_9f3a at "
                "C:/Users/sentinel/private.json"
            ),
        ):
            result = self._execute(port=port)

        self.assertIs(result.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.BACKUP
        )
        self.assertNotIn("TOPSECRET_CREDENTIAL_9f3a", result.failure_reason.message)
        self.assertNotIn("sentinel", result.failure_reason.message)
        self.assertEqual(self.config_path.read_bytes(), self.original_bytes)
        self.assertEqual(self._backup_files(), [])
        self.assertFalse(self.audit_path.exists())

    def test_write_failure_reports_failed_write_with_backup_preserved_and_no_audit(self):
        port = _ScriptedConfigurationPort(self.adapter)
        with patch(
            "infrastructure.config.json_config_repository.write_json_atomic",
            side_effect=OSError(
                "write token=TOPSECRET_CREDENTIAL_9f3a at "
                "C:/Users/sentinel/private.json"
            ),
        ):
            result = self._execute(port=port)

        self.assertIs(result.status, ConfigurationMigrationResultStatus.FAILED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.WRITE
        )
        self.assertNotIn("TOPSECRET_CREDENTIAL_9f3a", result.failure_reason.message)
        self.assertNotIn("sentinel", result.failure_reason.message)
        self.assertEqual(self.config_path.read_bytes(), self.original_bytes)
        backups = self._backup_files()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), self.original_bytes)
        self.assertFalse(self.audit_path.exists())

    def test_audit_failure_reports_partial_success_audit_without_rollback(self):
        port = _ScriptedConfigurationPort(self.adapter)
        with patch(
            "infrastructure.persistence.configuration_migration_log.write_json_atomic",
            side_effect=OSError(
                "audit token=TOPSECRET_CREDENTIAL_9f3a at "
                "C:/Users/sentinel/private.json"
            ),
        ):
            result = self._execute(port=port)

        self.assertIs(
            result.status, ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
        )
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.AUDIT
        )
        self.assertNotIn("TOPSECRET_CREDENTIAL_9f3a", result.failure_reason.message)
        self.assertNotIn("sentinel", result.failure_reason.message)
        self.assertEqual(self.adapter.load()["schema_version"], "1.2")
        self.assertEqual(len(self._backup_files()), 1)
        self.assertFalse(self.audit_path.exists())

    def test_post_write_validation_failure_reports_partial_success_with_issues(self):
        invalid_written = thaw_value(self.preview.candidate_document)
        invalid_written["test_plan"]["driver_mode"].pop("max_input_power", None)
        invalid_written["driver_mode"].pop("max_input_power", None)
        port = _ScriptedConfigurationPort(
            self.adapter, load_overrides={3: invalid_written}
        )
        result = self._execute(port=port)

        self.assertIs(
            result.status, ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
        )
        self.assertIs(
            result.failure_stage,
            ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION,
        )
        self.assertIsNot(
            result.failure_stage, ConfigurationMigrationFailureStage.AUDIT
        )
        self.assertEqual(result.failure_reason.code, "migration.post_write_validation")
        self.assertTrue(result.validation_issues)
        self.assertEqual(self.adapter.load()["schema_version"], "1.2")
        self.assertEqual(len(self._backup_files()), 1)
        events = self._audit_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["result"]["status"], "partial_success")
        self.assertEqual(
            events[0]["result"]["failure_stage"], "post_write_validation"
        )
        self.assertTrue(events[0]["result"].get("validation_issues"))

    def test_audit_event_and_result_use_safe_copy_without_exception_sentinels(self):
        sentinels = (
            "TOPSECRET_CREDENTIAL_9f3a",
            "C:/Users/sentinel/private.json",
        )
        real_validate_test_plan = validate_test_plan
        calls = {"count": 0}

        def flaky_validate_test_plan(plan):
            calls["count"] += 1
            if calls["count"] >= 2:
                raise ValueError(
                    "credential=TOPSECRET_CREDENTIAL_9f3a at "
                    "C:/Users/sentinel/private.json"
                )
            return real_validate_test_plan(plan)

        with patch(
            "application.configuration_migration.validate_test_plan",
            side_effect=flaky_validate_test_plan,
        ):
            result = self._execute()

        self.assertIs(
            result.status, ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
        )
        self.assertIs(
            result.failure_stage,
            ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION,
        )
        self.assertTrue(result.validation_issues)
        persisted = self.audit_path.read_text(encoding="utf-8")
        for sentinel in sentinels:
            self.assertNotIn(sentinel, persisted)
            self.assertNotIn(sentinel, result.failure_reason.message)
            for issue in result.validation_issues:
                self.assertNotIn(sentinel, issue.message)

    def test_post_write_validation_and_audit_failure_preserves_validation_stage(self):
        sentinels = (
            "TOPSECRET_CREDENTIAL_9f3a",
            "C:/Users/sentinel/private.json",
        )
        real_validate_test_plan = validate_test_plan
        calls = {"count": 0}

        def flaky_validate_test_plan(plan):
            calls["count"] += 1
            if calls["count"] >= 2:
                raise ValueError(
                    "validation TOPSECRET_CREDENTIAL_9f3a at "
                    "C:/Users/sentinel/private.json"
                )
            return real_validate_test_plan(plan)

        with patch(
            "application.configuration_migration.validate_test_plan",
            side_effect=flaky_validate_test_plan,
        ), patch(
            "infrastructure.persistence.configuration_migration_log.write_json_atomic",
            side_effect=OSError(
                "audit TOPSECRET_CREDENTIAL_9f3a at "
                "C:/Users/sentinel/private.json"
            ),
        ):
            result = self._execute()

        self.assertIs(
            result.status, ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
        )
        self.assertIs(
            result.failure_stage,
            ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION,
        )
        self.assertIsNot(
            result.failure_stage, ConfigurationMigrationFailureStage.AUDIT
        )
        self.assertEqual(result.failure_reason.code, "migration.post_write_validation")
        self.assertIn("写后校验未通过", result.failure_reason.message)
        self.assertIn("审计记录写入失败", result.failure_reason.message)
        self.assertIn("备份已保留", result.failure_reason.message)
        self.assertTrue(result.validation_issues)
        self.assertEqual(self.adapter.load()["schema_version"], "1.2")
        backups = self._backup_files()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), self.original_bytes)
        self.assertFalse(self.audit_path.exists())
        serialized = json.dumps(
            result.to_dict(), ensure_ascii=False, default=str
        )
        for sentinel in sentinels:
            self.assertNotIn(sentinel, serialized)
            self.assertNotIn(sentinel, result.failure_reason.message)
            for issue in result.validation_issues:
                self.assertNotIn(sentinel, issue.message)

    def test_backup_copy_restores_original_1_1_bytes_for_manual_rollback(self):
        result = self._execute()
        self.assertIs(result.status, ConfigurationMigrationResultStatus.SUCCEEDED)
        backups = self._backup_files()
        self.assertEqual(len(backups), 1)
        self.assertNotEqual(self.config_path.read_bytes(), self.original_bytes)

        self.config_path.write_bytes(backups[0].read_bytes())

        self.assertEqual(self.config_path.read_bytes(), self.original_bytes)
        restored = self.adapter.load()
        self.assertEqual(restored["schema_version"], "1.1")
        self.assertEqual(restored["test_plan"]["schema_version"], "1.1")
        self.assertEqual(restored["run_mapping"]["schema_version"], "1.1")
        self.assertIs(
            classify_configuration_version(restored).status,
            ConfigurationVersionStatus.UPGRADABLE,
        )
        re_preview = preview_configuration_migration(
            restored,
            source_kind="root",
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertIs(
            re_preview.outcome, ConfigurationMigrationOutcome.UPGRADE_AVAILABLE
        )
        self.assertEqual(re_preview.issues, ())

    def test_repeating_migration_on_current_1_2_aborts_without_new_backup_or_audit(self):
        first = self._execute()
        self.assertIs(first.status, ConfigurationMigrationResultStatus.SUCCEEDED)
        backups_before = self._backup_files()
        events_before = self._audit_events()
        upgraded_bytes = self.config_path.read_bytes()

        stale_port = _ScriptedConfigurationPort(self.adapter)
        second = self._execute(port=stale_port)
        self.assertIs(second.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            second.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertEqual(second.failure_reason.code, "migration.not_required")
        self.assertEqual(stale_port.save_calls, 0)
        self.assertEqual(self.config_path.read_bytes(), upgraded_bytes)
        self.assertEqual(self._backup_files(), backups_before)
        self.assertEqual(self._audit_events(), events_before)

        current_preview = preview_configuration_migration(
            self.adapter.load(), source_kind="root"
        )
        self.assertIs(
            current_preview.outcome, ConfigurationMigrationOutcome.NOT_REQUIRED
        )
        fresh_port = _ScriptedConfigurationPort(self.adapter)
        third = self._execute(current_preview, port=fresh_port)
        self.assertIs(third.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            third.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertEqual(fresh_port.save_calls, 0)
        self.assertEqual(self.config_path.read_bytes(), upgraded_bytes)
        self.assertEqual(self._backup_files(), backups_before)
        self.assertEqual(self._audit_events(), events_before)


class NamedSnapshotMigrationExecutionTests(unittest.TestCase):
    """S3.5：命名快照 1.1→1.2 原地升级、归档副本与失败阶段/恢复语义。"""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.root = self.directory / "configurations"
        self.audit_path = self.directory / "configuration_migration_log.json"
        self.repository = FileConfigurationSnapshotRepository(self.root)
        self.audit_log = FileConfigurationMigrationAuditLog(self.audit_path)
        self.original_document = _load_fixture("config_one_supply.json")
        self.snapshot = self.repository.save(
            "现场配置",
            self.original_document,
            rack_slots={"DP8B1519": 4},
            now=datetime(2026, 11, 14, 9, 5, tzinfo=timezone.utc),
        )
        self.original_bytes = self.snapshot.configuration_path.read_bytes()
        self.original_metadata_bytes = self.snapshot.metadata_path.read_bytes()
        self.preview = preview_configuration_migration(
            self.original_document,
            source_kind="snapshot",
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertIs(
            self.preview.outcome, ConfigurationMigrationOutcome.UPGRADE_AVAILABLE
        )

    def _execute(self, preview=None, *, snapshot=None, **overrides):
        options = {
            "snapshot_repository": self.repository,
            "snapshot": self.snapshot if snapshot is None else snapshot,
            "audit_port": self.audit_log,
            "confirmed": True,
            "confirm_power_reference": True,
            "driver_max_input_power": 12.5,
        }
        options.update(overrides)
        return execute_named_snapshot_configuration_migration(
            self.preview if preview is None else preview, **options
        )

    def _archive_directories(self):
        archive_root = self.root / ".archive"
        if not archive_root.exists():
            return []
        return sorted(path for path in archive_root.iterdir() if path.is_dir())

    def _audit_events(self):
        if not self.audit_path.exists():
            return []
        return json.loads(self.audit_path.read_text(encoding="utf-8"))["events"]

    def _assert_untouched_without_archive_or_audit(self):
        self.assertEqual(
            self.snapshot.configuration_path.read_bytes(), self.original_bytes
        )
        self.assertEqual(
            self.snapshot.metadata_path.read_bytes(),
            self.original_metadata_bytes,
        )
        self.assertEqual(self._archive_directories(), [])
        self.assertFalse(self.audit_path.exists())

    def test_explicit_confirmation_upgrades_in_place_with_archive_and_audit(self):
        with patch.object(
            ConfigurationAuthoringService,
            "author_document",
            side_effect=AssertionError("snapshot execution must not use author_document"),
        ) as author_sentinel:
            result = self._execute()

        self.assertFalse(author_sentinel.called)
        self.assertIs(result.status, ConfigurationMigrationResultStatus.SUCCEEDED)
        self.assertIs(result.failure_stage, ConfigurationMigrationFailureStage.NONE)
        self.assertIsNone(result.failure_reason)
        self.assertEqual(result.validation_issues, ())

        written = self.repository.load(self.snapshot.configuration_path)
        self.assertEqual(written["schema_version"], "1.2")
        self.assertEqual(written["test_plan"]["schema_version"], "1.2")
        self.assertEqual(written["run_mapping"]["schema_version"], "1.2")
        expected_diff = (
            VERSION_PATHS
            | SHAPE_PATHS
            | _missing_power_paths(self.original_document)
            | _missing_driver_paths(self.original_document)
        )
        self.assertEqual(_diff_paths(self.original_document, written), expected_diff)

        metadata = json.loads(
            self.snapshot.metadata_path.read_text(encoding="utf-8")
        )
        self.assertEqual(metadata["display_name"], "现场配置")
        self.assertEqual(metadata["rack_slots"], {"DP8B1519": 4})
        listed = self.repository.list()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].directory, self.snapshot.directory)
        self.assertEqual(listed[0].configuration_path, self.snapshot.configuration_path)
        self.assertEqual(listed[0].rack_slots, {"DP8B1519": 4})

        archived = self._archive_directories()
        self.assertEqual(len(archived), 1)
        self.assertRegex(archived[0].name, r"^现场配置_\d{8}T\d{6}Z$")
        self.assertNotIn(":", archived[0].name)
        self.assertEqual(
            (archived[0] / "现场配置.json").read_bytes(), self.original_bytes
        )
        self.assertEqual(
            (archived[0] / "metadata.json").read_bytes(),
            self.original_metadata_bytes,
        )
        with self.assertRaises(ValueError):
            self.repository.load(archived[0] / "现场配置.json")

        self.assertEqual(validate_test_plan(written["test_plan"]).errors, [])
        configuration = RunConfiguration(
            TestPlan.from_dict(written["test_plan"]),
            RunResourceMapping.from_dict(written["run_mapping"]),
        )
        self.assertEqual(
            validate_run_configuration(
                configuration, require_runnable=False
            ).errors,
            [],
        )
        self.assertEqual(validate_power_plan(written).errors, [])
        self.assertEqual(validate_hardware_connections(written).errors, [])

        events = self._audit_events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["schema"], "auto_test.configuration_migration_audit/1")
        self.assertEqual(event["source"], "named_snapshot")
        self.assertEqual(event["target"], "现场配置")
        self.assertEqual(event["source_version"], "1.1")
        self.assertEqual(event["target_version"], "1.2")
        self.assertEqual(
            event["confirmation"],
            {"power_reference": "confirmed", "max_input_power": 12.5},
        )
        self.assertEqual(
            event["archive_reference"], f".archive/{archived[0].name}"
        )
        self.assertIsNone(event["backup_reference"])
        self.assertEqual(
            event["result"],
            {
                "status": "succeeded",
                "failure_stage": "none",
                "failure_reason": None,
            },
        )

    def test_unconfirmed_or_unfinished_confirmation_aborts_before_write(self):
        for overrides in (
            {"confirmed": False},
            {"confirm_power_reference": False},
            {"driver_max_input_power": None},
        ):
            with self.subTest(overrides=overrides):
                with patch.object(
                    self.repository, "save", wraps=self.repository.save
                ) as save_spy:
                    result = self._execute(**overrides)
                self.assertIs(
                    result.status, ConfigurationMigrationResultStatus.ABORTED
                )
                self.assertIs(
                    result.failure_stage,
                    ConfigurationMigrationFailureStage.PRE_WRITE,
                )
                self.assertFalse(save_spy.called)
                self._assert_untouched_without_archive_or_audit()

    def test_root_source_preview_is_rejected_for_named_snapshot_execution(self):
        root_preview = preview_configuration_migration(
            self.original_document,
            source_kind="root",
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        with patch.object(
            self.repository, "save", wraps=self.repository.save
        ) as save_spy:
            result = self._execute(root_preview)
        self.assertIs(result.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertEqual(result.failure_reason.code, "migration.source_kind")
        self.assertFalse(save_spy.called)
        self._assert_untouched_without_archive_or_audit()

    def test_candidate_validation_failure_aborts_without_archive_write_or_audit(self):
        invalid = copy.deepcopy(self.original_document)
        invalid["test_plan"]["compression_point"] = {"type": "bad"}
        invalid_bytes = json.dumps(invalid, indent=4, ensure_ascii=False).encode(
            "utf-8"
        )
        self.snapshot.configuration_path.write_bytes(invalid_bytes)
        preview = preview_configuration_migration(
            invalid,
            source_kind="snapshot",
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        self.assertIs(
            preview.outcome, ConfigurationMigrationOutcome.UPGRADE_AVAILABLE
        )
        self.assertTrue(preview.issues)

        with patch.object(
            self.repository, "save", wraps=self.repository.save
        ) as save_spy:
            result = self._execute(preview)
        self.assertIs(result.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertEqual(result.failure_reason.code, "migration.candidate_invalid")
        self.assertTrue(result.validation_issues)
        self.assertFalse(save_spy.called)
        self.assertEqual(
            self.snapshot.configuration_path.read_bytes(), invalid_bytes
        )
        self.assertEqual(self._archive_directories(), [])
        self.assertFalse(self.audit_path.exists())

    def test_template_snapshot_is_rejected_without_archive_write_or_audit(self):
        template_directory = self.directory / "template_root"
        template_path = self.directory / "config.mock.json"
        template_path.write_text(
            json.dumps(self.original_document, indent=4, ensure_ascii=False),
            encoding="utf-8",
        )
        template_bytes = template_path.read_bytes()
        template_repository = FileConfigurationSnapshotRepository(
            template_directory, bundled_mock_config=template_path
        )
        template_snapshot = template_repository.list()[0]
        self.assertTrue(template_snapshot.is_template)
        self.assertIsNone(template_snapshot.metadata_path)
        template_preview = preview_configuration_migration(
            self.original_document,
            source_kind="snapshot",
            confirm_power_reference=True,
            driver_max_input_power=12.5,
        )
        with patch.object(
            template_repository, "save", wraps=template_repository.save
        ) as save_spy:
            result = execute_named_snapshot_configuration_migration(
                template_preview,
                snapshot_repository=template_repository,
                snapshot=template_snapshot,
                audit_port=self.audit_log,
                confirmed=True,
                confirm_power_reference=True,
                driver_max_input_power=12.5,
            )
        self.assertIs(result.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertEqual(result.failure_reason.code, "migration.template_snapshot")
        self.assertFalse(save_spy.called)
        self.assertEqual(template_path.read_bytes(), template_bytes)
        self.assertFalse((template_directory / ".archive").exists())
        self.assertFalse(self.audit_path.exists())

        metadata_missing = ConfigurationSnapshot(
            display_name=self.snapshot.display_name,
            directory=self.snapshot.directory,
            configuration_path=self.snapshot.configuration_path,
            metadata_path=None,
            saved_at=self.snapshot.saved_at,
            rack_slots=self.snapshot.rack_slots,
            is_template=False,
        )
        with patch.object(
            self.repository, "save", wraps=self.repository.save
        ) as save_spy:
            result = self._execute(snapshot=metadata_missing)
        self.assertIs(result.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertEqual(result.failure_reason.code, "migration.template_snapshot")
        self.assertFalse(save_spy.called)
        self._assert_untouched_without_archive_or_audit()

    def test_source_changed_after_preview_aborts_without_archive_or_write(self):
        changed = copy.deepcopy(self.original_document)
        changed["test_plan"]["plan_id"] = "changed-after-preview"
        self.repository.save(
            "现场配置",
            changed,
            rack_slots={"DP8B1519": 4},
            now=datetime(2026, 11, 14, 9, 6, tzinfo=timezone.utc),
        )
        changed_bytes = self.snapshot.configuration_path.read_bytes()
        with patch.object(
            self.repository, "save", wraps=self.repository.save
        ) as save_spy:
            result = self._execute()
        self.assertIs(result.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertEqual(result.failure_reason.code, "migration.source_changed")
        self.assertFalse(save_spy.called)
        self.assertEqual(self.snapshot.configuration_path.read_bytes(), changed_bytes)
        self.assertEqual(self._archive_directories(), [])
        self.assertFalse(self.audit_path.exists())

    def test_second_load_mismatch_before_save_aborts_without_archive_or_write(self):
        changed = copy.deepcopy(self.original_document)
        changed["run_mapping"]["notes"] = "changed-between-loads"
        real_load = self.repository.load
        calls = {"count": 0}

        def scripted_load(path):
            calls["count"] += 1
            if calls["count"] == 2:
                return changed
            return real_load(path)

        with patch.object(
            self.repository, "load", side_effect=scripted_load
        ), patch.object(
            self.repository, "save", wraps=self.repository.save
        ) as save_spy:
            result = self._execute()

        self.assertIs(result.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertEqual(result.failure_reason.code, "migration.source_changed")
        self.assertEqual(calls["count"], 2)
        self.assertFalse(save_spy.called)
        self._assert_untouched_without_archive_or_audit()

    def test_archive_failure_aborts_with_archive_stage_and_keeps_old_snapshot(self):
        sentinels = (
            "TOPSECRET_CREDENTIAL_9f3a",
            "C:/Users/sentinel/private.json",
        )
        with patch(
            "infrastructure.persistence.configuration_snapshot_repository.shutil.copy2",
            side_effect=PermissionError(
                "archive TOPSECRET_CREDENTIAL_9f3a at "
                "C:/Users/sentinel/private.json"
            ),
        ):
            result = self._execute()

        self.assertIs(result.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.ARCHIVE
        )
        self.assertEqual(result.failure_reason.code, "migration.archive_failed")
        for sentinel in sentinels:
            self.assertNotIn(sentinel, result.failure_reason.message)
        self.assertEqual(
            self.repository.load(self.snapshot.configuration_path)["schema_version"],
            "1.1",
        )
        self._assert_untouched_without_archive_or_audit()

    def test_commit_replace_failure_reports_failed_write_with_old_snapshot_restored(self):
        from infrastructure.persistence import configuration_snapshot_repository as repo_module

        real_replace = repo_module.os.replace
        staging_prefix = f".{self.snapshot.directory.name}.staging-"

        def fail_commit(source, destination):
            if (
                Path(source).name.startswith(staging_prefix)
                and Path(destination) == self.snapshot.directory
            ):
                raise OSError(
                    "commit TOPSECRET_CREDENTIAL_9f3a at "
                    "C:/Users/sentinel/private.json"
                )
            return real_replace(source, destination)

        with patch.object(repo_module.os, "replace", side_effect=fail_commit):
            result = self._execute()

        self.assertIs(result.status, ConfigurationMigrationResultStatus.FAILED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.WRITE
        )
        self.assertEqual(result.failure_reason.code, "migration.write_failed")
        self.assertNotIn("TOPSECRET_CREDENTIAL_9f3a", result.failure_reason.message)
        self.assertNotIn("sentinel", result.failure_reason.message)
        self.assertEqual(
            self.snapshot.configuration_path.read_bytes(), self.original_bytes
        )
        self.assertEqual(
            self.repository.load(self.snapshot.configuration_path)["schema_version"],
            "1.1",
        )
        archived = self._archive_directories()
        self.assertEqual(len(archived), 1)
        self.assertEqual(
            (archived[0] / "现场配置.json").read_bytes(), self.original_bytes
        )
        self.assertFalse(self.audit_path.exists())

    def test_audit_failure_reports_partial_success_audit_without_rollback(self):
        with patch(
            "infrastructure.persistence.configuration_migration_log.write_json_atomic",
            side_effect=OSError(
                "audit TOPSECRET_CREDENTIAL_9f3a at "
                "C:/Users/sentinel/private.json"
            ),
        ):
            result = self._execute()

        self.assertIs(
            result.status, ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
        )
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.AUDIT
        )
        self.assertEqual(result.failure_reason.code, "migration.audit_failed")
        self.assertIn("审计记录写入失败", result.failure_reason.message)
        self.assertIn("归档已保留", result.failure_reason.message)
        self.assertNotIn("TOPSECRET_CREDENTIAL_9f3a", result.failure_reason.message)
        self.assertNotIn("sentinel", result.failure_reason.message)
        self.assertEqual(
            self.repository.load(self.snapshot.configuration_path)["schema_version"],
            "1.2",
        )
        self.assertEqual(len(self._archive_directories()), 1)
        self.assertFalse(self.audit_path.exists())

    def test_post_write_validation_failure_reports_partial_success_with_issues(self):
        invalid_written = thaw_value(self.preview.candidate_document)
        invalid_written["test_plan"]["driver_mode"].pop("max_input_power", None)
        invalid_written["driver_mode"].pop("max_input_power", None)
        real_load = self.repository.load
        calls = {"count": 0}

        def scripted_load(path):
            calls["count"] += 1
            if calls["count"] == 3:
                return invalid_written
            return real_load(path)

        with patch.object(self.repository, "load", side_effect=scripted_load):
            result = self._execute()

        self.assertIs(
            result.status, ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
        )
        self.assertIs(
            result.failure_stage,
            ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION,
        )
        self.assertIsNot(
            result.failure_stage, ConfigurationMigrationFailureStage.AUDIT
        )
        self.assertEqual(result.failure_reason.code, "migration.post_write_validation")
        self.assertTrue(result.validation_issues)
        self.assertEqual(
            self.repository.load(self.snapshot.configuration_path)["schema_version"],
            "1.2",
        )
        self.assertEqual(len(self._archive_directories()), 1)
        events = self._audit_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["result"]["status"], "partial_success")
        self.assertEqual(
            events[0]["result"]["failure_stage"], "post_write_validation"
        )
        self.assertTrue(events[0]["result"].get("validation_issues"))

    def test_post_write_validation_and_audit_failure_preserves_validation_stage(self):
        sentinels = (
            "TOPSECRET_CREDENTIAL_9f3a",
            "C:/Users/sentinel/private.json",
        )
        real_validate_test_plan = validate_test_plan
        calls = {"count": 0}

        def flaky_validate_test_plan(plan):
            calls["count"] += 1
            if calls["count"] >= 2:
                raise ValueError(
                    "validation TOPSECRET_CREDENTIAL_9f3a at "
                    "C:/Users/sentinel/private.json"
                )
            return real_validate_test_plan(plan)

        with patch(
            "application.configuration_migration.validate_test_plan",
            side_effect=flaky_validate_test_plan,
        ), patch(
            "infrastructure.persistence.configuration_migration_log.write_json_atomic",
            side_effect=OSError(
                "audit TOPSECRET_CREDENTIAL_9f3a at "
                "C:/Users/sentinel/private.json"
            ),
        ):
            result = self._execute()

        self.assertIs(
            result.status, ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
        )
        self.assertIs(
            result.failure_stage,
            ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION,
        )
        self.assertIsNot(
            result.failure_stage, ConfigurationMigrationFailureStage.AUDIT
        )
        self.assertEqual(result.failure_reason.code, "migration.post_write_validation")
        self.assertIn("写后校验未通过", result.failure_reason.message)
        self.assertIn("审计记录写入失败", result.failure_reason.message)
        self.assertIn("归档已保留", result.failure_reason.message)
        self.assertTrue(result.validation_issues)
        self.assertEqual(
            self.repository.load(self.snapshot.configuration_path)["schema_version"],
            "1.2",
        )
        self.assertEqual(len(self._archive_directories()), 1)
        self.assertFalse(self.audit_path.exists())
        serialized = json.dumps(result.to_dict(), ensure_ascii=False, default=str)
        for sentinel in sentinels:
            self.assertNotIn(sentinel, serialized)
            self.assertNotIn(sentinel, result.failure_reason.message)
            for issue in result.validation_issues:
                self.assertNotIn(sentinel, issue.message)

    def test_audit_event_uses_safe_validation_issues_without_exception_text(self):
        sentinels = (
            "TOPSECRET_CREDENTIAL_9f3a",
            "C:/Users/sentinel/private.json",
        )
        real_validate_test_plan = validate_test_plan
        calls = {"count": 0}

        def flaky_validate_test_plan(plan):
            calls["count"] += 1
            if calls["count"] >= 2:
                raise ValueError(
                    "credential=TOPSECRET_CREDENTIAL_9f3a at "
                    "C:/Users/sentinel/private.json"
                )
            return real_validate_test_plan(plan)

        with patch(
            "application.configuration_migration.validate_test_plan",
            side_effect=flaky_validate_test_plan,
        ):
            result = self._execute()

        self.assertIs(
            result.status, ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
        )
        self.assertIs(
            result.failure_stage,
            ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION,
        )
        self.assertTrue(result.validation_issues)
        persisted = self.audit_path.read_text(encoding="utf-8")
        for sentinel in sentinels:
            self.assertNotIn(sentinel, persisted)
            self.assertNotIn(sentinel, result.failure_reason.message)
            for issue in result.validation_issues:
                self.assertNotIn(sentinel, issue.message)

    def test_same_second_archive_collision_does_not_overwrite_existing_archive(self):
        archive_root = self.root / ".archive"
        existing_archive = archive_root / "现场配置_20261114T090500Z"
        existing_archive.mkdir(parents=True)
        sentinel = existing_archive / "existing.json"
        sentinel.write_text("上一代归档", encoding="utf-8")
        fixed_moment = datetime(2026, 11, 14, 9, 5, tzinfo=timezone.utc)

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_moment if tz is not None else fixed_moment.replace(tzinfo=None)

        with patch(
            "application.configuration_migration.datetime", _FixedDatetime
        ):
            result = self._execute()

        self.assertIs(result.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            result.failure_stage, ConfigurationMigrationFailureStage.ARCHIVE
        )
        self.assertEqual(result.failure_reason.code, "migration.archive_failed")
        self.assertEqual(self._archive_directories(), [existing_archive])
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "上一代归档")
        self.assertEqual(
            self.snapshot.configuration_path.read_bytes(), self.original_bytes
        )
        self.assertEqual(
            self.repository.load(self.snapshot.configuration_path)["schema_version"],
            "1.1",
        )
        self.assertFalse(self.audit_path.exists())

    def test_repeating_migration_on_upgraded_snapshot_is_idempotent(self):
        first = self._execute()
        self.assertIs(first.status, ConfigurationMigrationResultStatus.SUCCEEDED)
        archived_before = self._archive_directories()
        events_before = self._audit_events()
        upgraded_bytes = self.snapshot.configuration_path.read_bytes()

        with patch.object(
            self.repository, "save", wraps=self.repository.save
        ) as save_spy:
            second = self._execute()
        self.assertIs(second.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            second.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertEqual(second.failure_reason.code, "migration.not_required")
        self.assertFalse(save_spy.called)
        self.assertEqual(self.snapshot.configuration_path.read_bytes(), upgraded_bytes)
        self.assertEqual(self._archive_directories(), archived_before)
        self.assertEqual(self._audit_events(), events_before)

        current_preview = preview_configuration_migration(
            self.repository.load(self.snapshot.configuration_path),
            source_kind="snapshot",
        )
        self.assertIs(
            current_preview.outcome, ConfigurationMigrationOutcome.NOT_REQUIRED
        )
        with patch.object(
            self.repository, "save", wraps=self.repository.save
        ) as save_spy:
            third = self._execute(current_preview)
        self.assertIs(third.status, ConfigurationMigrationResultStatus.ABORTED)
        self.assertIs(
            third.failure_stage, ConfigurationMigrationFailureStage.PRE_WRITE
        )
        self.assertFalse(save_spy.called)
        self.assertEqual(self._archive_directories(), archived_before)
        self.assertEqual(self._audit_events(), events_before)


if __name__ == "__main__":
    unittest.main()
