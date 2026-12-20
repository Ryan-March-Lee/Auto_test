"""PG-04 D3/D4：配置读取、共享草稿与持久化控制器的独立契约。"""

import ast
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

from application.configuration_authoring import (
    ConfigurationAuthoringService,
    classify_configuration_version,
)
from application.errors import ConfigurationError
from application.dto.configuration_migration import (
    ConfigurationMigrationFailureReason,
    ConfigurationMigrationFailureStage,
    ConfigurationMigrationIssue,
    ConfigurationMigrationOutcome,
    ConfigurationMigrationPreview,
    ConfigurationMigrationResult,
    ConfigurationMigrationResultStatus,
    ConfigurationMigrationSourceKind,
)
from presentation.qt.config_projection import ConfigBackfillError
from presentation.qt.configuration_editing import (
    ConfigurationEditingController,
    PowerConfigurationPagePort,
    TestConfigurationPagePort,
)


class _Signals:
    def connect(self, *_args, **_kwargs):
        return None


class _Page:
    device_selection_finished = _Signals()
    validation_failed = _Signals()
    form_changed = _Signals()
    fragment_changed = _Signals()
    input_changed = _Signals()
    configuration_loaded = _Signals()

    def __init__(self, *, valid=True, apply_error=None):
        self.config = {}
        self.valid = valid
        self.apply_error = apply_error
        self.bases = []
        self.applied = []
        self.read_only = []
        self.simulation = []
        self.build_calls = 0
        self.validate_calls = 0
        self.dirty = False

    def build_config(self, base=None):
        self.build_calls += 1
        self.bases.append(base)
        return {**dict(base or {}), self.name: self.value}

    def apply_config(self, config):
        self.applied.append(config)
        if self.apply_error is not None:
            raise self.apply_error
        self.config = dict(config)

    def capture_edit_state(self):
        return dict(self.config)

    def restore_edit_state(self, config):
        self.config = dict(config)

    def validate(self):
        self.validate_calls += 1
        return self.valid

    def set_run_status(self, _text):
        return None

    def driver_mode_requested(self):
        return False

    def set_read_only(self, reason):
        self.read_only.append(reason)

    def set_simulation_mode(self, enabled, reason):
        self.simulation.append((enabled, reason))

    def is_dirty(self):
        return self.dirty

    def mark_clean(self):
        self.dirty = False


def _saveable_config():
    return {
        "schema_version": "1.2",
        "test_frequencies": [2.4],
        "signal_source": {
            "power_scan_plans": [
                {"start_power": -10.0, "step": 1.0, "stop_power": 0.0}
            ]
        },
        "compression_point": {"type": "5dB"},
        "driver_mode": {"enabled": False},
        "attenuator": {"type": "30dB"},
        "dut_config": {"max_input_power": 30.0},
    }


def _upgradable_config():
    config = _saveable_config()
    config["schema_version"] = "1.1"
    return config


def _valid_template_validation(_template):
    return SimpleNamespace(issues=())


def _controller(
    *,
    repository=None,
    provider=None,
    snapshots=None,
    read_only=None,
    simulation=False,
    changed=None,
    persisted=None,
    loaded=None,
    template=None,
    classifier=None,
    template_validator=None,
    author=None,
    migration_preview=None,
    migration_execute_root=None,
    migration_execute_snapshot=None,
    migration_changed=None,
):
    return ConfigurationEditingController(
        repository if repository is not None else MagicMock(),
        configuration_provider=provider,
        configuration_template=template,
        configuration_snapshots=snapshots,
        configuration_author=author
        or (lambda config: {**config, "schema_version": "1.2"}),
        configuration_version_classifier=classifier or classify_configuration_version,
        configuration_template_validator=(
            template_validator or _valid_template_validation
        ),
        read_only_reason=read_only or (lambda: None),
        simulation_active=lambda: simulation,
        log=lambda _message: None,
        warn=lambda _title, _message: None,
        configuration_changed=changed,
        configuration_persisted=persisted,
        configuration_loaded=loaded,
        configuration_migration_preview=migration_preview,
        configuration_migration_execute_root=migration_execute_root,
        configuration_migration_execute_snapshot=migration_execute_snapshot,
        configuration_migration_changed=migration_changed,
    )


