"""用户命名配置快照：名称规则、目录布局、覆盖语义与显式加载。"""

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import infrastructure.persistence.configuration_snapshot_repository as repository_module
from application.dto.configuration_snapshots import (
    MAX_CONFIGURATION_NAME_LENGTH,
    configuration_folder_name,
    validate_configuration_name,
)
from application.ports.gui_data_service import ConfigurationBackupError
from infrastructure.persistence.configuration_snapshot_repository import (
    FileConfigurationSnapshotRepository,
)


class ConfigurationNameTests(unittest.TestCase):
    def test_accepts_chinese_space_and_common_punctuation(self):
        self.assertEqual(validate_configuration_name("  功放 测试-01 "), "功放 测试-01")

    def test_rejects_empty_and_overlong_names(self):
        for value in ("", "   ", "\t"):
            with self.assertRaises(ValueError):
                validate_configuration_name(value)
        with self.assertRaises(ValueError):
            validate_configuration_name("配" * (MAX_CONFIGURATION_NAME_LENGTH + 1))

    def test_rejects_path_fragments_and_reserved_names(self):
        for value in ("..", "a/b", "a\\b", "C:name", "a*b", "CON", "lpt1.config"):
            with self.assertRaises(ValueError, msg=value):
                validate_configuration_name(value)

    def test_folder_name_appends_local_year_to_minute(self):
        name = configuration_folder_name(
            "功放测试", now=datetime(2026, 11, 14, 9, 5)
        )
        self.assertEqual(name, "功放测试_20261114_0905")


class ConfigurationSnapshotRepositoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "configurations"
        self.repository = FileConfigurationSnapshotRepository(self.root)

    def _document(self, frequency=2.4, schema="1.2"):
        return {
            "schema_version": schema,
            "test_frequencies": [frequency],
            "note": "现场配置",
        }

    def test_save_creates_dated_folder_with_named_configuration(self):
        snapshot = self.repository.save(
            "功放测试", self._document(), now=datetime(2026, 11, 14, 9, 5)
        )

        self.assertEqual(snapshot.directory.name, "功放测试_20261114_0905")
        self.assertEqual(snapshot.configuration_path.name, "功放测试.json")
        self.assertTrue(snapshot.configuration_path.is_file())
        self.assertEqual(
            json.loads(snapshot.configuration_path.read_text(encoding="utf-8")),
            self._document(),
        )
        metadata = json.loads(snapshot.metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(metadata["display_name"], "功放测试")
        self.assertEqual(metadata["configuration_file"], "功放测试.json")
        self.assertEqual(snapshot.saved_at, "2026-11-14T09:05:00Z")

    def test_same_name_overwrites_the_existing_folder(self):
        first = self.repository.save(
            "功放测试", self._document(), now=datetime(2026, 11, 14, 9, 5)
        )
        second = self.repository.save(
            "功放测试", self._document(3.5), now=datetime(2026, 11, 15, 18, 30)
        )

        self.assertEqual(second.directory, first.directory)
        folders = [path for path in self.root.iterdir() if path.is_dir()]
        self.assertEqual(folders, [first.directory])
        self.assertEqual(
            json.loads(second.configuration_path.read_text(encoding="utf-8")),
            self._document(3.5),
        )
        self.assertEqual(second.saved_at, "2026-11-15T18:30:00Z")

    def test_different_names_create_separate_folders(self):
        self.repository.save(
            "A", self._document(), now=datetime(2026, 11, 14, 9, 5)
        )
        self.repository.save(
            "B", self._document(), now=datetime(2026, 11, 14, 9, 6)
        )
        self.assertEqual(len(self.repository.list()), 2)

    def test_bundled_mock_template_is_listed_and_loadable(self):
        with tempfile.TemporaryDirectory() as directory:
            template = Path(directory) / "config.mock.json"
            document = self._document()
            template.write_text(json.dumps(document), encoding="utf-8")
            repository = FileConfigurationSnapshotRepository(
                Path(directory) / "configurations",
                bundled_mock_config=template,
            )

            snapshots = repository.list()

            self.assertEqual(len(snapshots), 1)
            self.assertEqual(snapshots[0].display_name, "Mock")
            self.assertTrue(snapshots[0].is_template)
            self.assertIsNone(snapshots[0].metadata_path)
            self.assertEqual(repository.load(template), document)

    def test_user_mock_snapshot_takes_precedence_over_bundled_template(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "configurations"
            template = Path(directory) / "config.mock.json"
            template.write_text("{}", encoding="utf-8")
            repository = FileConfigurationSnapshotRepository(
                root, bundled_mock_config=template
            )
            saved = repository.save("Mock", self._document())

            snapshots = repository.list()

            self.assertEqual(len(snapshots), 1)
            self.assertEqual(snapshots[0].configuration_path, saved.configuration_path)
            with self.assertRaises(ValueError):
                repository.load(Path(directory) / "other.json")

    def test_bundled_template_is_not_accepted_without_explicit_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            template = Path(directory) / "config.mock.json"
            template.write_text("{}", encoding="utf-8")

            with self.assertRaises(ValueError):
                self.repository.load(template)

    def test_load_round_trips_user_selected_file(self):
        snapshot = self.repository.save("功放测试", self._document())
        self.assertEqual(
            self.repository.load(snapshot.configuration_path), self._document()
        )

    def test_load_rejects_metadata_nested_and_outside_paths(self):
        snapshot = self.repository.save("功放测试", self._document())
        with self.assertRaises(ValueError):
            self.repository.load(snapshot.metadata_path)
        nested = snapshot.directory / "inputs" / "other.json"
        nested.parent.mkdir(parents=True)
        nested.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.repository.load(nested)
        outside = Path(tempfile.mkdtemp()) / "other.json"
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        outside.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.repository.load(outside)

    def test_load_rejects_an_unregistered_json_in_a_snapshot_folder(self):
        """快照目录里的任意 JSON 不是快照：必须由 metadata.json 登记。"""
        snapshot = self.repository.save("功放测试", self._document())
        rogue = snapshot.directory / "手工放进来的.json"
        rogue.write_text("{}", encoding="utf-8")

        with self.assertRaises(ValueError):
            self.repository.load(rogue)

    def test_failed_metadata_write_keeps_the_previous_generation(self):
        first = self.repository.save("功放测试", self._document())
        original = repository_module.write_json_atomic

        def fail_on_metadata(path, payload, **kwargs):
            if Path(path).name == "metadata.json":
                raise OSError("磁盘已满")
            return original(path, payload, **kwargs)

        with patch.object(
            repository_module, "write_json_atomic", side_effect=fail_on_metadata
        ):
            with self.assertRaises(OSError):
                self.repository.save("功放测试", self._document(3.5))

        # 失败的一代不能留下“新配置配旧元数据”，也不能留下暂存目录。
        self.assertEqual(
            json.loads(first.configuration_path.read_text(encoding="utf-8")),
            self._document(),
        )
        self.assertEqual(
            [item.configuration_path for item in self.repository.list()],
            [first.configuration_path],
        )
        self.assertEqual(
            [
                path.name
                for path in self.root.iterdir()
                if path.is_dir() and path.name.startswith(".")
            ],
            [],
        )

    def test_interrupted_directory_swap_is_recovered(self):
        """进程在“移走旧代、换上新代”之间中断时，下次访问要恢复旧代。"""
        snapshot = self.repository.save("功放测试", self._document())
        backup = self.root / f".{snapshot.directory.name}.backup-{'a' * 32}"
        snapshot.directory.rename(backup)
        self.assertFalse(snapshot.directory.exists())

        recovered = self.repository.list()

        self.assertEqual(
            [item.configuration_path for item in recovered],
            [snapshot.configuration_path],
        )
        self.assertTrue(snapshot.configuration_path.is_file())
        self.assertFalse(backup.exists())

    def test_list_sorts_by_saved_at_and_skips_broken_entries(self):
        older = self.repository.save(
            "旧配置", self._document(), now=datetime(2026, 11, 13, 8, 0)
        )
        newer = self.repository.save(
            "新配置", self._document(), now=datetime(2026, 11, 14, 9, 0)
        )
        broken = self.root / "坏配置_20261114_1000"
        broken.mkdir()
        (broken / "metadata.json").write_text("{不是 JSON", encoding="utf-8")

        self.assertEqual(
            [item.configuration_path for item in self.repository.list()],
            [newer.configuration_path, older.configuration_path],
        )

    def test_missing_root_lists_nothing(self):
        self.assertEqual(self.repository.list(), ())
        self.assertFalse(self.root.exists())

    def test_rack_slots_are_saved_in_metadata_not_in_the_configuration(self):
        snapshot = self.repository.save(
            "功放测试",
            self._document(),
            rack_slots={"DP8B1519": 4},
        )

        metadata = json.loads(snapshot.metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(metadata["rack_slots"], {"DP8B1519": 4})
        self.assertEqual(snapshot.rack_slots, {"DP8B1519": 4})
        self.assertEqual(
            json.loads(snapshot.configuration_path.read_text(encoding="utf-8")),
            self._document(),
            "排布只进元数据，不能污染正式配置文档",
        )
        self.assertEqual(self.repository.list()[0].rack_slots, {"DP8B1519": 4})

    def test_overwriting_without_rack_slots_clears_the_old_layout(self):
        self.repository.save("功放测试", self._document(), rack_slots={"PS1": 2})

        second = self.repository.save("功放测试", self._document(3.5))

        metadata = json.loads(second.metadata_path.read_text(encoding="utf-8"))
        self.assertNotIn("rack_slots", metadata)
        self.assertIsNone(second.rack_slots)
        self.assertIsNone(self.repository.list()[0].rack_slots)

    def test_invalid_rack_slots_do_not_make_the_snapshot_unloadable(self):
        snapshot = self.repository.save(
            "功放测试",
            self._document(),
            rack_slots={"PS1": 99, "PS2": "bad", "": 1, "PS3": True},
        )

        self.assertIsNone(snapshot.rack_slots)
        self.assertEqual(
            self.repository.load(snapshot.configuration_path), self._document()
        )

    def test_hand_edited_metadata_layout_is_sanitized_on_list(self):
        snapshot = self.repository.save("功放测试", self._document())
        metadata = json.loads(snapshot.metadata_path.read_text(encoding="utf-8"))
        metadata["rack_slots"] = {"PS1": 3, "PS2": -1, "PS3": "bad", "": 0}
        snapshot.metadata_path.write_text(
            json.dumps(metadata, ensure_ascii=False), encoding="utf-8"
        )

        self.assertEqual(self.repository.list()[0].rack_slots, {"PS1": 3})

    def _save_versioned(self, schema, *, now=None, frequency=2.4, rack_slots=None):
        return self.repository.save(
            "功放测试",
            self._document(frequency, schema=schema),
            rack_slots=rack_slots,
            now=now,
        )

    def _archive_directories(self):
        archive_root = self.root / ".archive"
        if not archive_root.exists():
            return []
        return sorted(path for path in archive_root.iterdir() if path.is_dir())

    def test_version_change_archives_old_snapshot_before_in_place_upgrade(self):
        moment = datetime(2026, 11, 14, 9, 5, tzinfo=repository_module.timezone.utc)
        first = self._save_versioned(
            "1.1", now=moment, rack_slots={"DP8B1519": 4}
        )
        old_configuration = first.configuration_path.read_bytes()
        old_metadata = first.metadata_path.read_bytes()

        second = self.repository.save(
            "功放测试",
            self._document(3.5, schema="1.2"),
            rack_slots={"DP8B1519": 4},
            now=moment,
        )

        self.assertEqual(second.directory, first.directory)
        self.assertEqual(second.display_name, "功放测试")
        self.assertEqual(
            json.loads(second.metadata_path.read_text(encoding="utf-8"))["rack_slots"],
            {"DP8B1519": 4},
        )
        self.assertEqual(
            json.loads(second.configuration_path.read_text(encoding="utf-8"))[
                "schema_version"
            ],
            "1.2",
        )
        self.assertEqual(self.repository.load(second.configuration_path)["schema_version"], "1.2")

        archived = self._archive_directories()
        self.assertEqual(len(archived), 1)
        self.assertRegex(archived[0].name, r"^功放测试_\d{8}T\d{6}Z$")
        self.assertNotIn(":", archived[0].name)
        self.assertEqual(
            (archived[0] / "功放测试.json").read_bytes(), old_configuration
        )
        self.assertEqual((archived[0] / "metadata.json").read_bytes(), old_metadata)

        # 归档不是普通快照：列表只保留原快照，归档 JSON 不能作为加载路径。
        self.assertEqual(
            [item.configuration_path for item in self.repository.list()],
            [second.configuration_path],
        )
        with self.assertRaises(ValueError):
            self.repository.load(archived[0] / "功放测试.json")

    def test_same_version_overwrite_does_not_create_archive(self):
        first = self._save_versioned("1.2")
        second = self._save_versioned("1.2", frequency=3.5)

        self.assertEqual(second.directory, first.directory)
        self.assertEqual(self._archive_directories(), [])
        self.assertFalse((self.root / ".archive").exists())

    def test_unreadable_existing_configuration_is_archived_before_overwrite(self):
        first = self._save_versioned("1.1")
        first.configuration_path.write_text("{不是 JSON", encoding="utf-8")
        corrupt_bytes = first.configuration_path.read_bytes()

        second = self._save_versioned("1.2", frequency=3.5)

        archived = self._archive_directories()
        self.assertEqual(len(archived), 1)
        self.assertEqual(
            (archived[0] / "功放测试.json").read_bytes(), corrupt_bytes
        )
        self.assertEqual(
            self.repository.load(second.configuration_path)["schema_version"], "1.2"
        )

    def test_archive_copy_failure_aborts_before_staging_and_keeps_old_snapshot(self):
        first = self._save_versioned("1.1")
        old_configuration = first.configuration_path.read_bytes()
        old_metadata = first.metadata_path.read_bytes()

        with patch.object(
            repository_module.shutil,
            "copy2",
            side_effect=OSError("归档磁盘已满"),
        ):
            with self.assertRaises(ConfigurationBackupError):
                self._save_versioned("1.2", frequency=3.5)

        self.assertEqual(first.configuration_path.read_bytes(), old_configuration)
        self.assertEqual(first.metadata_path.read_bytes(), old_metadata)
        self.assertEqual(
            [item.configuration_path for item in self.repository.list()],
            [first.configuration_path],
        )
        self.assertEqual(self._archive_directories(), [])
        self.assertFalse((self.root / ".archive").exists())
        leftover = [
            path.name
            for path in self.root.iterdir()
            if path.is_dir() and path.name.startswith(".")
        ]
        self.assertEqual(leftover, [])

    def test_archive_name_collision_does_not_overwrite_existing_archive_or_snapshot(self):
        moment = datetime(2026, 11, 14, 9, 5, tzinfo=repository_module.timezone.utc)
        first = self._save_versioned("1.1", now=moment)
        old_configuration = first.configuration_path.read_bytes()
        archive_root = self.root / ".archive"
        existing_archive = archive_root / "功放测试_20261114T090500Z"
        existing_archive.mkdir(parents=True)
        sentinel = existing_archive / "existing.json"
        sentinel.write_text("上一代归档", encoding="utf-8")

        with self.assertRaises(ConfigurationBackupError) as caught:
            self._save_versioned("1.2", now=moment, frequency=3.5)

        self.assertIn("拒绝覆盖既有归档", str(caught.exception))
        self.assertEqual(first.configuration_path.read_bytes(), old_configuration)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "上一代归档")
        self.assertEqual(sorted(existing_archive.iterdir()), [sentinel])
        self.assertEqual(
            [item.configuration_path for item in self.repository.list()],
            [first.configuration_path],
        )

    def test_commit_replace_failure_restores_old_snapshot_and_keeps_archive(self):
        first = self._save_versioned("1.1")
        old_configuration = first.configuration_path.read_bytes()
        real_replace = repository_module.os.replace
        staging_prefix = f".{first.directory.name}.staging-"

        def fail_commit(source, destination):
            if (
                Path(source).name.startswith(staging_prefix)
                and Path(destination) == first.directory
            ):
                raise OSError("提交替换失败")
            return real_replace(source, destination)

        with patch.object(
            repository_module.os, "replace", side_effect=fail_commit
        ):
            with self.assertRaises(OSError) as caught:
                self._save_versioned("1.2", frequency=3.5)

        self.assertNotIsInstance(caught.exception, ConfigurationBackupError)
        self.assertEqual(first.configuration_path.read_bytes(), old_configuration)
        self.assertEqual(
            self.repository.load(first.configuration_path)["schema_version"], "1.1"
        )
        archived = self._archive_directories()
        self.assertEqual(len(archived), 1)
        self.assertEqual(
            (archived[0] / "功放测试.json").read_bytes(), old_configuration
        )
        self.assertEqual(
            [item.configuration_path for item in self.repository.list()],
            [first.configuration_path],
        )

    def test_recovery_never_removes_the_archive_directory(self):
        first = self._save_versioned("1.1")
        self._save_versioned("1.2", frequency=3.5)
        archived = self._archive_directories()
        self.assertEqual(len(archived), 1)
        archived_files = sorted(path.name for path in archived[0].iterdir())

        self.repository.list()
        self.repository.load(first.configuration_path)

        self.assertEqual(self._archive_directories(), archived)
        self.assertEqual(
            sorted(path.name for path in archived[0].iterdir()), archived_files
        )
