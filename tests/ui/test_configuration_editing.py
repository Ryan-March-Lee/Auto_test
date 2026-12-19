"""PG-04 D3/D4：配置读取、共享草稿与持久化控制器的独立契约。"""

import ast
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

from application.configuration_authoring import classify_configuration_version
from application.errors import ConfigurationError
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
        "schema_version": "1.1",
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
    author=None,
):
    return ConfigurationEditingController(
        repository if repository is not None else MagicMock(),
        configuration_provider=provider,
        configuration_template=template,
        configuration_snapshots=snapshots,
        configuration_author=author
        or (lambda config: {**config, "schema_version": "1.2"}),
        configuration_version_classifier=classifier or classify_configuration_version,
        read_only_reason=read_only or (lambda: None),
        simulation_active=lambda: simulation,
        log=lambda _message: None,
        warn=lambda _title, _message: None,
        configuration_changed=changed,
        configuration_persisted=persisted,
        configuration_loaded=loaded,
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
            )
        with self.assertRaises(TypeError):
            ConfigurationEditingController(
                MagicMock(),
                configuration_version_classifier=object(),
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
        document = _saveable_config()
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

    def test_named_snapshot_with_formal_section_without_version_uses_classification_message(self):
        snapshots = MagicMock()
        snapshots.load.return_value = {"run_mapping": {}, "test_frequencies": [2.4]}
        warnings = []
        controller = ConfigurationEditingController(
            MagicMock(),
            configuration_snapshots=snapshots,
            configuration_version_classifier=classify_configuration_version,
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


if __name__ == "__main__":
    unittest.main()