class _FileConfigurationPort:
    """临时磁盘配置端口替身：load/save 直接读写真实文件字节。"""

    def __init__(self, path):
        self.path = path
        self.saved = []

    def load(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def save(self, config):
        self.saved.append(config)
        self.path.write_text(
            json.dumps(config, ensure_ascii=False), encoding="utf-8"
        )


class ConfigurationEditingControllerTests(unittest.TestCase):
    def test_page_protocols_have_exactly_the_declared_capabilities(self):
        def public_methods(protocol):
            return {
                name
                for name, value in vars(protocol).items()
                if not name.startswith("_") and callable(value)
            }

        self.assertEqual(
            public_methods(TestConfigurationPagePort),
            {"validate", "build_config", "apply_config", "set_run_status", "driver_mode_requested"},
        )
        self.assertEqual(
            public_methods(PowerConfigurationPagePort),
            {"validate", "build_config", "apply_config"},
        )

    def test_both_pages_share_the_controller_draft_identity(self):
        controller = _controller()
        page = _Page()
        page.name, page.value = "test", 1
        power = _Page()
        power.name, power.value = "power", 2
        controller.bind_test_config_page(page)
        controller.bind_power_page(power)
        draft = {"kept": True}

        controller.config = draft
        updated = controller.update_configuration_from_ui()

        self.assertIs(controller.config, updated)
        self.assertIs(page.config, updated)
        self.assertIs(power.config, updated)
        self.assertIs(page.bases[-1], draft)
        self.assertIs(power.bases[-1]["test"], 1)
        self.assertEqual(updated, {"kept": True, "test": 1, "power": 2})

    def test_validation_merges_before_checking_both_pages(self):
        controller = _controller()
        page = _Page(valid=False)
        page.name, page.value = "test", 1
        power = _Page()
        power.name, power.value = "power", 2
        controller.bind_test_config_page(page)
        controller.bind_power_page(power)

        self.assertFalse(controller.validate_configuration())

        self.assertEqual(page.validate_calls, 1)
        self.assertEqual(power.validate_calls, 0)
        self.assertIs(page.config, controller.config)
        self.assertEqual(controller.config["power"], 2)

    def test_read_only_and_simulation_queries_never_read_page_values(self):
        controller = _controller(read_only=lambda: "1.0 只读", simulation=True)
        page = _Page()
        controller.bind_test_config_page(page)
        draft = {"schema_version": "1.0"}
        controller.config = draft

        self.assertIs(controller.update_configuration_from_ui(), draft)
        self.assertEqual(page.build_calls, 0)
        reason = controller.sync_page_read_only(controller.simulation_read_only_reason())
        self.assertEqual(reason, "1.0 只读")
        self.assertEqual(page.read_only, ["1.0 只读"])
        self.assertEqual(page.simulation[0][0], True)

    def test_mock_session_alone_keeps_the_loaded_document_unchanged(self):
        controller = _controller(simulation=True)
        page = _Page()
        controller.bind_test_config_page(page)
        draft = {"mock": True}
        controller.config = draft

        self.assertIs(controller.update_configuration_from_ui(), draft)
        self.assertEqual(page.build_calls, 0)

    def test_load_uses_repository_and_seeds_only_when_missing(self):
        repository = MagicMock()
        repository.load.return_value = {"schema_version": "1.2", "current": True}
        controller = _controller(repository=repository)

        loaded = controller.load_configuration()

        self.assertEqual(loaded, {"schema_version": "1.2", "current": True})
        self.assertIs(loaded, controller.config)
        repository.save.assert_not_called()
        self.assertEqual(controller.configuration_draft_origin, "disk")
        classification = controller.last_version_classification
        self.assertIsNotNone(classification)
        self.assertEqual(classification.status.value, "current")
        self.assertEqual(classification.code, "configuration.version.current")
        self.assertEqual(classification.path, "schema_version")
        self.assertEqual(classification.message, "配置版本 1.2（当前版本）")
        self.assertIsNone(controller.editing_read_only_reason())

        repository.load.side_effect = FileNotFoundError("missing")
        template = {"template": True}
        seeded = _controller(repository=repository, template=lambda: template)
        self.assertEqual(seeded.load_configuration(), template)
        self.assertTrue(seeded.seeded_configuration_from_template)
        repository.save.assert_called_once_with(template)
        self.assertEqual(seeded.configuration_draft_origin, "memory")
        self.assertIsNone(seeded.last_version_classification)

    def test_configuration_port_is_resolved_lazily(self):
        repository = MagicMock()
        repository.load.return_value = {"schema_version": "1.2", "current": True}
        source = MagicMock(return_value=repository)
        controller = _controller(provider=source)
        source.assert_not_called()

        self.assertEqual(
            controller.load_configuration(),
            {"schema_version": "1.2", "current": True},
        )
        source.assert_called_once_with()

    def test_configuration_provider_failure_uses_the_normal_load_warning(self):
        warnings = []
        controller = ConfigurationEditingController(
            configuration_provider=MagicMock(side_effect=RuntimeError("unavailable")),
            configuration_version_classifier=classify_configuration_version,
            configuration_template_validator=_valid_template_validation,
            read_only_reason=lambda: None,
            simulation_active=lambda: False,
            log=lambda _message: None,
            warn=lambda title, message: warnings.append((title, message)),
        )

        self.assertEqual(controller.load_configuration(), {})
        self.assertEqual(warnings, [("配置加载", "无法加载配置文件: unavailable")])
        self.assertEqual(controller.configuration_draft_origin, "memory")
        self.assertIsNone(controller.last_version_classification)
        self.assertIsNone(controller.editing_read_only_reason())

    def test_configuration_provider_missing_error_never_seeds_from_template(self):
        """提供器自身缺文件属于装配失败，不是配置仓储缺少当前配置。"""
        template = MagicMock(return_value={"template": True})
        warnings = []
        controller = ConfigurationEditingController(
            configuration_provider=MagicMock(side_effect=FileNotFoundError("port missing")),
            configuration_template=template,
            configuration_version_classifier=classify_configuration_version,
            configuration_template_validator=_valid_template_validation,
            read_only_reason=lambda: None,
            simulation_active=lambda: False,
            log=lambda _message: None,
            warn=lambda title, message: warnings.append((title, message)),
        )
        controller.config = {"stale": True}
        controller.seeded_configuration_from_template = True

        self.assertEqual(controller.load_configuration(), {})

        self.assertEqual(warnings, [("配置加载", "无法加载配置文件: port missing")])
        self.assertFalse(controller.seeded_configuration_from_template)
        template.assert_not_called()
        self.assertEqual(controller.configuration_draft_origin, "memory")
        self.assertIsNone(controller.last_version_classification)

    def test_load_failure_clears_stale_draft_without_using_template(self):
        repository = MagicMock()
        repository.load.side_effect = OSError("broken")
        template = MagicMock(return_value={"template": True})
        warnings = []
        controller = ConfigurationEditingController(
            repository,
            configuration_template=template,
            configuration_version_classifier=classify_configuration_version,
            configuration_template_validator=_valid_template_validation,
            read_only_reason=lambda: None,
            simulation_active=lambda: False,
            log=lambda _message: None,
            warn=lambda title, message: warnings.append((title, message)),
        )
        controller.config = {"stale": True}

        self.assertEqual(controller.load_configuration(), {})
        self.assertEqual(warnings, [("配置加载", "无法加载配置文件: broken")])
        template.assert_not_called()
        repository.save.assert_not_called()
        self.assertEqual(controller.configuration_draft_origin, "memory")
        self.assertIsNone(controller.last_version_classification)

    def test_backfill_is_atomic_and_keeps_previous_draft_on_failure(self):
        controller = _controller()
        page = _Page()
        page.config = {"old": True}
        power = _Page(apply_error=ConfigBackfillError("power failed"))
        power.config = {"old": True}
        controller.bind_test_config_page(page)
        controller.bind_power_page(power)
        controller.config = {"old": True}

        with self.assertRaises(ConfigBackfillError):
            controller.apply_draft({"new": True})

        self.assertEqual(page.config, {"old": True})
        self.assertEqual(power.config, {"old": True})
        self.assertEqual(controller.config, {"old": True})

    def test_committing_a_draft_keeps_both_pages_on_the_same_object(self):
        controller = _controller()
        page = _Page()
        power = _Page()
        controller.bind_test_config_page(page)
        controller.bind_power_page(power)
        draft = {"new": True}

        controller.commit_draft(draft)

        self.assertIs(controller.config, draft)
        self.assertIs(page.config, draft)
        self.assertIs(power.config, draft)

    def test_run_backfill_uses_an_isolated_deep_copy(self):
        controller = _controller()
        page = _Page()
        controller.bind_test_config_page(page)
        frozen = {"nested": {"values": [1.0]}}

        self.assertTrue(controller.apply_run_configuration(SimpleNamespace(hardware_config=frozen)))
        controller.config["nested"]["values"].append(2.0)

        self.assertEqual(frozen, {"nested": {"values": [1.0]}})
        self.assertEqual(controller.configuration_draft_origin, "memory")
        self.assertIsNone(controller.last_version_classification)

    def test_constructor_requires_a_callable_version_classifier(self):
        with self.assertRaises(TypeError):
            ConfigurationEditingController(
                MagicMock(),
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda _title, _message: None,
                configuration_template_validator=_valid_template_validation,
            )
        with self.assertRaises(TypeError):
            ConfigurationEditingController(
                MagicMock(),
                configuration_version_classifier=object(),
                configuration_template_validator=_valid_template_validation,
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda _title, _message: None,
            )

    def test_constructor_requires_a_callable_template_validator(self):
        with self.assertRaises(TypeError):
            ConfigurationEditingController(
                MagicMock(),
                configuration_version_classifier=classify_configuration_version,
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda _title, _message: None,
            )
        with self.assertRaises(TypeError):
            ConfigurationEditingController(
                MagicMock(),
                configuration_version_classifier=classify_configuration_version,
                configuration_template_validator=object(),
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda _title, _message: None,
            )

    def test_disk_root_configuration_without_schema_version_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            original = {"test_frequencies": [2.4]}
            raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
            path.write_bytes(raw)
            port = _FileConfigurationPort(path)
            warnings = []
            controller = ConfigurationEditingController(
                port,
                configuration_version_classifier=classify_configuration_version,
                configuration_template_validator=_valid_template_validation,
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda title, message: warnings.append((title, message)),
            )
            controller.config = {"stale": True}

            loaded = controller.load_configuration()

            self.assertEqual(loaded, {})
            self.assertEqual(controller.config, {})
            self.assertFalse(controller.seeded_configuration_from_template)
            self.assertEqual(
                warnings,
                [
                    (
                        "配置加载",
                        "配置缺少 schema_version，无法判定为旧文档，不能保存；"
                        "请按当前模板重新创建配置",
                    )
                ],
            )
            self.assertIsInstance(controller.last_load_error, ConfigurationError)
            self.assertIn("无法判定为旧文档", str(controller.last_load_error))
            self.assertEqual(controller.configuration_draft_origin, "disk")
            classification = controller.last_version_classification
            self.assertIsNotNone(classification)
            self.assertEqual(classification.status.value, "missing_new_draft")
            self.assertEqual(
                classification.code, "configuration.version.missing_new_draft"
            )
            self.assertEqual(classification.path, "schema_version")
            self.assertEqual(
                classification.message,
                "配置缺少 schema_version（新草稿）；保存时写入 1.2",
            )
            read_only_reason = controller.editing_read_only_reason()
            self.assertIn("无法判定为旧文档", str(read_only_reason))
            self.assertFalse(controller.save_configuration())
            self.assertIn("无法判定为旧文档", str(controller.last_save_error))
            self.assertEqual(port.saved, [])
            self.assertEqual(path.read_bytes(), raw)

    def test_disk_root_configuration_with_formal_section_uses_classification_message(self):
        repository = MagicMock()
        repository.load.return_value = {"test_plan": {}, "test_frequencies": [2.4]}
        warnings = []
        controller = ConfigurationEditingController(
            repository,
            configuration_version_classifier=classify_configuration_version,
            configuration_template_validator=_valid_template_validation,
            read_only_reason=lambda: None,
            simulation_active=lambda: False,
            log=lambda _message: None,
            warn=lambda title, message: warnings.append((title, message)),
        )

        self.assertEqual(controller.load_configuration(), {})

        classification = controller.last_version_classification
        self.assertIsNotNone(classification)
        self.assertEqual(
            classification.status.value, "missing_legacy_document"
        )
        self.assertEqual(
            classification.code, "configuration.version.missing_legacy_document"
        )
        self.assertEqual(controller.editing_read_only_reason(), classification.message)
        self.assertEqual(warnings, [("配置加载", classification.message)])
        self.assertFalse(controller.save_configuration())
        repository.save.assert_not_called()

    def test_run_configuration_backfill_resets_version_state_to_memory(self):
        repository = MagicMock()
        repository.load.return_value = {"test_frequencies": [2.4]}
        controller = _controller(repository=repository)
        page = _Page()
        controller.bind_test_config_page(page)
        self.assertEqual(controller.load_configuration(), {})
        self.assertEqual(controller.configuration_draft_origin, "disk")
        self.assertIsNotNone(controller.editing_read_only_reason())

        self.assertTrue(
            controller.apply_run_configuration(
                SimpleNamespace(hardware_config={"test_frequencies": [1.0]})
            )
        )

        self.assertEqual(controller.configuration_draft_origin, "memory")
        self.assertIsNone(controller.last_version_classification)
        self.assertIsNone(controller.editing_read_only_reason())

    def test_in_memory_versionless_draft_still_saves_as_current_version(self):
        repository = MagicMock()
        controller = _controller(repository=repository)
        controller.config = {"test_frequencies": [2.4]}

        self.assertEqual(controller.configuration_draft_origin, "memory")
        self.assertIsNone(controller.last_version_classification)
        self.assertIsNone(controller.editing_read_only_reason())
        self.assertTrue(controller.save_configuration())

        repository.save.assert_called_once()
        written = repository.save.call_args[0][0]
        self.assertEqual(written["schema_version"], "1.2")
        self.assertIsNone(controller.last_save_error)

    def test_save_configuration_authors_the_document_and_notifies_the_session(self):
        repository = MagicMock()
        persisted = MagicMock()
        controller = _controller(repository=repository, persisted=persisted)
        controller.config = _saveable_config()

        self.assertTrue(controller.save_configuration())

        repository.save.assert_called_once_with(controller.config)
        persisted.assert_called_once_with()
        self.assertIsNone(controller.last_save_error)
        self.assertEqual(controller.config["schema_version"], "1.2")

    def test_save_reports_the_write_as_success_when_page_sync_fails(self):
        repository = MagicMock()
        persisted = MagicMock()

        def broken_page_query():
            raise RuntimeError("页面不可用")

        controller = _controller(
            repository=repository, persisted=persisted, read_only=broken_page_query
        )
        controller.config = _saveable_config()

        self.assertTrue(controller.save_configuration())

        repository.save.assert_called_once()
        persisted.assert_called_once_with()
        self.assertIsNone(controller.last_save_error)

    def test_named_load_notifies_identity_when_page_refresh_fails(self):
        snapshots = MagicMock()
        snapshots.load.return_value = _saveable_config()
        loaded = MagicMock()
        persisted = MagicMock()
        controller = _controller(
            snapshots=snapshots, loaded=loaded, persisted=persisted
        )
        page = _Page()
        page.set_read_only = Mock(side_effect=RuntimeError("页面不可用"))
        controller.bind_test_config_page(page)

        self.assertTrue(
            controller.load_named_configuration(Path("snapshot.json"), mock_name="Mock")
        )

        loaded.assert_called_once_with("Mock")
        persisted.assert_called_once_with()
        self.assertIsNone(controller.last_load_error)

    def test_save_failure_keeps_the_original_error_and_does_not_notify_the_session(self):
        repository = MagicMock()
        failure = OSError("磁盘已满")
        repository.save.side_effect = failure
        persisted = MagicMock()
        controller = _controller(repository=repository, persisted=persisted)
        controller.config = _saveable_config()

        self.assertFalse(controller.save_configuration())

        self.assertIs(controller.last_save_error, failure)
        persisted.assert_not_called()

    def test_mock_read_only_blocks_direct_and_named_saves_before_persistence(self):
        repository = MagicMock()
        snapshots = MagicMock()
        persisted = MagicMock()
        controller = _controller(
            repository=repository,
            snapshots=snapshots,
            simulation=True,
            persisted=persisted,
        )
        controller.config = _saveable_config()
        page = _Page()
        controller.bind_test_config_page(page)

        self.assertFalse(controller.save_configuration())
        named = controller.save_named_configuration("Mock 副本")

        self.assertFalse(named.configuration_saved)
        self.assertIsNone(named.snapshot)
        repository.save.assert_not_called()
        snapshots.save.assert_not_called()
        persisted.assert_not_called()
        self.assertIn("Mock 仿真配置", str(controller.last_save_error))

    def test_named_snapshot_success_keeps_the_snapshot_and_partial_success_semantics(self):
        repository = MagicMock()
        snapshots = MagicMock()
        snapshot = SimpleNamespace(display_name="功放测试")
        snapshots.save.return_value = snapshot
        controller = _controller(repository=repository, snapshots=snapshots)
        controller.config = _saveable_config()
        page = _Page()
        page.name, page.value = "test", 1
        controller.bind_test_config_page(page)

        saved = controller.save_named_configuration(
            "功放测试", rack_slots={"DP8B1519": 4}
        )

        self.assertTrue(saved.configuration_saved)
        self.assertIs(saved.snapshot, snapshot)
        self.assertIs(controller.last_configuration_snapshot, snapshot)
        snapshots.save.assert_called_once_with(
            "功放测试", controller.config, rack_slots={"DP8B1519": 4}
        )

        snapshots.save.side_effect = OSError("磁盘已满")
        partial = controller.save_named_configuration("功放测试")

        self.assertTrue(partial.configuration_saved)
        self.assertIsNone(partial.snapshot)
        self.assertIn("当前工作配置已保存", str(partial.error))
        self.assertIsNone(controller.last_configuration_snapshot)
        self.assertIs(controller.last_save_error, partial.error)

    def test_named_snapshot_does_not_write_when_the_current_configuration_fails(self):
        repository = MagicMock()
        repository.save.side_effect = OSError("磁盘已满")
        snapshots = MagicMock()
        controller = _controller(repository=repository, snapshots=snapshots)
        controller.config = _saveable_config()
        page = _Page()
        page.name, page.value = "test", 1
        controller.bind_test_config_page(page)

        saved = controller.save_named_configuration("功放测试")

        self.assertFalse(saved.configuration_saved)
        self.assertIsNone(saved.snapshot)
        self.assertIs(saved.error, controller.last_save_error)
        snapshots.save.assert_not_called()

    def test_named_snapshot_load_uses_an_isolated_draft_and_notifies_the_session(self):
        document = _upgradable_config()
        document["nested"] = {"values": [1.0]}
        snapshots = MagicMock()
        snapshots.load.return_value = document
        loaded = MagicMock()
        persisted = MagicMock()
        changed = MagicMock()
        controller = _controller(
            snapshots=snapshots,
            loaded=loaded,
            persisted=persisted,
            changed=changed,
        )
        page = _Page()
        controller.bind_test_config_page(page)
        controller.config = {"old": True}

        def prepare(draft):
            draft["projected"] = True

        self.assertTrue(
            controller.load_named_configuration(
                "configurations/功放测试/功放测试.json",
                mock_name="mock",
                prepare_projection=prepare,
            )
        )

        self.assertIsNot(controller.config, document)
        self.assertIsNot(controller.config["nested"], document["nested"])
        self.assertTrue(controller.config["projected"])
        self.assertIs(page.config, controller.config)
        loaded.assert_called_once_with("mock")
        persisted.assert_called_once_with()
        changed.assert_called_once_with()
        self.assertIsNone(controller.last_load_error)
        self.assertEqual(controller.configuration_draft_origin, "disk")
        classification = controller.last_version_classification
        self.assertIsNotNone(classification)
        self.assertEqual(classification.status.value, "upgradable")
        self.assertEqual(classification.code, "configuration.version.upgradable")
        self.assertEqual(classification.path, "schema_version")
        self.assertEqual(
            classification.message, "配置版本 1.1（保存时升级为 1.2）"
        )
        self.assertIsNone(controller.editing_read_only_reason())

    def test_named_snapshot_without_schema_version_fails_without_touching_draft(self):
        snapshots = MagicMock()
        snapshots.load.return_value = {"test_frequencies": [2.4]}
        loaded = MagicMock()
        persisted = MagicMock()
        changed = MagicMock()
        warnings = []
        logs = []
        controller = ConfigurationEditingController(
            MagicMock(),
            configuration_snapshots=snapshots,
            configuration_version_classifier=classify_configuration_version,
            configuration_template_validator=_valid_template_validation,
            read_only_reason=lambda: None,
            simulation_active=lambda: False,
            log=logs.append,
            warn=lambda title, message: warnings.append((title, message)),
            configuration_changed=changed,
            configuration_persisted=persisted,
            configuration_loaded=loaded,
        )
        page = _Page()
        controller.bind_test_config_page(page)
        original = {"old": True}
        controller.config = original
        page.config = original
        prepare = MagicMock()

        self.assertFalse(
            controller.load_named_configuration(
                "configurations/x/x.json", prepare_projection=prepare
            )
        )

        reason = (
            "配置缺少 schema_version，无法判定为旧文档，不能保存；"
            "请按当前模板重新创建配置"
        )
        self.assertIsInstance(controller.last_load_error, ConfigurationError)
        self.assertEqual(str(controller.last_load_error), reason)
        self.assertEqual(warnings, [("加载配置失败", reason)])
        self.assertEqual(logs, [f"加载配置失败: {reason}"])
        self.assertIs(controller.config, original)
        self.assertIs(page.config, original)
        self.assertEqual(page.applied, [])
        prepare.assert_not_called()
        snapshots.save.assert_not_called()
        loaded.assert_not_called()
        persisted.assert_not_called()
        changed.assert_not_called()
        self.assertEqual(controller.configuration_draft_origin, "memory")
        self.assertIsNone(controller.last_version_classification)
        self.assertIsNone(controller.editing_read_only_reason())

    def test_retired_named_snapshot_is_rejected_before_projection_and_commit(self):
        """S1.5：1.0 命名快照只拒绝加载，原文件字节不变，不回填草稿/页面，也不写任何持久化入口。"""
        with tempfile.TemporaryDirectory() as directory:
            snapshot_path = Path(directory) / "Legacy.json"
            snapshot_raw = json.dumps(
                {"schema_version": "1.0", "test_frequencies": [2.4]},
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            snapshot_path.write_bytes(snapshot_raw)
            snapshots = MagicMock()
            snapshots.load.side_effect = lambda path: json.loads(
                Path(path).read_text(encoding="utf-8")
            )
            repository = MagicMock()
            loaded = MagicMock()
            persisted = MagicMock()
            changed = MagicMock()
            warnings = []
            logs = []
            controller = ConfigurationEditingController(
                repository,
                configuration_snapshots=snapshots,
                configuration_version_classifier=classify_configuration_version,
                configuration_template_validator=_valid_template_validation,
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=logs.append,
                warn=lambda title, message: warnings.append((title, message)),
                configuration_changed=changed,
                configuration_persisted=persisted,
                configuration_loaded=loaded,
            )
            page = _Page()
            original = {"old": True}
            controller.config = original
            page.config = original
            controller.bind_test_config_page(page)
            prepare = MagicMock()

            self.assertFalse(
                controller.load_named_configuration(
                    snapshot_path, prepare_projection=prepare
                )
            )

            reason = "配置快照版本 1.0 已停止支持，不能加载；请按当前模板重新创建配置"
            self.assertIsInstance(controller.last_load_error, ConfigurationError)
            self.assertEqual(str(controller.last_load_error), reason)
            self.assertEqual(warnings, [("加载配置失败", reason)])
            self.assertEqual(logs, [f"加载配置失败: {reason}"])
            snapshots.load.assert_called_once_with(snapshot_path)
            self.assertEqual(snapshot_path.read_bytes(), snapshot_raw)
            self.assertIs(controller.config, original)
            self.assertIs(page.config, original)
            self.assertEqual(page.applied, [])
            self.assertEqual(page.read_only, [])
            prepare.assert_not_called()
            snapshots.save.assert_not_called()
            repository.save.assert_not_called()
            loaded.assert_not_called()
            persisted.assert_not_called()
            changed.assert_not_called()
            self.assertEqual(controller.configuration_draft_origin, "memory")
            self.assertIsNone(controller.last_version_classification)
            self.assertIsNone(controller.editing_read_only_reason())
            self.assertFalse(controller.configuration_rebuild_required())

    def test_named_snapshot_with_formal_section_without_version_uses_classification_message(self):
        snapshots = MagicMock()
        snapshots.load.return_value = {"run_mapping": {}, "test_frequencies": [2.4]}
        warnings = []
        controller = ConfigurationEditingController(
            MagicMock(),
            configuration_snapshots=snapshots,
            configuration_version_classifier=classify_configuration_version,
            configuration_template_validator=_valid_template_validation,
            read_only_reason=lambda: None,
            simulation_active=lambda: False,
            log=lambda _message: None,
            warn=lambda title, message: warnings.append((title, message)),
        )
        page = _Page()
        controller.bind_test_config_page(page)
        original = {"old": True}
        controller.config = original

        self.assertFalse(
            controller.load_named_configuration("configurations/x/x.json")
        )

        expected = (
            "配置缺少 schema_version，但包含正式运行段，无法判定为旧文档；"
            "请按当前模板重新创建配置（写入版本 1.2）"
        )
        self.assertEqual(str(controller.last_load_error), expected)
        self.assertEqual(warnings, [("加载配置失败", expected)])
        self.assertIs(controller.config, original)
        self.assertEqual(page.applied, [])
        snapshots.save.assert_not_called()
        self.assertEqual(controller.configuration_draft_origin, "memory")
        self.assertIsNone(controller.last_version_classification)
        self.assertIsNone(controller.editing_read_only_reason())

    def test_named_snapshot_load_failure_keeps_the_previous_draft(self):
        snapshots = MagicMock()
        snapshots.load.side_effect = ValueError("坏文件")
        loaded = MagicMock()
        persisted = MagicMock()
        controller = _controller(
            snapshots=snapshots, loaded=loaded, persisted=persisted
        )
        original = {"old": True}
        controller.config = original
        controller.bind_test_config_page(_Page())

        self.assertFalse(
            controller.load_named_configuration("configurations/x/x.json")
        )

        self.assertIs(controller.config, original)
        self.assertIsInstance(controller.last_load_error, ValueError)
        loaded.assert_not_called()
        persisted.assert_not_called()

    def test_dirty_and_input_errors_delegate_to_shared_editor(self):
        controller = _controller()
        editor = MagicMock()
        editor.is_dirty.return_value = True
        editor.input_errors.return_value = {"frequency": "bad"}
        controller.configuration_editor = editor

        self.assertTrue(controller.is_dirty())
        self.assertEqual(controller.input_errors(), {"frequency": "bad"})

    def test_configuration_change_notification_is_explicit(self):
        changed = MagicMock()
        controller = _controller(changed=changed)
        controller.apply_draft({"new": True})
        changed.assert_not_called()

        controller.notify_configuration_changed()

        changed.assert_called_once_with()

    def test_controller_has_no_run_port_or_worker_dependency(self):
        path = Path(__file__).parents[2] / "presentation" / "qt" / "configuration_editing.py"
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module)
        forbidden = ("application_coordinator", "instrument", "workers", "run_session", "simulated_run")
        self.assertFalse([module for module in modules if module.startswith(forbidden)])

    def _retired_controller(
        self,
        *,
        port=None,
        template=None,
        template_validator=None,
        changed=None,
        persisted=None,
    ):
        warnings = []
        loader = template if callable(template) else (lambda: template)
        if template is None:
            loader = None
        if port is None:
            port = MagicMock()
            port.load.return_value = {
                "schema_version": "1.0",
                "test_frequencies": [1.0],
            }
        controller = ConfigurationEditingController(
            port,
            configuration_template=loader,
            configuration_version_classifier=classify_configuration_version,
            configuration_template_validator=(
                template_validator or _valid_template_validation
            ),
            read_only_reason=lambda: None,
            simulation_active=lambda: False,
            log=lambda _message: None,
            warn=lambda title, message: warnings.append((title, message)),
            configuration_changed=changed,
            configuration_persisted=persisted,
        )
        controller.warnings = warnings
        controller.load_configuration()
        return controller, port

    @staticmethod
    def _template_config():
        return {
            "schema_version": "1.2",
            "test_plan": {"marker": True},
            "run_mapping": {},
        }

    @staticmethod
    def _retired_snapshot(controller, page):
        return (
            controller.config,
            controller.configuration_draft_origin,
            controller.last_version_classification,
            controller._version_block_reason,
            controller.editing_read_only_reason(),
            controller.seeded_configuration_from_template,
            controller.last_load_error,
            page.config,
            tuple(page.applied),
            tuple(page.read_only),
        )

    def test_retired_root_configuration_loads_read_only_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            original = {"schema_version": "1.0", "test_frequencies": [1.0]}
            raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
            path.write_bytes(raw)
            port = _FileConfigurationPort(path)
            loader = MagicMock(return_value=self._template_config())
            validator = MagicMock(return_value=SimpleNamespace(issues=()))
            warnings = []
            controller = ConfigurationEditingController(
                port,
                configuration_template=loader,
                configuration_version_classifier=classify_configuration_version,
                configuration_template_validator=validator,
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda title, message: warnings.append((title, message)),
            )
            page = _Page()
            controller.bind_test_config_page(page)

            loaded = controller.load_configuration()

            self.assertEqual(loaded, original)
            self.assertEqual(controller.config, original)
            self.assertEqual(controller.configuration_draft_origin, "disk")
            self.assertEqual(
                controller.last_version_classification.status.value, "retired"
            )
            self.assertTrue(controller.configuration_rebuild_required())
            self.assertIsNotNone(controller.editing_read_only_reason())
            self.assertEqual(
                controller.editing_read_only_reason(),
                controller.last_version_classification.message,
            )
            self.assertEqual(page.read_only[-1], controller.editing_read_only_reason())
            self.assertEqual(port.saved, [])
            self.assertEqual(path.read_bytes(), raw)
            loader.assert_not_called()
            validator.assert_not_called()
            self.assertEqual(warnings, [])
            self.assertFalse(controller.save_configuration())
            self.assertEqual(port.saved, [])
            self.assertEqual(path.read_bytes(), raw)

    def test_explicit_rebuild_reads_template_then_saves_once_and_restores_editing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            original = {"schema_version": "1.0", "test_frequencies": [1.0]}
            raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
            path.write_bytes(raw)
            port = _FileConfigurationPort(path)
            template = self._template_config()
            events = []

            def loader():
                events.append(("template", list(port.saved), path.read_bytes()))
                return template

            def validator(document):
                self.assertEqual(document, template)
                self.assertIsNot(document, template)
                events.append(("validate", list(port.saved), path.read_bytes()))
                return SimpleNamespace(issues=())

            changed = MagicMock()
            persisted = MagicMock()
            warnings = []
            controller = ConfigurationEditingController(
                port,
                configuration_template=loader,
                configuration_version_classifier=classify_configuration_version,
                configuration_template_validator=validator,
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda title, message: warnings.append((title, message)),
                configuration_changed=changed,
                configuration_persisted=persisted,
            )
            page = _Page()
            page.config = {"old": True}
            controller.bind_test_config_page(page)
            controller.load_configuration()
            before_events = len(events)

            self.assertTrue(controller.configuration_rebuild_required())
            self.assertTrue(controller.rebuild_configuration_from_template())

            self.assertEqual(
                events[before_events:],
                [("template", [], raw), ("validate", [], raw)],
            )
            self.assertEqual(len(port.saved), 1)
            self.assertEqual(port.saved[0], template)
            self.assertIsNot(port.saved[0], template)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")), template
            )
            self.assertNotEqual(path.read_bytes(), raw)
            self.assertEqual(controller.config, template)
            self.assertIsNot(controller.config, template)
            self.assertIs(page.config, controller.config)
            self.assertEqual(page.applied, [template])
            self.assertFalse(controller.seeded_configuration_from_template)
            self.assertEqual(controller.configuration_draft_origin, "disk")
            self.assertEqual(
                controller.last_version_classification.status.value, "current"
            )
            self.assertIsNone(controller.editing_read_only_reason())
            self.assertIsNone(controller._version_block_reason)
            self.assertIsNone(controller.last_load_error)
            self.assertIsNone(controller.last_save_error)
            self.assertFalse(controller.configuration_rebuild_required())
            self.assertIsNone(page.read_only[-1])
            changed.assert_called_once_with()
            persisted.assert_called_once_with()

    def test_explicit_rebuild_works_without_bound_pages(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            original = {"schema_version": "1.0", "test_frequencies": [1.0]}
            raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
            path.write_bytes(raw)
            port = _FileConfigurationPort(path)
            template = self._template_config()
            controller, _ = self._retired_controller(
                port=port, template=lambda: template
            )

            self.assertTrue(controller.rebuild_configuration_from_template())

            self.assertEqual(controller.config, template)
            self.assertEqual(len(port.saved), 1)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), template)

    def test_explicit_rebuild_rejects_invalid_templates_without_writing_or_state_change(self):
        cases = (
            ("non_mapping", [("schema_version", "1.2")]),
            ("not_current_1_1", {"schema_version": "1.1"}),
            ("not_current_1_0", {"schema_version": "1.0"}),
            ("missing_version", {"test_plan": {}, "run_mapping": {}}),
            ("newer", {"schema_version": "1.3"}),
        )
        for label, template in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.json"
                original = {"schema_version": "1.0", "test_frequencies": [1.0]}
                raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
                path.write_bytes(raw)
                port = _FileConfigurationPort(path)
                loader = MagicMock(return_value=template)
                validator = MagicMock(return_value=SimpleNamespace(issues=()))
                warnings = []
                controller = ConfigurationEditingController(
                    port,
                    configuration_template=loader,
                    configuration_version_classifier=classify_configuration_version,
                    configuration_template_validator=validator,
                    read_only_reason=lambda: None,
                    simulation_active=lambda: False,
                    log=lambda _message: None,
                    warn=lambda title, message: warnings.append((title, message)),
                )
                page = _Page()
                controller.bind_test_config_page(page)
                controller.load_configuration()
                before = self._retired_snapshot(controller, page)

                self.assertFalse(controller.rebuild_configuration_from_template())

                self.assertEqual(warnings[-1][0], "配置重建")
                loader.assert_called_once_with()
                validator.assert_not_called()
                self.assertEqual(port.saved, [])
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(self._retired_snapshot(controller, page), before)
                self.assertTrue(controller.configuration_rebuild_required())

    def test_explicit_rebuild_rejects_a_mixed_version_template_without_writing(self):
        """根 1.2 但正式段 1.1 的模板不得进入写盘；状态、页面与原文件都不变。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            original = {"schema_version": "1.0", "test_frequencies": [1.0]}
            raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
            path.write_bytes(raw)
            port = _FileConfigurationPort(path)
            template = {
                "schema_version": "1.2",
                "test_plan": {"marker": True, "schema_version": "1.1"},
                "run_mapping": {"schema_version": "1.2"},
            }
            warnings = []
            controller = ConfigurationEditingController(
                port,
                configuration_template=lambda: template,
                configuration_version_classifier=classify_configuration_version,
                configuration_template_validator=(
                    ConfigurationAuthoringService().validate_template_document
                ),
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda title, message: warnings.append((title, message)),
            )
            page = _Page()
            page.config = {"old": True}
            controller.bind_test_config_page(page)
            controller.load_configuration()
            before = self._retired_snapshot(controller, page)

            self.assertFalse(controller.rebuild_configuration_from_template())

            self.assertEqual(warnings[-1][0], "配置重建")
            self.assertIn("test_plan.schema_version", warnings[-1][1])
            self.assertIn("必须同为当前 1.2", warnings[-1][1])
            self.assertEqual(port.saved, [])
            self.assertEqual(path.read_bytes(), raw)
            self.assertFalse((Path(directory) / "config_backups").exists())
            self.assertEqual(self._retired_snapshot(controller, page), before)
            self.assertTrue(controller.configuration_rebuild_required())

    def test_explicit_rebuild_rejects_template_validation_issues(self):
        for label, issues in (
            (
                "error",
                (SimpleNamespace(path="test_plan", message="坏字段", severity="error"),),
            ),
            (
                "warning",
                (
                    SimpleNamespace(
                        path="run_mapping", message="警告字段", severity="warning"
                    ),
                ),
            ),
            ("unjudgeable_missing_issues", None),
            ("unjudgeable_non_iterable", 5),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.json"
                original = {"schema_version": "1.0", "test_frequencies": [1.0]}
                raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
                path.write_bytes(raw)
                port = _FileConfigurationPort(path)
                template = self._template_config()
                validator = MagicMock(
                    return_value=(
                        SimpleNamespace() if issues is None else SimpleNamespace(issues=issues)
                    )
                )
                warnings = []
                controller = ConfigurationEditingController(
                    port,
                    configuration_template=lambda: template,
                    configuration_version_classifier=classify_configuration_version,
                    configuration_template_validator=validator,
                    read_only_reason=lambda: None,
                    simulation_active=lambda: False,
                    log=lambda _message: None,
                    warn=lambda title, message: warnings.append((title, message)),
                )
                page = _Page()
                controller.bind_test_config_page(page)
                controller.load_configuration()
                before = self._retired_snapshot(controller, page)

                self.assertFalse(controller.rebuild_configuration_from_template())

                self.assertEqual(warnings[-1][0], "配置重建")
                validator.assert_called_once_with(template)
                self.assertEqual(port.saved, [])
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(self._retired_snapshot(controller, page), before)

    def test_explicit_rebuild_rejects_template_missing_formal_sections(self):
        from application.configuration_authoring import ConfigurationAuthoringService

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            original = {"schema_version": "1.0", "test_frequencies": [1.0]}
            raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
            path.write_bytes(raw)
            port = _FileConfigurationPort(path)
            template = {"schema_version": "1.2"}
            warnings = []
            controller = ConfigurationEditingController(
                port,
                configuration_template=lambda: template,
                configuration_version_classifier=classify_configuration_version,
                configuration_template_validator=(
                    ConfigurationAuthoringService().validate_template_document
                ),
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda title, message: warnings.append((title, message)),
            )
            page = _Page()
            controller.bind_test_config_page(page)
            controller.load_configuration()
            before = self._retired_snapshot(controller, page)

            self.assertFalse(controller.rebuild_configuration_from_template())

            self.assertEqual(warnings[-1][0], "配置重建")
            self.assertIn("test_plan", warnings[-1][1])
            self.assertIn("run_mapping", warnings[-1][1])
            self.assertEqual(port.saved, [])
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(self._retired_snapshot(controller, page), before)

    def test_explicit_rebuild_rejects_validator_exceptions(self):
        for error in (
            OSError("io"),
            ValueError("value"),
            TypeError("type"),
            KeyError("key"),
        ):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.json"
                original = {"schema_version": "1.0", "test_frequencies": [1.0]}
                raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
                path.write_bytes(raw)
                port = _FileConfigurationPort(path)
                template = self._template_config()

                def fail_validator(_document, failure=error):
                    raise failure

                warnings = []
                controller = ConfigurationEditingController(
                    port,
                    configuration_template=lambda: template,
                    configuration_version_classifier=classify_configuration_version,
                    configuration_template_validator=fail_validator,
                    read_only_reason=lambda: None,
                    simulation_active=lambda: False,
                    log=lambda _message: None,
                    warn=lambda title, message: warnings.append((title, message)),
                )
                page = _Page()
                controller.bind_test_config_page(page)
                controller.load_configuration()
                before = self._retired_snapshot(controller, page)

                self.assertFalse(controller.rebuild_configuration_from_template())

                self.assertEqual(warnings[-1][0], "配置重建")
                self.assertIn(str(error), warnings[-1][1])
                self.assertEqual(port.saved, [])
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(self._retired_snapshot(controller, page), before)

    def test_explicit_rebuild_template_read_failures_keep_state(self):
        for label, loader in (
            ("missing_loader", None),
            ("loader_raises", lambda: (_ for _ in ()).throw(OSError("坏模板"))),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.json"
                original = {"schema_version": "1.0", "test_frequencies": [1.0]}
                raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
                path.write_bytes(raw)
                port = _FileConfigurationPort(path)
                warnings = []
                controller = ConfigurationEditingController(
                    port,
                    configuration_template=loader,
                    configuration_version_classifier=classify_configuration_version,
                    configuration_template_validator=_valid_template_validation,
                    read_only_reason=lambda: None,
                    simulation_active=lambda: False,
                    log=lambda _message: None,
                    warn=lambda title, message: warnings.append((title, message)),
                )
                page = _Page()
                controller.bind_test_config_page(page)
                controller.load_configuration()
                before = self._retired_snapshot(controller, page)

                self.assertFalse(controller.rebuild_configuration_from_template())

                self.assertEqual(warnings[-1][0], "配置重建")
                self.assertEqual(port.saved, [])
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(self._retired_snapshot(controller, page), before)

    def test_explicit_rebuild_backup_or_write_failure_keeps_original_and_state(self):
        from application.ports.gui_data_service import ConfigurationBackupError

        for failure in (
            ConfigurationBackupError("备份失败"),
            OSError("写回失败"),
        ):
            with self.subTest(failure=type(failure).__name__), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.json"
                original = {"schema_version": "1.0", "test_frequencies": [1.0]}
                raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
                path.write_bytes(raw)
                port = _FileConfigurationPort(path)
                port.save = MagicMock(side_effect=failure)
                template = self._template_config()
                warnings = []
                controller = ConfigurationEditingController(
                    port,
                    configuration_template=lambda: template,
                    configuration_version_classifier=classify_configuration_version,
                    configuration_template_validator=_valid_template_validation,
                    read_only_reason=lambda: None,
                    simulation_active=lambda: False,
                    log=lambda _message: None,
                    warn=lambda title, message: warnings.append((title, message)),
                )
                page = _Page()
                controller.bind_test_config_page(page)
                controller.load_configuration()
                before = self._retired_snapshot(controller, page)

                self.assertFalse(controller.rebuild_configuration_from_template())

                port.save.assert_called_once_with(template)
                self.assertEqual(warnings[-1][0], "配置重建")
                self.assertIn(str(failure), warnings[-1][1])
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(self._retired_snapshot(controller, page), before)
                self.assertTrue(controller.configuration_rebuild_required())

    def test_retired_named_snapshot_is_rejected_without_root_rebuild_or_writes(self):
        """1.0 命名快照只拒绝加载：不改根配置现场，也不进入根配置重建入口。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            root_document = {"schema_version": "1.2", "test_frequencies": [3.3]}
            root_raw = json.dumps(
                root_document, ensure_ascii=False, indent=2
            ).encode("utf-8")
            path.write_bytes(root_raw)
            port = _FileConfigurationPort(path)
            snapshot_document = {"schema_version": "1.0", "test_frequencies": [1.0]}
            snapshots = MagicMock()
            snapshots.load.return_value = snapshot_document
            loader = MagicMock(return_value=self._template_config())
            validator = MagicMock(return_value=SimpleNamespace(issues=()))
            warnings = []
            controller = ConfigurationEditingController(
                port,
                configuration_template=loader,
                configuration_snapshots=snapshots,
                configuration_version_classifier=classify_configuration_version,
                configuration_template_validator=validator,
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda title, message: warnings.append((title, message)),
            )
            page = _Page()
            page.config = {"old": True}
            controller.bind_test_config_page(page)
            controller.load_configuration()
            self.assertFalse(controller.configuration_rebuild_required())
            self.assertEqual(port.saved, [])
            config_before = controller.config
            before = self._retired_snapshot(controller, page)
            prepare = MagicMock()

            self.assertFalse(
                controller.load_named_configuration(
                    "configurations/x/x.json", prepare_projection=prepare
                )
            )

            reason = "配置快照版本 1.0 已停止支持，不能加载；请按当前模板重新创建配置"
            self.assertIsInstance(controller.last_load_error, ConfigurationError)
            self.assertIn("停止支持", str(controller.last_load_error))
            self.assertEqual(str(controller.last_load_error), reason)
            self.assertEqual(warnings, [("加载配置失败", reason)])
            after = self._retired_snapshot(controller, page)
            self.assertEqual(after[:6], before[:6])
            self.assertEqual(after[7:], before[7:])
            self.assertIs(controller.config, config_before)
            self.assertEqual(controller.configuration_draft_origin, "disk")
            self.assertEqual(
                controller.last_version_classification.status.value, "current"
            )
            self.assertFalse(controller.configuration_rebuild_required())
            prepare.assert_not_called()
            snapshots.save.assert_not_called()
            loader.assert_not_called()
            validator.assert_not_called()
            self.assertEqual(port.saved, [])
            self.assertEqual(path.read_bytes(), root_raw)
            self.assertFalse((Path(directory) / "config_backups").exists())

    def test_rejected_named_1_0_snapshot_keeps_a_retired_root_rebuild_candidate(self):
        """先读 1.0 根、再加载被拒绝的 1.0 命名快照，根配置重建现场保持不变。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            root_document = {"schema_version": "1.0", "test_frequencies": [1.0]}
            root_raw = json.dumps(
                root_document, ensure_ascii=False, indent=2
            ).encode("utf-8")
            path.write_bytes(root_raw)
            port = _FileConfigurationPort(path)
            snapshots = MagicMock()
            snapshots.load.return_value = {
                "schema_version": "1.0",
                "test_frequencies": [2.0],
            }
            loader = MagicMock(return_value=self._template_config())
            validator = MagicMock(return_value=SimpleNamespace(issues=()))
            warnings = []
            controller = ConfigurationEditingController(
                port,
                configuration_template=loader,
                configuration_snapshots=snapshots,
                configuration_version_classifier=classify_configuration_version,
                configuration_template_validator=validator,
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda title, message: warnings.append((title, message)),
            )
            page = _Page()
            controller.bind_test_config_page(page)
            controller.load_configuration()
            self.assertTrue(controller.configuration_rebuild_required())
            before = self._retired_snapshot(controller, page)
            prepare = MagicMock()

            self.assertFalse(
                controller.load_named_configuration(
                    "configurations/x/x.json", prepare_projection=prepare
                )
            )

            self.assertIn("停止支持", str(controller.last_load_error))
            self.assertEqual(warnings[-1][0], "加载配置失败")
            after = self._retired_snapshot(controller, page)
            self.assertEqual(after[:6], before[:6])
            self.assertEqual(after[7:], before[7:])
            self.assertTrue(controller.configuration_rebuild_required())
            prepare.assert_not_called()
            snapshots.save.assert_not_called()
            loader.assert_not_called()
            validator.assert_not_called()
            self.assertEqual(port.saved, [])
            self.assertEqual(path.read_bytes(), root_raw)
            self.assertFalse((Path(directory) / "config_backups").exists())

    def test_failed_named_snapshot_load_keeps_the_root_rebuild_candidate(self):
        """命名快照加载失败不得改写根配置现场，重建入口仍只对根 1.0 成立。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            root_document = {"schema_version": "1.0", "test_frequencies": [1.0]}
            root_raw = json.dumps(
                root_document, ensure_ascii=False, indent=2
            ).encode("utf-8")
            path.write_bytes(root_raw)
            port = _FileConfigurationPort(path)
            snapshots = MagicMock()
            snapshots.load.side_effect = OSError("坏快照")
            warnings = []
            controller = ConfigurationEditingController(
                port,
                configuration_template=lambda: self._template_config(),
                configuration_snapshots=snapshots,
                configuration_version_classifier=classify_configuration_version,
                configuration_template_validator=_valid_template_validation,
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda title, message: warnings.append((title, message)),
            )
            page = _Page()
            controller.bind_test_config_page(page)
            controller.load_configuration()
            self.assertTrue(controller.configuration_rebuild_required())

            self.assertFalse(
                controller.load_named_configuration("configurations/x/x.json")
            )

            self.assertEqual(warnings[-1][0], "加载配置失败")
            self.assertTrue(controller.configuration_rebuild_required())
            self.assertEqual(port.saved, [])
            self.assertEqual(path.read_bytes(), root_raw)

    def test_explicit_rebuild_reports_a_successful_write_when_backfill_fails(self):
        """写盘成功但页面回填失败：返回失败、保留只读，并明确报告“已写入”。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            original = {"schema_version": "1.0", "test_frequencies": [1.0]}
            raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
            path.write_bytes(raw)
            port = _FileConfigurationPort(path)
            template = self._template_config()
            warnings = []
            controller = ConfigurationEditingController(
                port,
                configuration_template=lambda: template,
                configuration_version_classifier=classify_configuration_version,
                configuration_template_validator=_valid_template_validation,
                read_only_reason=lambda: None,
                simulation_active=lambda: False,
                log=lambda _message: None,
                warn=lambda title, message: warnings.append((title, message)),
            )
            port.save = MagicMock(wraps=port.save)
            page = _Page(apply_error=ConfigBackfillError("页面拒绝回填"))
            controller.bind_test_config_page(page)
            controller.load_configuration()

            self.assertFalse(controller.rebuild_configuration_from_template())

            port.save.assert_called_once_with(template)
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")), template
            )
            self.assertEqual(json.loads(path.read_text())["schema_version"], "1.2")
            self.assertEqual(warnings[-1][0], "配置重建")
            self.assertIn("页面回填失败", warnings[-1][1])
            self.assertIn("重新打开配置", warnings[-1][1])
            self.assertIsInstance(controller.last_save_error, ConfigurationError)
            self.assertIn("页面回填失败", str(controller.last_save_error))
            self.assertEqual(controller.config, original)
            self.assertIsNotNone(controller.editing_read_only_reason())
            self.assertTrue(controller.configuration_rebuild_required())

    def test_explicit_rebuild_rejected_for_ordinary_or_memory_configuration(self):
        for document in (
            {"schema_version": "1.2"},
            {"schema_version": "1.1"},
        ):
            with self.subTest(version=document["schema_version"]):
                repository = MagicMock()
                repository.load.return_value = document
                loader = MagicMock(return_value=self._template_config())
                validator = MagicMock(return_value=SimpleNamespace(issues=()))
                warnings = []
                controller = ConfigurationEditingController(
                    repository,
                    configuration_template=loader,
                    configuration_version_classifier=classify_configuration_version,
                    configuration_template_validator=validator,
                    read_only_reason=lambda: None,
                    simulation_active=lambda: False,
                    log=lambda _message: None,
                    warn=lambda title, message: warnings.append((title, message)),
                )
                controller.load_configuration()
                before = controller.config

                self.assertFalse(controller.configuration_rebuild_required())
                self.assertFalse(controller.rebuild_configuration_from_template())

                self.assertEqual(warnings[-1][0], "配置重建")
                loader.assert_not_called()
                validator.assert_not_called()
                repository.save.assert_not_called()
                self.assertEqual(controller.config, before)

        repository = MagicMock()
        loader = MagicMock(return_value=self._template_config())
        validator = MagicMock(return_value=SimpleNamespace(issues=()))
        warnings = []
        controller = ConfigurationEditingController(
            repository,
            configuration_template=loader,
            configuration_version_classifier=classify_configuration_version,
            configuration_template_validator=validator,
            read_only_reason=lambda: None,
            simulation_active=lambda: False,
            log=lambda _message: None,
            warn=lambda title, message: warnings.append((title, message)),
        )
        controller.config = {"schema_version": "1.2"}

        self.assertEqual(controller.configuration_draft_origin, "memory")
        self.assertFalse(controller.configuration_rebuild_required())
        self.assertFalse(controller.rebuild_configuration_from_template())
        self.assertEqual(warnings[-1][0], "配置重建")
        loader.assert_not_called()
        validator.assert_not_called()
        repository.save.assert_not_called()

    def test_controller_consumes_injected_classification_without_version_rules(self):
        path = Path(__file__).parents[2] / "presentation" / "qt" / "configuration_editing.py"
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        definitions = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertNotIn("classify_configuration_version", definitions)
        modules = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        } | {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        self.assertNotIn("application.configuration_authoring", modules)
        version_constants = {
            "SUPPORTED_SCHEMA_VERSION",
            "READABLE_SCHEMA_VERSIONS",
            "REWRITABLE_SCHEMA_VERSIONS",
            "RETIRED_SCHEMA_VERSIONS",
            "OFFICIAL_SCHEMA_VERSION",
        }
        version_literal = re.compile(r"^\d+(?:\.\d+)*$")
        for node in ast.walk(tree):
            if isinstance(node, (ast.Name, ast.Attribute)):
                name = node.id if isinstance(node, ast.Name) else node.attr
                self.assertNotIn(name, version_constants)
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    self.assertNotIn(alias.name, version_constants)
                    self.assertNotIn(alias.asname, version_constants)
            if isinstance(node, ast.Compare):
                for operand in (node.left, *node.comparators):
                    for inner in ast.walk(operand):
                        if not isinstance(inner, ast.Constant):
                            continue
                        if not isinstance(inner.value, str):
                            continue
                        self.assertNotEqual(inner.value, "schema_version")
                        self.assertIsNone(
                            version_literal.fullmatch(inner.value),
                            f"控制器不得比较版本字符串字面量: {inner.value!r}",
                        )


class ConfigurationMigrationControllerTests(unittest.TestCase):
    """S3.6：共享控制器接入迁移预览、显式确认与部分成功状态机。"""

    def _preview(self, source_kind="root", *, candidate=None, fingerprint="migration-fingerprint"):
        return ConfigurationMigrationPreview(
            source_kind=ConfigurationMigrationSourceKind(source_kind),
            source_version="1.1",
            target_version="1.2",
            outcome=ConfigurationMigrationOutcome.UPGRADE_AVAILABLE,
            changes=(),
            preserved_fields=(),
            confirmation_items=(),
            completion_items=(),
            issues=(),
            source_fingerprint=fingerprint,
            candidate_document=candidate
            or {"schema_version": "1.2", "migrated": True},
        )

    def _preview_service(self, calls, *, fail_on_candidate=False):
        def preview(
            document,
            *,
            source_kind,
            confirm_power_reference=False,
            driver_max_input_power=None,
        ):
            calls.append(
                (dict(document), str(getattr(source_kind, "value", source_kind)),
                 confirm_power_reference, driver_max_input_power)
            )
            if fail_on_candidate and (
                confirm_power_reference or driver_max_input_power is not None
            ):
                raise ValueError("候选生成失败")
            return self._preview(
                source_kind,
                candidate={
                    "schema_version": "1.2",
                    "migrated": True,
                    "power_reference": confirm_power_reference,
                    "max_input_power": driver_max_input_power,
                },
            )

        return preview

    def _result(self, status, *, stage=ConfigurationMigrationFailureStage.NONE, issues=()):
        reason = None
        if status is not ConfigurationMigrationResultStatus.SUCCEEDED:
            reason = ConfigurationMigrationFailureReason(
                code="migration.test", message="迁移测试结果"
            )
        return ConfigurationMigrationResult(
            status=status,
            failure_stage=stage,
            failure_reason=reason,
            validation_issues=tuple(issues),
        )

    def test_root_1_1_load_prepares_preview_and_pending_blocks_both_save_entries(self):
        repository = MagicMock()
        repository.load.return_value = _upgradable_config()
        snapshots = MagicMock()
        author = MagicMock(side_effect=lambda config: {**config, "schema_version": "1.2"})
        changed = MagicMock()
        preview_calls = []
        controller = _controller(
            repository=repository,
            snapshots=snapshots,
            author=author,
            migration_preview=self._preview_service(preview_calls),
            migration_changed=changed,
        )

        loaded = controller.load_configuration()

        self.assertEqual(loaded["schema_version"], "1.1")
        self.assertTrue(controller.migration_pending)
        self.assertIsNotNone(controller.migration_preview)
        self.assertEqual(
            controller.migration_preview.outcome,
            ConfigurationMigrationOutcome.UPGRADE_AVAILABLE,
        )
        changed.assert_called_once_with()
        repository.save.assert_not_called()
        author.assert_not_called()

        self.assertFalse(controller.save_configuration())
        self.assertIn("待确认的升级预览", str(controller.last_save_error))
        named = controller.save_named_configuration("不应写入")
        self.assertFalse(named.configuration_saved)
        self.assertIsNone(named.snapshot)
        self.assertIn("待确认的升级预览", str(named.error))
        author.assert_not_called()
        repository.save.assert_not_called()
        snapshots.save.assert_not_called()
        self.assertEqual(len(preview_calls), 1)
        self.assertTrue(controller.migration_pending)

    def test_cancel_keeps_1_1_and_request_reopens_the_preview(self):
        repository = MagicMock()
        repository.load.return_value = _upgradable_config()
        changed = MagicMock()
        preview_calls = []
        controller = _controller(
            repository=repository,
            migration_preview=self._preview_service(preview_calls),
            migration_changed=changed,
        )
        controller.load_configuration()
        self.assertTrue(controller.migration_pending)

        self.assertTrue(controller.cancel_configuration_migration())

        self.assertFalse(controller.migration_pending)
        self.assertIsNone(controller.migration_preview)
        self.assertEqual(controller.config["schema_version"], "1.1")
        self.assertEqual(changed.call_args_list, [unittest.mock.call(), unittest.mock.call()])
        repository.save.assert_not_called()

        self.assertTrue(controller.request_configuration_migration_preview())
        self.assertTrue(controller.migration_pending)
        self.assertEqual(len(preview_calls), 2)
        self.assertEqual(changed.call_count, 3)

    def test_cancelled_1_1_save_gate_rejects_both_entries_without_writing_and_reopens_preview(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            original = _upgradable_config()
            raw = json.dumps(original, ensure_ascii=False, indent=2).encode("utf-8")
            path.write_bytes(raw)
            port = _FileConfigurationPort(path)
            snapshots = MagicMock()
            author = MagicMock(side_effect=lambda config: {**config, "schema_version": "1.2"})
            preview_calls = []
            controller = _controller(
                repository=port,
                snapshots=snapshots,
                author=author,
                migration_preview=self._preview_service(preview_calls),
            )

            self.assertEqual(controller.load_configuration()["schema_version"], "1.1")
            self.assertTrue(controller.migration_pending)
            self.assertTrue(controller.cancel_configuration_migration())
            self.assertFalse(controller.migration_pending)
            self.assertEqual(len(preview_calls), 1)

            self.assertFalse(controller.save_configuration())

            error = str(controller.last_save_error)
            for hint in ("升级", "预览", "确认"):
                self.assertIn(hint, error)
            author.assert_not_called()
            self.assertEqual(port.saved, [])
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(controller.config["schema_version"], "1.1")
            self.assertTrue(controller.migration_pending)
            self.assertIsNotNone(controller.migration_preview)
            self.assertEqual(len(preview_calls), 2)

            self.assertTrue(controller.cancel_configuration_migration())
            outcome = controller.save_named_configuration("确认前不得写入")

            self.assertFalse(outcome.configuration_saved)
            self.assertIsNone(outcome.snapshot)
            for hint in ("升级", "预览", "确认"):
                self.assertIn(hint, str(outcome.error))
            author.assert_not_called()
            snapshots.save.assert_not_called()
            self.assertEqual(port.saved, [])
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(controller.config["schema_version"], "1.1")
            self.assertTrue(controller.migration_pending)
            self.assertEqual(len(preview_calls), 3)

    def test_confirm_root_reexecutes_no_duplicate_and_uses_the_bound_preview(self):
        repository = MagicMock()
        repository.load.return_value = _upgradable_config()
        preview_calls = []
        executor = MagicMock(
            return_value=self._result(ConfigurationMigrationResultStatus.SUCCEEDED)
        )
        changed = MagicMock()
        persisted = MagicMock()
        controller = _controller(
            repository=repository,
            author=MagicMock(side_effect=lambda config: {**config, "schema_version": "1.2"}),
            migration_preview=self._preview_service(preview_calls),
            migration_execute_root=executor,
            migration_changed=changed,
            persisted=persisted,
        )
        page = _Page()
        controller.bind_test_config_page(page)
        controller.load_configuration()
        bound_preview = controller.migration_preview

        self.assertTrue(
            controller.confirm_configuration_migration(
                confirm_power_reference=True, driver_max_input_power=12.5
            )
        )

        executor.assert_called_once()
        call = executor.call_args
        self.assertIs(call.args[0], bound_preview)
        self.assertTrue(call.kwargs["confirmed"])
        self.assertTrue(call.kwargs["confirm_power_reference"])
        self.assertEqual(call.kwargs["driver_max_input_power"], 12.5)
        self.assertFalse(controller.migration_pending)
        self.assertEqual(controller.config["schema_version"], "1.2")
        self.assertTrue(controller.config["migrated"])
        self.assertIs(page.config, controller.config)
        self.assertEqual(
            controller.migration_result.status,
            ConfigurationMigrationResultStatus.SUCCEEDED,
        )
        persisted.assert_called_once_with()
        self.assertEqual(changed.call_args_list, [unittest.mock.call(), unittest.mock.call()])

        self.assertFalse(controller.confirm_configuration_migration())
        executor.assert_called_once()

    def test_partial_success_updates_new_draft_and_keeps_stage_specific_messages(self):
        for stage, expected in (
            (
                ConfigurationMigrationFailureStage.AUDIT,
                "升级已写入但审计失败，备份已保留",
            ),
            (
                ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION,
                "升级已写入但写后校验未通过，备份已保留",
            ),
        ):
            with self.subTest(stage=stage):
                repository = MagicMock()
                repository.load.return_value = _upgradable_config()
                preview_calls = []
                issue = ConfigurationMigrationIssue(
                    code="configuration.migration.validation",
                    path="driver_mode.max_input_power",
                    message="缺失",
                )
                result = self._result(
                    ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
                    stage=stage,
                    issues=(issue,) if stage is ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION else (),
                )
                executor = MagicMock(return_value=result)
                controller = _controller(
                    repository=repository,
                    author=MagicMock(side_effect=lambda config: config),
                    migration_preview=self._preview_service(preview_calls),
                    migration_execute_root=executor,
                )
                page = _Page()
                controller.bind_test_config_page(page)
                controller.load_configuration()

                self.assertTrue(
                    controller.confirm_configuration_migration(
                        confirm_power_reference=True, driver_max_input_power=12.5
                    )
                )

                self.assertFalse(controller.migration_pending)
                self.assertIs(controller.migration_result, result)
                self.assertEqual(controller.config["schema_version"], "1.2")
                self.assertEqual(controller.migration_message, expected)
                if stage is ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION:
                    self.assertIn("driver_mode.max_input_power", controller.migration_validation_issues[0].path)
                else:
                    self.assertEqual(controller.migration_validation_issues, ())
                self.assertFalse(controller.confirm_configuration_migration())
                executor.assert_called_once()

    def test_failure_keeps_old_draft_and_the_same_bound_preview(self):
        repository = MagicMock()
        repository.load.return_value = _upgradable_config()
        preview_calls = []
        result = self._result(
            ConfigurationMigrationResultStatus.ABORTED,
            stage=ConfigurationMigrationFailureStage.PRE_WRITE,
        )
        executor = MagicMock(return_value=result)
        controller = _controller(
            repository=repository,
            migration_preview=self._preview_service(preview_calls),
            migration_execute_root=executor,
        )
        controller.load_configuration()
        bound_preview = controller.migration_preview
        original = dict(controller.config)

        self.assertFalse(controller.confirm_configuration_migration())

        self.assertTrue(controller.migration_pending)
        self.assertIs(controller.migration_preview, bound_preview)
        self.assertEqual(controller.config, original)
        self.assertEqual(len(preview_calls), 1)
        self.assertFalse(controller.confirm_configuration_migration())
        self.assertIs(executor.call_args_list[1].args[0], bound_preview)
        self.assertEqual(len(preview_calls), 1)

    def test_confirm_rejects_overflowing_integer_before_execution(self):
        repository = MagicMock()
        repository.load.return_value = _upgradable_config()
        preview_calls = []
        executor = MagicMock()
        controller = _controller(
            repository=repository,
            migration_preview=self._preview_service(preview_calls),
            migration_execute_root=executor,
        )
        controller.load_configuration()
        bound_preview = controller.migration_preview
        original = dict(controller.config)

        self.assertFalse(
            controller.confirm_configuration_migration(
                confirm_power_reference=True,
                driver_max_input_power=10 ** 4000,
            )
        )

        executor.assert_not_called()
        self.assertTrue(controller.migration_pending)
        self.assertIs(controller.migration_preview, bound_preview)
        self.assertEqual(controller.config, original)
        self.assertEqual(len(preview_calls), 1)

    def test_snapshot_1_1_preview_defers_backfill_until_confirmation(self):
        document = _upgradable_config()
        snapshot = SimpleNamespace(
            display_name="快照",
            configuration_path=Path("configurations/快照/快照.json"),
            metadata_path=Path("configurations/快照/metadata.json"),
            is_template=False,
            rack_slots={"DP8B1519": 4},
        )
        snapshots = MagicMock()
        snapshots.load.return_value = document
        snapshots.list.return_value = (snapshot,)
        preview_calls = []
        loaded = MagicMock()
        persisted = MagicMock()
        changed = MagicMock()
        executor = MagicMock(
            return_value=self._result(ConfigurationMigrationResultStatus.SUCCEEDED)
        )
        controller = _controller(
            snapshots=snapshots,
            author=MagicMock(side_effect=lambda config: {**config, "schema_version": "1.2"}),
            loaded=loaded,
            persisted=persisted,
            changed=changed,
            migration_preview=self._preview_service(preview_calls),
            migration_execute_snapshot=executor,
        )
        page = _Page()
        controller.bind_test_config_page(page)
        original = {"old": True}
        controller.config = original
        page.config = original
        prepare = MagicMock()

        self.assertTrue(
            controller.load_named_configuration(
                snapshot.configuration_path, prepare_projection=prepare
            )
        )

        self.assertTrue(controller.migration_pending)
        self.assertIs(controller.config, original)
        self.assertIs(page.config, original)
        self.assertEqual(page.applied, [])
        prepare.assert_not_called()
        loaded.assert_not_called()
        persisted.assert_not_called()
        changed.assert_not_called()
        snapshots.save.assert_not_called()
        self.assertEqual(preview_calls[0][1], "snapshot")

        self.assertTrue(controller.confirm_configuration_migration())
        executor.assert_called_once()
        self.assertIs(executor.call_args.kwargs["snapshot"], snapshot)
        prepare.assert_called_once()
        self.assertEqual(controller.config["schema_version"], "1.2")
        self.assertFalse(controller.migration_pending)
        loaded.assert_called_once_with(None)
        persisted.assert_called_once_with()
        changed.assert_called_once_with()
        snapshots.save.assert_not_called()

    def test_template_1_1_snapshot_uses_existing_load_without_in_place_upgrade(self):
        document = _upgradable_config()
        snapshot = SimpleNamespace(
            display_name="Mock",
            configuration_path=Path("config.mock.json"),
            metadata_path=None,
            is_template=True,
            rack_slots=None,
        )
        snapshots = MagicMock()
        snapshots.load.return_value = document
        snapshots.list.return_value = (snapshot,)
        preview = MagicMock()
        executor = MagicMock()
        controller = _controller(
            snapshots=snapshots,
            migration_preview=preview,
            migration_execute_snapshot=executor,
            author=MagicMock(side_effect=lambda config: {**config, "schema_version": "1.2"}),
        )
        page = _Page()
        controller.bind_test_config_page(page)

        self.assertTrue(
            controller.load_named_configuration(snapshot.configuration_path)
        )

        self.assertFalse(controller.migration_pending)
        self.assertIsNone(controller.migration_preview)
        preview.assert_not_called()
        executor.assert_not_called()
        snapshots.save.assert_not_called()
        self.assertEqual(controller.config["schema_version"], "1.1")
        self.assertIs(page.config, controller.config)

    def test_partial_success_without_readable_document_still_reports_written(self):
        repository = MagicMock()
        repository.load.return_value = _upgradable_config()
        preview_calls = []
        result = self._result(
            ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
            stage=ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION,
        )
        executor = MagicMock(return_value=result)
        controller = _controller(
            repository=repository,
            migration_preview=self._preview_service(
                preview_calls, fail_on_candidate=True
            ),
            migration_execute_root=executor,
        )
        controller.load_configuration()
        old = dict(controller.config)

        self.assertTrue(
            controller.confirm_configuration_migration(
                confirm_power_reference=True
            )
        )

        self.assertFalse(controller.migration_pending)
        self.assertEqual(controller.config, old)
        self.assertIn("升级已写入但写后校验未通过，备份已保留", controller.migration_message)
        self.assertIn("无法重建升级后的草稿", controller.migration_message)
        self.assertNotIn("未写入", controller.migration_message)
        self.assertFalse(controller.confirm_configuration_migration())
        executor.assert_called_once()


if __name__ == "__main__":
    unittest.main()
