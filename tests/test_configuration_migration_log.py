"""PG-06 S3.3：迁移审计契约与独立 JSON 追加适配器。

覆盖不可变审计事件/结果/确认摘要、UTC 时间与逻辑标识校验、连续事件追加顺序、
既有顶层字段保留、4 空格缩进与非 ASCII 原样、坏文件 fail-closed、写入失败旧
字节不变，以及不复用运行操作日志。所有落盘都在临时目录完成。
"""

from __future__ import annotations

import ast
import json
import math
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

from application.dto.configuration_migration import (
    CONFIGURATION_MIGRATION_AUDIT_SCHEMA,
    ConfigurationMigrationAuditEvent,
    ConfigurationMigrationAuditSource,
    ConfigurationMigrationConfirmationSummary,
    ConfigurationMigrationFailureReason,
    ConfigurationMigrationFailureStage,
    ConfigurationMigrationResult,
    ConfigurationMigrationResultStatus,
    ConfigurationMigrationSourceKind,
)
from application.ports.configuration_migration import (
    ConfigurationMigrationAuditPort,
)
from infrastructure.persistence.configuration_migration_log import (
    FileConfigurationMigrationAuditLog,
)


ROOT = Path(__file__).resolve().parents[1]
ADAPTER_SOURCE = (
    ROOT / "infrastructure" / "persistence" / "configuration_migration_log.py"
)
TIMESTAMP = "2026-12-20T01:23:45Z"


def _succeeded_result() -> ConfigurationMigrationResult:
    return ConfigurationMigrationResult(
        status=ConfigurationMigrationResultStatus.SUCCEEDED
    )


def _confirmation(
    max_input_power=12.5,
    power_reference="confirmed",
) -> ConfigurationMigrationConfirmationSummary:
    return ConfigurationMigrationConfirmationSummary(
        power_reference=power_reference,
        max_input_power=max_input_power,
    )


def _event(
    *,
    created_at: str = TIMESTAMP,
    source=ConfigurationMigrationAuditSource.ROOT_CONFIG,
    target: str = "config.json",
    source_version: str = "1.1",
    target_version: str = "1.2",
    backup_reference: str | None = (
        "config_backups/config.json.1.1.20261220T012345Z.json"
    ),
    archive_reference: str | None = None,
    confirmation=None,
    result=None,
) -> ConfigurationMigrationAuditEvent:
    return ConfigurationMigrationAuditEvent(
        created_at=created_at,
        source=source,
        target=target,
        source_version=source_version,
        target_version=target_version,
        backup_reference=backup_reference,
        archive_reference=archive_reference,
        confirmation=confirmation or _confirmation(),
        result=result or _succeeded_result(),
    )


class ConfigurationMigrationAuditContractTests(unittest.TestCase):
    def test_preview_source_kind_is_separate_from_audit_source(self):
        self.assertEqual(ConfigurationMigrationSourceKind.ROOT.value, "root")
        self.assertEqual(ConfigurationMigrationSourceKind.SNAPSHOT.value, "snapshot")
        self.assertEqual(
            {item.value for item in ConfigurationMigrationAuditSource},
            {"root_config", "named_snapshot"},
        )

    def test_result_defaults_and_enum_members(self):
        result = ConfigurationMigrationResult(status="succeeded")
        self.assertIs(result.status, ConfigurationMigrationResultStatus.SUCCEEDED)
        self.assertIs(result.failure_stage, ConfigurationMigrationFailureStage.NONE)
        self.assertIsNone(result.failure_reason)
        self.assertEqual(
            {item.value for item in ConfigurationMigrationResultStatus},
            {"succeeded", "partial_success", "aborted", "failed"},
        )
        self.assertEqual(
            {item.value for item in ConfigurationMigrationFailureStage},
            {
                "none",
                "pre_write",
                "backup",
                "archive",
                "write",
                "post_write_validation",
                "audit",
            },
        )
        self.assertEqual(
            ConfigurationMigrationResult(status="succeeded").to_dict(),
            {
                "status": "succeeded",
                "failure_stage": "none",
                "failure_reason": None,
            },
        )

    def test_partial_success_requires_non_none_failure_stage(self):
        with self.assertRaisesRegex(ValueError, "partial_success"):
            ConfigurationMigrationResult(
                status=ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
            )
        for stage in (
            ConfigurationMigrationFailureStage.AUDIT,
            ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION,
        ):
            with self.subTest(stage=stage):
                result = ConfigurationMigrationResult(
                    status=ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
                    failure_stage=stage,
                )
                self.assertIs(result.failure_stage, stage)
                self.assertEqual(result.to_dict()["failure_stage"], stage.value)
        archive = ConfigurationMigrationResult(
            status=ConfigurationMigrationResultStatus.FAILED,
            failure_stage=ConfigurationMigrationFailureStage.ARCHIVE,
            failure_reason=ConfigurationMigrationFailureReason(
                code="migration.archive_failed",
                message="归档失败",
            ),
        )
        self.assertEqual(archive.to_dict()["failure_stage"], "archive")

    def test_failure_reason_is_structured_immutable_and_strict(self):
        reason = ConfigurationMigrationFailureReason(
            code="migration.audit_failed",
            message="审计日志写入失败",
        )
        with self.assertRaises(FrozenInstanceError):
            reason.code = "changed"
        self.assertEqual(
            reason.to_dict(),
            {"code": "migration.audit_failed", "message": "审计日志写入失败"},
        )
        self.assertEqual(
            ConfigurationMigrationFailureReason.from_dict(reason.to_dict()),
            reason,
        )
        for bad in (
            {"code": "", "message": "x"},
            {"code": "x", "message": " "},
            {"code": "x", "message": "y", "extra": "secret"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ConfigurationMigrationFailureReason.from_dict(bad)

    def test_confirmation_summary_is_limited_to_two_safe_fields(self):
        numeric = _confirmation(max_input_power=12, power_reference="confirmed")
        self.assertEqual(numeric.max_input_power, 12)
        self.assertIs(type(numeric.max_input_power), int)
        self.assertEqual(
            numeric.to_dict(),
            {"power_reference": "confirmed", "max_input_power": 12},
        )
        for exact_large in (9007199254740993, 10**400):
            with self.subTest(exact_large=exact_large):
                exact_summary = _confirmation(max_input_power=exact_large)
                self.assertEqual(exact_summary.max_input_power, exact_large)
                self.assertIs(type(exact_summary.max_input_power), int)
                self.assertEqual(
                    exact_summary.to_dict()["max_input_power"], exact_large
                )
                restored_exact = (
                    ConfigurationMigrationConfirmationSummary.from_dict(
                        exact_summary.to_dict()
                    )
                )
                self.assertEqual(restored_exact.max_input_power, exact_large)
                self.assertIs(type(restored_exact.max_input_power), int)
        for state in ("present", "confirmed"):
            with self.subTest(power_reference=state):
                summary = ConfigurationMigrationConfirmationSummary(
                    power_reference=state,
                    max_input_power=12.5,
                )
                self.assertEqual(summary.power_reference, state)
                self.assertEqual(summary.max_input_power, 12.5)
        for bad_power in (
            math.nan,
            math.inf,
            -math.inf,
            True,
            False,
            None,
            "present",
            "confirmed",
            "12.5",
            "arbitrary",
        ):
            with self.subTest(bad_power=bad_power):
                with self.assertRaises(ValueError):
                    _confirmation(max_input_power=bad_power)
        with self.assertRaises(ValueError):
            _confirmation(power_reference="provided")
        with self.assertRaises(ValueError):
            ConfigurationMigrationConfirmationSummary.from_dict(
                {
                    "power_reference": "confirmed",
                    "max_input_power": 12.5,
                    "password": "not-allowed",
                }
            )
        with self.assertRaises(ValueError):
            ConfigurationMigrationConfirmationSummary.from_dict(
                {"power_reference": "confirmed"}
            )

    def test_event_and_nested_values_cannot_be_mutated_through_mappings(self):
        event = _event(
            confirmation=_confirmation(max_input_power=12.5),
            result=ConfigurationMigrationResult(
                status=ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
                failure_stage=ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION,
                failure_reason=ConfigurationMigrationFailureReason(
                    code="migration.post_write_validation",
                    message="写后校验未通过",
                ),
            ),
        )
        with self.assertRaises(FrozenInstanceError):
            event.target = "other.json"
        with self.assertRaises(FrozenInstanceError):
            event.result.status = ConfigurationMigrationResultStatus.FAILED
        with self.assertRaises(FrozenInstanceError):
            event.confirmation.max_input_power = 1.0

        serialized = event.to_dict()
        self.assertEqual(serialized["schema"], CONFIGURATION_MIGRATION_AUDIT_SCHEMA)
        self.assertEqual(serialized["result"]["status"], "partial_success")
        self.assertEqual(
            serialized["result"]["failure_stage"], "post_write_validation"
        )
        self.assertEqual(
            serialized["result"]["failure_reason"],
            {
                "code": "migration.post_write_validation",
                "message": "写后校验未通过",
            },
        )
        serialized["confirmation"]["power_reference"] = "tampered"
        serialized["result"]["failure_reason"]["code"] = "tampered"
        fresh = event.to_dict()
        self.assertEqual(fresh["confirmation"]["power_reference"], "confirmed")
        self.assertEqual(
            fresh["result"]["failure_reason"]["code"],
            "migration.post_write_validation",
        )

        raw = fresh
        restored = ConfigurationMigrationAuditEvent.from_dict(raw)
        raw["confirmation"]["max_input_power"] = 99.0
        raw["result"]["status"] = "failed"
        raw["target"] = "tampered.json"
        self.assertEqual(restored.target, "config.json")
        self.assertEqual(restored.confirmation.max_input_power, 12.5)
        self.assertEqual(restored.result.status.value, "partial_success")
        self.assertEqual(restored, event)

    def test_event_validates_utc_timestamp_and_logical_identifiers(self):
        normalized = _event(created_at="2026-12-20T01:23:45+00:00")
        self.assertEqual(normalized.created_at, "2026-12-20T01:23:45Z")
        with_microseconds = _event(created_at="2026-12-20T01:23:45.123456Z")
        self.assertEqual(
            with_microseconds.created_at, "2026-12-20T01:23:45.123456Z"
        )
        for bad_time in (
            "",
            "2026-12-20 01:23:45",
            "2026-12-20T01:23:45",
            "2026-12-20T09:23:45+08:00",
            "not-a-time",
        ):
            with self.subTest(bad_time=bad_time):
                with self.assertRaises(ValueError):
                    _event(created_at=bad_time)
        for bad_target in (
            "",
            "C:\\Users\\operator\\config.json",
            "C:/Users/operator/config.json",
            "/tmp/config.json",
            "\\\\server\\share\\config.json",
            "nested/config.json",
            "..\\config.json",
            "user:secret",
        ):
            with self.subTest(bad_target=bad_target):
                with self.assertRaises(ValueError):
                    _event(target=bad_target)
        for bad_reference in (
            "C:\\backup\\old.json",
            "/var/backup/old.json",
            "\\\\server\\share\\old.json",
            "../old.json",
            "config_backups//old.json",
            "config_backups\\old.json",
            "config_backups/./old.json",
        ):
            with self.subTest(bad_reference=bad_reference):
                with self.assertRaises(ValueError):
                    _event(backup_reference=bad_reference)
        snapshot_event = _event(
            source=ConfigurationMigrationAuditSource.NAMED_SNAPSHOT,
            target="现场配置",
            backup_reference=None,
            archive_reference=".archive/现场配置_20261220T012345Z",
        )
        self.assertEqual(snapshot_event.source.value, "named_snapshot")
        self.assertEqual(
            snapshot_event.to_dict()["archive_reference"],
            ".archive/现场配置_20261220T012345Z",
        )
        with self.assertRaises(ValueError):
            _event(source="root")
        with self.assertRaises(ValueError):
            _event(source_version=" ")
        with self.assertRaises(ValueError):
            ConfigurationMigrationAuditEvent.from_dict(
                {**_event().to_dict(), "unexpected": "secret"}
            )
        with self.assertRaises(ValueError):
            ConfigurationMigrationAuditEvent.from_dict(
                {**_event().to_dict(), "schema": "auto_test.other/1"}
            )


class ConfigurationMigrationAuditLogTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "configuration_migration_log.json"
        self.log = FileConfigurationMigrationAuditLog(self.path)

    def test_consecutive_events_keep_order_and_complete_fields(self):
        root_event = _event(
            created_at="2026-12-20T01:23:45Z",
            source=ConfigurationMigrationAuditSource.ROOT_CONFIG,
            target="config.json",
            confirmation=_confirmation(max_input_power=12.5),
        )
        snapshot_event = _event(
            created_at="2026-12-20T01:24:00Z",
            source=ConfigurationMigrationAuditSource.NAMED_SNAPSHOT,
            target="现场配置",
            backup_reference=None,
            archive_reference=".archive/现场配置_20261220T012400Z",
            confirmation=_confirmation(
                max_input_power=7.5, power_reference="present"
            ),
        )
        partial_event = _event(
            created_at="2026-12-20T01:25:00Z",
            source=ConfigurationMigrationAuditSource.ROOT_CONFIG,
            target="config.json",
            result=ConfigurationMigrationResult(
                status=ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
                failure_stage=ConfigurationMigrationFailureStage.AUDIT,
                failure_reason=ConfigurationMigrationFailureReason(
                    code="migration.audit_failed",
                    message="审计写入失败",
                ),
            ),
        )
        self.assertIsInstance(self.log, ConfigurationMigrationAuditPort)
        self.assertFalse(self.path.exists())

        for event in (root_event, snapshot_event, partial_event):
            self.assertIsNone(self.log.record_event(event))

        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], CONFIGURATION_MIGRATION_AUDIT_SCHEMA)
        self.assertEqual(
            payload["events"],
            [
                root_event.to_dict(),
                snapshot_event.to_dict(),
                partial_event.to_dict(),
            ],
        )
        first = payload["events"][0]
        self.assertEqual(first["schema"], CONFIGURATION_MIGRATION_AUDIT_SCHEMA)
        self.assertEqual(first["created_at"], "2026-12-20T01:23:45Z")
        self.assertEqual(first["source"], "root_config")
        self.assertEqual(first["target"], "config.json")
        self.assertEqual(first["source_version"], "1.1")
        self.assertEqual(first["target_version"], "1.2")
        self.assertEqual(
            first["backup_reference"],
            "config_backups/config.json.1.1.20261220T012345Z.json",
        )
        self.assertIsNone(first["archive_reference"])
        self.assertEqual(
            first["confirmation"],
            {"power_reference": "confirmed", "max_input_power": 12.5},
        )
        self.assertEqual(
            first["result"],
            {
                "status": "succeeded",
                "failure_stage": "none",
                "failure_reason": None,
            },
        )
        second = payload["events"][1]
        self.assertEqual(second["source"], "named_snapshot")
        self.assertEqual(second["target"], "现场配置")
        self.assertEqual(
            second["archive_reference"], ".archive/现场配置_20261220T012400Z"
        )
        self.assertIsNone(second["backup_reference"])
        third = payload["events"][2]
        self.assertEqual(third["result"]["status"], "partial_success")
        self.assertEqual(third["result"]["failure_stage"], "audit")
        self.assertEqual(
            third["result"]["failure_reason"],
            {"code": "migration.audit_failed", "message": "审计写入失败"},
        )

    def test_existing_document_keeps_top_level_fields_and_prior_events(self):
        original_event = {"legacy": True, "说明": "旧事件"}
        self.path.write_text(
            json.dumps(
                {
                    "schema": CONFIGURATION_MIGRATION_AUDIT_SCHEMA,
                    "owner": "现场",
                    "events": [original_event],
                },
                indent=4,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        first = _event(target="config.json")
        second = _event(target="现场配置", source="named_snapshot", backup_reference=None)

        self.log.record_event(first)
        self.log.record_event(second)

        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["owner"], "现场")
        self.assertEqual(payload["schema"], CONFIGURATION_MIGRATION_AUDIT_SCHEMA)
        self.assertEqual(payload["events"][0], original_event)
        self.assertEqual(
            payload["events"][1:], [first.to_dict(), second.to_dict()]
        )

    def test_written_file_is_four_space_indented_with_non_ascii_verbatim(self):
        event = _event(
            target="现场配置",
            source="named_snapshot",
            backup_reference=None,
            archive_reference=".archive/现场配置_20261220T012345Z",
        )
        self.log.record_event(event)
        text = self.path.read_text(encoding="utf-8")
        payload = json.loads(text)
        self.assertEqual(
            text,
            json.dumps(payload, indent=4, ensure_ascii=False),
        )
        self.assertIn("现场配置", text)
        self.assertNotIn("\\u73b0", text)
        self.assertIn('\n    "events": [', text)
        self.assertIn('\n        {', text)

    def test_injected_write_failure_propagates_and_keeps_old_bytes(self):
        first = _event(target="config.json")
        self.log.record_event(first)
        old_bytes = self.path.read_bytes()

        with patch(
            "infrastructure.persistence.configuration_migration_log.write_json_atomic",
            side_effect=OSError("disk full"),
        ):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.log.record_event(_event(created_at="2026-12-20T01:30:00Z"))

        self.assertEqual(self.path.read_bytes(), old_bytes)
        self.assertEqual(
            json.loads(self.path.read_text(encoding="utf-8"))["events"],
            [first.to_dict()],
        )

        missing_path = self.directory / "new_log.json"
        missing_log = FileConfigurationMigrationAuditLog(missing_path)
        with patch(
            "infrastructure.persistence.configuration_migration_log.write_json_atomic",
            side_effect=OSError("disk full"),
        ):
            with self.assertRaises(OSError):
                missing_log.record_event(first)
        self.assertFalse(missing_path.exists())

    def test_corrupt_or_malformed_existing_document_fails_closed(self):
        cases = (
            ("broken json", b"{not json"),
            ("array document", json.dumps([]).encode("utf-8")),
            ("null document", b"null"),
            (
                "missing events",
                json.dumps({"schema": CONFIGURATION_MIGRATION_AUDIT_SCHEMA}).encode(
                    "utf-8"
                ),
            ),
            ("events not array", json.dumps({"events": {}}).encode("utf-8")),
            ("events null", json.dumps({"events": None}).encode("utf-8")),
        )
        for label, raw_bytes in cases:
            with self.subTest(case=label):
                self.path.write_bytes(raw_bytes)
                with self.assertRaises(ValueError):
                    self.log.record_event(_event())
                self.assertEqual(self.path.read_bytes(), raw_bytes)

    def test_read_failure_propagates_without_overwriting_existing_bytes(self):
        raw_bytes = b'{"events": []}'
        self.path.write_bytes(raw_bytes)
        with patch(
            "infrastructure.persistence.configuration_migration_log.read_json",
            side_effect=PermissionError("denied"),
        ):
            with self.assertRaisesRegex(PermissionError, "denied"):
                self.log.record_event(_event())
        self.assertEqual(self.path.read_bytes(), raw_bytes)

    def test_record_event_requires_immutable_event_dto(self):
        with self.assertRaises(TypeError):
            self.log.record_event(_event().to_dict())  # type: ignore[arg-type]
        self.assertFalse(self.path.exists())

    def test_adapter_source_does_not_use_operation_log_or_root_config_path(self):
        source = ADAPTER_SOURCE.read_text(encoding="utf-8-sig")
        self.assertNotIn("operation_log", source)
        self.assertNotIn("append_event", source)
        self.assertNotIn(".config_file", source)
        self.assertNotIn("CONFIG_FILE", source)
        tree = ast.parse(source)
        imported_modules = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.append(node.module)
        self.assertFalse(
            [
                module
                for module in imported_modules
                if "operation_log" in module
            ]
        )


if __name__ == "__main__":
    unittest.main()
