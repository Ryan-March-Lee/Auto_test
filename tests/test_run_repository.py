"""运行目录仓储测试：创建运行、原子写入、文件登记、校验和运行枚举。"""

import ast
import hashlib
import inspect
import json
import sqlite3
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


from application.dto.resume import (
    CreateResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
)
from application.dto.run_deletion import RunDeletionFailure, RunDeletionOutcome
from application.ports.run_repository import RunRepositoryBusyError
from application.run_history_service import RunHistoryService
from domain.resume.models import (
    AttemptOutcome,
    AttemptRecord,
    PlannedMeasurementGrid,
    StageTaskIdentity,
    TASK_SCOPED_TABLES,
)
from domain.run.models import (
    CABLE_LOSS_INPUT_PATH,
    MANIFEST_FILENAME,
    MANIFEST_SCHEMA_VERSION,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    FileReference,
    RunStatus,
    StageStatus,
    default_manifest,
)
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence import run_repository as run_repository_module
from infrastructure.persistence.operation_log import iter_operations
from infrastructure.persistence.run_coordinator import run_lock_identity
from infrastructure.persistence.run_deletion import FileRunDeletion
from infrastructure.persistence.run_directory import file_sha256
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore


RUN_ID = "20261022T153000Z_a1b2c3d4"
OTHER_ID = "20261022T160000Z_deadbeef"
CREATED_AT = datetime(2026, 10, 22, 15, 30, tzinfo=timezone.utc)
STARTED_AT = datetime(2026, 10, 22, 15, 32, tzinfo=timezone.utc)
FINISHED_AT = datetime(2026, 10, 22, 15, 40, tzinfo=timezone.utc)

CONFIG = {
    "test_plan": {"name": "demo", "frequency_range": [900, 1000]},
    "driver_mode": False,
}


class CreateRunTests(unittest.TestCase):
    def _repository(self, directory) -> RunRepository:
        return RunRepository(Path(directory) / "runs")

    def test_create_run_writes_the_directory_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)
            layout, manifest = repository.create_run(
                CONFIG,
                run_id=RUN_ID,
                software_version="test-runner",
                notes="现场调试",
                product_name="PA-100",
                now=CREATED_AT,
            )

            self.assertEqual(layout.run_directory, repository.root / RUN_ID)
            self.assertTrue(layout.inputs_dir.is_dir())
            self.assertTrue(layout.results_dir.is_dir())
            self.assertTrue(layout.artifacts_dir.is_dir())
            self.assertTrue(layout.manifest_path.is_file())
            self.assertTrue(layout.config_path.is_file())
            self.assertEqual(json.loads(layout.config_path.read_text(encoding="utf-8")), CONFIG)

            self.assertEqual(manifest.status, RunStatus.CREATED)
            self.assertEqual(manifest.created_at, "2026-10-22T15:30:00Z")
            self.assertEqual(manifest.software_version, "test-runner")
            self.assertEqual(manifest.notes, "现场调试")
            self.assertEqual(manifest.product_name, "PA-100")
            self.assertTrue(all(item.status is StageStatus.PENDING for item in manifest.stages.values()))

            self.assertIsNotNone(manifest.config)
            self.assertEqual(manifest.config.path, "config.json")
            self.assertEqual(manifest.config.sha256, file_sha256(layout.config_path))
            self.assertEqual(manifest.config.size_bytes, layout.config_path.stat().st_size)

    def test_create_run_round_trips_through_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)
            layout, manifest = repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)
            self.assertEqual(repository.load_manifest(RUN_ID), manifest)
            self.assertEqual(repository.read_config(RUN_ID), CONFIG)
            payload = json.loads(layout.manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["config"]["path"], "config.json")
            self.assertEqual(payload["schema_version"], MANIFEST_SCHEMA_VERSION)

    def test_create_run_requires_a_config_mapping(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)
            with self.assertRaises(ValueError):
                repository.create_run(["not", "a", "mapping"], run_id=RUN_ID, now=CREATED_AT)
            self.assertFalse((repository.root / RUN_ID).exists())

    def test_creating_an_existing_run_never_overwrites_it(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)
            layout, _ = repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)
            marker = layout.results_dir / "amplifier_measurement.json"
            marker.write_text('{"kept": true}', encoding="utf-8")

            with self.assertRaises(FileExistsError):
                repository.create_run({"other": True}, run_id=RUN_ID, now=CREATED_AT)

            self.assertEqual(json.loads(marker.read_text(encoding="utf-8")), {"kept": True})
            self.assertEqual(repository.read_config(RUN_ID), CONFIG)

    def test_generated_run_id_is_unique_and_path_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)
            first_layout, first_manifest = repository.create_run(CONFIG, now=CREATED_AT)
            second_layout, _ = repository.create_run(CONFIG, now=CREATED_AT)
            self.assertNotEqual(first_layout.run_id, second_layout.run_id)
            self.assertRegex(first_layout.run_id, r"^\d{8}T\d{6}Z_[0-9a-f]{8}$")
            self.assertEqual(first_manifest.run_id, first_layout.run_id)
            self.assertIn(first_layout.run_id, repository.list_run_ids())

    def test_default_software_version_comes_from_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)
            _, manifest = repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)
            self.assertTrue(manifest.software_version.startswith("python-"))

    def test_failed_config_write_cleans_the_partial_run(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)
            with patch(
                "infrastructure.persistence.run_repository.write_json_atomic",
                side_effect=OSError("磁盘写入失败"),
            ):
                with self.assertRaises(OSError):
                    repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)
            self.assertFalse((repository.root / RUN_ID).exists())

    def test_concurrent_create_of_same_run_id_builds_one_valid_run(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = self._repository(directory)

            def attempt(config):
                try:
                    repository.create_run(config, run_id=RUN_ID, now=CREATED_AT)
                    return "created"
                except FileExistsError:
                    return "exists"

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(attempt, [CONFIG] * 8))

            self.assertEqual(results.count("created"), 1)
            self.assertEqual(results.count("exists"), 7)
            self.assertTrue(repository.run_exists(RUN_ID))
            manifest = repository.load_manifest(RUN_ID)
            self.assertEqual(manifest.run_id, RUN_ID)
            self.assertEqual(repository.read_config(RUN_ID), CONFIG)
            payload = json.loads(
                (repository.root / RUN_ID / MANIFEST_FILENAME).read_text(encoding="utf-8")
            )
            self.assertEqual(payload["run_id"], RUN_ID)


class RunExistenceTests(unittest.TestCase):
    def test_read_operations_require_an_existing_run(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory))
            reference = FileReference(path="results/a.json")
            for operation in (
                lambda: repository.load_manifest(RUN_ID),
                lambda: repository.read_config(RUN_ID),
                lambda: repository.register_file(RUN_ID, "results/a.json"),
                lambda: repository.verify_file(RUN_ID, reference),
            ):
                with self.assertRaises(FileNotFoundError):
                    operation()
            self.assertFalse((Path(directory) / RUN_ID).exists())
            self.assertFalse(repository.run_exists(RUN_ID))

    def test_update_manifest_never_creates_a_ghost_run(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory))
            manifest = default_manifest(RUN_ID, created_at="2026-10-22T15:30:00Z")
            with self.assertRaises(FileNotFoundError):
                repository.update_manifest(RUN_ID, manifest)
            self.assertFalse((Path(directory) / RUN_ID).exists())

    def test_incomplete_run_is_reported_as_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory))
            layout, _ = repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)
            layout.config_path.unlink()
            self.assertFalse(repository.run_exists(RUN_ID))
            with self.assertRaises(FileNotFoundError):
                repository.load_manifest(RUN_ID)
            with self.assertRaises(FileNotFoundError):
                repository.read_config(RUN_ID)


class ManifestWriteTests(unittest.TestCase):
    def test_update_manifest_rejects_mismatched_run_id(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory))
            _, manifest = repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)
            repository.create_run(CONFIG, run_id=OTHER_ID, now=CREATED_AT)

            with self.assertRaises(ValueError):
                repository.update_manifest(OTHER_ID, manifest)
            with self.assertRaises(TypeError):
                repository.update_manifest(RUN_ID, {"run_id": RUN_ID})
            self.assertEqual(repository.load_manifest(RUN_ID), manifest)

    def test_interrupted_manifest_write_keeps_previous_file(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory))
            layout, _ = repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)
            before = layout.manifest_path.read_text(encoding="utf-8")
            running = repository.load_manifest(RUN_ID)
            baseline = running
            running = running.with_status(RunStatus.RUNNING, now=STARTED_AT)

            with patch(
                "infrastructure.filesystem.atomic_json.os.replace",
                side_effect=OSError("替换失败"),
            ):
                with self.assertRaises(OSError):
                    repository.update_manifest(RUN_ID, running, baseline=baseline)

            self.assertEqual(layout.manifest_path.read_text(encoding="utf-8"), before)
            self.assertEqual(list(layout.run_directory.glob(".*.tmp")), [])

    def test_failed_register_keeps_file_and_previous_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory))
            layout, _ = repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)
            result = layout.results_dir / "amplifier_measurement.json"
            result.write_text('{"ok": true}', encoding="utf-8")
            before = layout.manifest_path.read_text(encoding="utf-8")

            with patch(
                "infrastructure.persistence.run_repository.save_run_manifest",
                side_effect=OSError("manifest 写入失败"),
            ):
                with self.assertRaises(OSError):
                    repository.register_file(RUN_ID, result)

            self.assertTrue(result.is_file(), "文件已完成，不应被回滚")
            self.assertEqual(layout.manifest_path.read_text(encoding="utf-8"), before)
            self.assertEqual(repository.load_manifest(RUN_ID).outputs, ())

    def test_manifest_records_stage_status_and_file_checksum(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory))
            layout, _ = repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)
            cable_loss_file = layout.inputs_dir / "cable_loss.json"
            cable_loss_file.write_text('{"loss_db": 1.5}', encoding="utf-8")
            reference = repository.register_file(
                RUN_ID, cable_loss_file, stage=STAGE_CABLE_LOSS, now=STARTED_AT
            )

            baseline = repository.load_manifest(RUN_ID)
            running = (
                baseline
                .with_status(RunStatus.RUNNING, now=STARTED_AT)
                .transition_stage(STAGE_CABLE_LOSS, StageStatus.RUNNING, now=STARTED_AT)
            )
            repository.update_manifest(RUN_ID, running, baseline=baseline, now=STARTED_AT)
            baseline = repository.load_manifest(RUN_ID)
            completed = baseline.transition_stage(
                STAGE_CABLE_LOSS,
                StageStatus.COMPLETED,
                now=FINISHED_AT,
                result=CABLE_LOSS_INPUT_PATH,
            )
            repository.update_manifest(RUN_ID, completed, baseline=baseline, now=FINISHED_AT)

            loaded = repository.load_manifest(RUN_ID)
            self.assertEqual(loaded.status, RunStatus.RUNNING)
            self.assertEqual(loaded.stage(STAGE_CABLE_LOSS).status, StageStatus.COMPLETED)
            self.assertEqual(loaded.stage(STAGE_CABLE_LOSS).result, CABLE_LOSS_INPUT_PATH)
            self.assertEqual(loaded.inputs, (reference,))
            self.assertEqual(reference.sha256, file_sha256(cable_loss_file))
            self.assertEqual(loaded.updated_at, "2026-10-22T15:40:00Z")


class RegisterFileTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.repository = RunRepository(Path(self._temporary.name) / "runs")
        self.layout, _ = self.repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)

    def test_register_file_records_inputs_and_outputs(self):
        cable_loss = self.layout.inputs_dir / "cable_loss.json"
        cable_loss.write_text('{"loss_db": 1.5}', encoding="utf-8")
        result = self.layout.results_dir / "amplifier_measurement.json"
        result.write_text('{"run_id": "%s"}' % RUN_ID, encoding="utf-8")

        input_reference = self.repository.register_file(RUN_ID, cable_loss, now=STARTED_AT)
        output_reference = self.repository.register_file(
            RUN_ID, result, stage=STAGE_AMPLIFIER, now=FINISHED_AT
        )

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.inputs, (input_reference,))
        self.assertEqual(manifest.outputs, (output_reference,))
        self.assertEqual(input_reference.path, "inputs/cable_loss.json")
        self.assertEqual(output_reference.path, "results/amplifier_measurement.json")
        self.assertEqual(input_reference.created_at, "2026-10-22T15:32:00Z")
        self.assertEqual(output_reference.sha256, file_sha256(result))
        self.assertEqual(output_reference.size_bytes, result.stat().st_size)

    def test_register_file_accepts_run_relative_paths(self):
        (self.layout.inputs_dir / "cable_loss.json").write_text("{}", encoding="utf-8")
        (self.layout.results_dir / "amplifier_measurement.json").write_text("{}", encoding="utf-8")

        input_reference = self.repository.register_file(RUN_ID, "inputs/cable_loss.json")
        output_reference = self.repository.register_file(RUN_ID, "results/amplifier_measurement.json")

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.inputs, (input_reference,))
        self.assertEqual(manifest.outputs, (output_reference,))

    def test_register_file_rejects_paths_outside_the_run(self):
        outside = self.repository.root / "outside.json"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("{}", encoding="utf-8")

        with self.assertRaises(ValueError):
            self.repository.register_file(RUN_ID, "../outside.json")
        with self.assertRaises(ValueError):
            self.repository.register_file(RUN_ID, outside)
        with self.assertRaises(ValueError):
            self.repository.register_file(RUN_ID, self.layout.config_path)

    def test_register_file_rejects_missing_files(self):
        with self.assertRaises(FileNotFoundError):
            self.repository.register_file(RUN_ID, "results/missing.json")
        with self.assertRaises(FileNotFoundError):
            self.repository.register_file(RUN_ID, self.layout.results_dir / "missing.json")

    def test_register_file_overwrites_same_path_reference(self):
        result = self.layout.results_dir / "amplifier_measurement.json"
        result.write_text('{"version": 1}', encoding="utf-8")
        self.repository.register_file(RUN_ID, result)
        result.write_text('{"version": 2, "extra": true}', encoding="utf-8")
        reference = self.repository.register_file(RUN_ID, result)

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(len(manifest.outputs), 1)
        self.assertEqual(manifest.outputs[0], reference)
        self.assertEqual(reference.sha256, file_sha256(result))

    def test_write_run_json_refuses_to_overwrite_existing_file(self):
        target = self.layout.results_dir / "amplifier_measurement.json"
        self.repository.write_run_json(
            RUN_ID, "results/amplifier_measurement.json", {"version": 1}
        )

        with self.assertRaises(FileExistsError):
            self.repository.write_run_json(
                RUN_ID, "results/amplifier_measurement.json", {"version": 2}
            )

        self.assertEqual(
            json.loads(target.read_text(encoding="utf-8"))["version"], 1
        )

    def test_write_run_json_allows_explicit_overwrite(self):
        target = self.layout.results_dir / "amplifier_measurement.json"
        self.repository.write_run_json(
            RUN_ID, "results/amplifier_measurement.json", {"version": 1}
        )
        self.repository.write_run_json(
            RUN_ID,
            "results/amplifier_measurement.json",
            {"version": 2},
            overwrite=True,
        )

        self.assertEqual(
            json.loads(target.read_text(encoding="utf-8"))["version"], 2
        )


class VerifyFileTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.repository = RunRepository(Path(self._temporary.name) / "runs")
        self.layout, _ = self.repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)

    def test_read_config_verifies_recorded_checksum(self):
        self.assertEqual(self.repository.read_config(RUN_ID), CONFIG)

        self.layout.config_path.write_text('{"tampered": true}', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.repository.read_config(RUN_ID)
        self.assertEqual(self.repository.read_config(RUN_ID, verify=False), {"tampered": True})

    def test_read_config_rejects_snapshot_removed_after_creation(self):
        self.layout.config_path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.repository.read_config(RUN_ID)

    def test_read_run_json_returns_a_registered_input(self):
        self.repository.write_run_json(
            RUN_ID, "inputs/hardware_config.json", {"hardware": {"sg": "sim::sg"}}
        )
        self.repository.register_file(RUN_ID, "inputs/hardware_config.json")

        self.assertEqual(
            self.repository.read_run_json(RUN_ID, "inputs/hardware_config.json"),
            {"hardware": {"sg": "sim::sg"}},
        )

    def test_read_run_json_rejects_unregistered_file(self):
        self.repository.write_run_json(RUN_ID, "inputs/unregistered.json", {"x": 1})

        with self.assertRaises(ValueError):
            self.repository.read_run_json(RUN_ID, "inputs/unregistered.json")

    def test_read_run_json_rejects_tampered_file(self):
        target = self.layout.inputs_dir / "hardware_config.json"
        self.repository.write_run_json(
            RUN_ID, "inputs/hardware_config.json", {"hardware": {"sg": "sim::sg"}}
        )
        self.repository.register_file(RUN_ID, "inputs/hardware_config.json")

        target.write_text('{"hardware": {"sg": "tampered"}}', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.repository.read_run_json(RUN_ID, "inputs/hardware_config.json")
        self.assertEqual(
            self.repository.read_run_json(
                RUN_ID, "inputs/hardware_config.json", verify=False
            ),
            {"hardware": {"sg": "tampered"}},
        )

    def test_read_run_json_parses_the_same_bytes_it_verified(self):
        target = self.layout.inputs_dir / "hardware_config.json"
        self.repository.write_run_json(
            RUN_ID, "inputs/hardware_config.json", {"hardware": {"sg": "sim::sg"}}
        )
        self.repository.register_file(RUN_ID, "inputs/hardware_config.json")
        original_read_bytes = Path.read_bytes
        reads = []

        def read_then_replace(path):
            payload = original_read_bytes(path)
            if path == target:
                reads.append(payload)
                path.write_text('{"hardware": {"sg": "tampered"}}', encoding="utf-8")
            return payload

        with patch.object(Path, "read_bytes", read_then_replace):
            result = self.repository.read_run_json(RUN_ID, "inputs/hardware_config.json")

        self.assertEqual(len(reads), 1)
        self.assertEqual(result, {"hardware": {"sg": "sim::sg"}})
        self.assertEqual(
            json.loads(target.read_text(encoding="utf-8")),
            {"hardware": {"sg": "tampered"}},
        )

    def test_read_run_json_rejects_paths_outside_the_run(self):
        with self.assertRaises(ValueError):
            self.repository.read_run_json(RUN_ID, "../outside.json")

    def test_verify_manifest_files_detects_tampering_and_removal(self):
        cable_loss = self.layout.inputs_dir / "cable_loss.json"
        cable_loss.write_text('{"loss_db": 1.5}', encoding="utf-8")
        result = self.layout.results_dir / "amplifier_measurement.json"
        result.write_text('{"ok": true}', encoding="utf-8")
        self.repository.register_file(RUN_ID, cable_loss)
        self.repository.register_file(RUN_ID, result)

        self.repository.verify_manifest_files(RUN_ID)

        cable_loss.write_text('{"loss_db": 9.9}', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.repository.verify_manifest_files(RUN_ID)

        cable_loss.write_text('{"loss_db": 1.5}', encoding="utf-8")
        result.unlink()
        with self.assertRaises(FileNotFoundError):
            self.repository.verify_manifest_files(RUN_ID)

    def test_verify_file_rejects_symlink_escape(self):
        outside = self.repository.root / "outside.json"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("{}", encoding="utf-8")
        link = self.layout.results_dir / "link.json"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("当前环境不支持创建符号链接")
        with self.assertRaises(ValueError):
            self.repository.verify_file(RUN_ID, FileReference(path="results/link.json"))


class DiscardRunTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.repository = RunRepository(Path(self._temporary.name) / "runs")
        self.layout, _ = self.repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)
        self.other_layout, _ = self.repository.create_run(CONFIG, run_id=OTHER_ID, now=CREATED_AT)
        other_result = self.other_layout.results_dir / "amplifier_measurement.json"
        other_result.write_text('{"kept": true}', encoding="utf-8")
        self.other_reference = self.repository.register_file(OTHER_ID, other_result, now=STARTED_AT)

    def _other_run_digest(self) -> tuple:
        """逐文件记录另一个运行的相对路径与 SHA-256，用于比较删除前后是否变化。"""
        return tuple(
            sorted(
                (
                    path.relative_to(self.other_layout.run_directory).as_posix(),
                    file_sha256(path),
                )
                for path in self.other_layout.run_directory.rglob("*")
                if path.is_file()
            )
        )

    def test_discard_run_removes_only_target_run(self):
        before = self._other_run_digest()

        result = self.repository.discard_run(RUN_ID)

        self.assertEqual(result, RUN_ID)
        self.assertFalse(self.layout.run_directory.exists())
        self.assertFalse(self.repository.run_exists(RUN_ID))
        self.assertNotIn(RUN_ID, self.repository.list_run_ids())
        self.assertTrue(self.repository.run_exists(OTHER_ID))
        self.assertIn(OTHER_ID, self.repository.list_run_ids())
        self.assertEqual(self._other_run_digest(), before)
        self.repository.verify_file(OTHER_ID, self.other_reference)

    def test_discard_run_removes_registered_files_and_manifest(self):
        result_file = self.layout.results_dir / "amplifier_measurement.json"
        result_file.write_text('{"ok": true}', encoding="utf-8")
        self.repository.register_file(RUN_ID, result_file, now=STARTED_AT)

        self.repository.discard_run(RUN_ID)

        self.assertFalse(self.layout.run_directory.exists())

    def test_discard_run_is_idempotent(self):
        self.repository.discard_run(RUN_ID)
        self.assertEqual(self.repository.discard_run(RUN_ID), RUN_ID)
        self.assertFalse(self.layout.run_directory.exists())

        missing_id = "20261022T190000Z_deadbeef"
        self.assertEqual(self.repository.discard_run(missing_id), missing_id)
        self.assertNotIn(missing_id, self.repository.list_run_ids())

    def test_discard_run_tolerates_missing_root(self):
        empty = RunRepository(Path(self._temporary.name) / "missing" / "runs")
        self.assertEqual(empty.discard_run(RUN_ID), RUN_ID)

    def test_discard_run_rejects_invalid_run_id(self):
        for invalid in ("../escape", "..", "a/b", "", "with space", "nested/../.."):
            with self.assertRaises(ValueError):
                self.repository.discard_run(invalid)
        self.assertTrue(self.repository.run_exists(RUN_ID))
        self.assertTrue(self.repository.run_exists(OTHER_ID))
        self.assertFalse((self.repository.root / ".." / "escape").exists())

    def test_discard_run_rejects_plain_file_at_run_path(self):
        before = self._other_run_digest()
        stray_id = "20261022T200000Z_deadbeef"
        stray = self.repository.root / stray_id
        stray.write_text("not a run", encoding="utf-8")

        with self.assertRaises(NotADirectoryError):
            self.repository.discard_run(stray_id)

        self.assertTrue(stray.is_file())
        self.assertEqual(stray.read_text(encoding="utf-8"), "not a run")
        self.assertTrue(self.repository.run_exists(RUN_ID))
        self.assertTrue(self.repository.run_exists(OTHER_ID))
        self.assertEqual(self._other_run_digest(), before)

    def test_discard_run_rejects_symlink_at_run_path(self):
        before = self._other_run_digest()
        linked_id = "20261022T210000Z_deadbeef"
        link = self.repository.root / linked_id
        try:
            link.symlink_to(self.other_layout.run_directory, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("当前环境不支持创建符号链接")

        with self.assertRaises(ValueError):
            self.repository.discard_run(linked_id)

        self.assertTrue(link.is_symlink())
        self.assertTrue(self.repository.run_exists(OTHER_ID))
        self.assertTrue(self.repository.run_exists(RUN_ID))
        self.assertEqual(self._other_run_digest(), before)

    def test_discard_run_records_extended_inventory_and_session_lock_is_fixed(self):
        from infrastructure.persistence.resume_session_lock import (
            session_lock_path,
        )
        from infrastructure.persistence.run_coordinator import run_lock_identity
        from infrastructure.persistence.operation_log import iter_operations

        result_file = self.layout.results_dir / "result.json"
        result_file.write_text('{"ok": true}', encoding="utf-8")
        self.repository.register_file(RUN_ID, result_file)
        session_file = self.layout.run_directory / "session-record.json"
        session_file.write_text('{"attempt": 1}', encoding="utf-8")

        fixed_lock = session_lock_path(self.repository.root, RUN_ID)
        run_identity = run_lock_identity(self.repository.root, RUN_ID)
        self.assertEqual(
            fixed_lock,
            run_identity.control_directory / "sessions" / f"{run_identity.digest}.lock",
        )

        self.repository.discard_run(RUN_ID)

        intent_records = [
            record
            for _path, record in iter_operations(run_identity)
            if record["event"] == "run_delete_intent"
        ]
        self.assertEqual(len(intent_records), 1)
        details = intent_records[0]["details"]
        self.assertEqual(details["protocol"], "pg01-run-deletion-v2")
        inventory = details["inventory"]
        self.assertEqual(inventory["container_run_id"], RUN_ID)
        listed_paths = {item["path"] for item in inventory["entries"]}
        self.assertIn("config.json", listed_paths)
        self.assertIn("manifest.json", listed_paths)
        self.assertIn("results/result.json", listed_paths)
        self.assertIn("session-record.json", listed_paths)
        self.assertTrue(inventory["resume_store"]["relative_path"].endswith("resume.sqlite3"))
        self.assertEqual(len(inventory["resume_companions"]), 3)
        self.assertTrue(fixed_lock.exists(), "删除过程取得的会话锁文件保留不删除")
        self.assertFalse(self.repository.is_session_active(RUN_ID))

    def test_discard_run_rejected_while_session_guard_held_by_other_thread(self):
        import threading

        from infrastructure.persistence.resume_session_lock import hold_session_lock
        from application.ports.run_repository import RunRepositoryBusyError

        held = threading.Event()
        release = threading.Event()

        def holder():
            with hold_session_lock(self.repository.root, RUN_ID):
                held.set()
                release.wait(timeout=5.0)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(held.wait(timeout=5.0))
            with self.assertRaises((ValueError, RunRepositoryBusyError)):
                self.repository.discard_run(RUN_ID)
            self.assertTrue(self.layout.run_directory.is_dir())
            self.assertFalse(self.repository.is_session_active(OTHER_ID))
        finally:
            release.set()
            worker.join(timeout=5.0)


class RepositoryRootTests(unittest.TestCase):
    def test_root_defaults_to_result_directory_runs(self):
        paths = PathService(Path("C:/pa-auto-test-root"))
        repository = RunRepository(paths=paths)
        self.assertEqual(repository.root, paths.test_results_dir / "runs")

    def test_list_run_ids_is_empty_for_missing_root(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory) / "missing" / "runs")
            self.assertEqual(repository.list_run_ids(), ())

    def test_list_run_ids_filters_invalid_and_broken_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory) / "runs")
            repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)
            root = repository.root

            (root / "cache").mkdir()  # 合法名但缺少 manifest
            (root / "20261022T170000Z_deadbeef").mkdir()
            (root / "20261022T170000Z_deadbeef" / MANIFEST_FILENAME).write_text(
                "{ not json", encoding="utf-8"
            )
            mismatch = root / "20261022T180000Z_deadbeef"
            mismatch.mkdir()
            mismatched_manifest = default_manifest(OTHER_ID, created_at="2026-10-22T15:30:00Z")
            (mismatch / MANIFEST_FILENAME).write_text(
                json.dumps(mismatched_manifest.to_dict()), encoding="utf-8"
            )

            self.assertEqual(repository.list_run_ids(), (RUN_ID,))
            self.assertEqual(
                set(repository.list_run_ids(include_invalid=True)),
                {
                    RUN_ID,
                    "cache",
                    "20261022T170000Z_deadbeef",
                    "20261022T180000Z_deadbeef",
                },
            )


def _resume_task_request(run_id: str, stage: str, created_at: str = "2026-12-24T10:00:00Z"):
    identity = StageTaskIdentity.create(run_id, stage)
    sid = identity.stage_task_id
    if stage == "cable_loss":
        grid = PlannedMeasurementGrid(
            stage_task_id=sid, stage=stage, frequencies=(1.0, 2.0), paths=("path1",)
        )
    elif stage == "driver_mapping":
        grid = PlannedMeasurementGrid(
            stage_task_id=sid,
            stage=stage,
            frequencies=(1.0, 2.0),
            target_inputs_dbm=(-20.0, -10.0),
        )
    else:
        grid = PlannedMeasurementGrid(
            stage_task_id=sid,
            stage=stage,
            frequencies=(1.0, 2.0),
            power_points_dbm=(-5.0, 0.0),
        )
    return CreateResumeTaskRequest(
        identity=identity,
        grid=grid,
        created_at=created_at,
        frozen_documents=(
            FrozenDocument(
                stage_task_id=sid,
                kind=FrozenDocumentKind.CONFIG,
                schema_version="stage-config/1.0",
                body=b'{"run_config": {}, "hardware_config": {}}',
            ),
        ),
    )


def _assert_inventory_sql_consistent(test_case: unittest.TestCase, inventory: dict) -> None:
    stage_task_ids = inventory["stage_task_ids"]
    row_counts = inventory["stage_task_row_counts"]
    table_totals = inventory.get("table_row_totals", {})
    test_case.assertEqual(
        len(set(stage_task_ids)), len(stage_task_ids), "stage_task_ids 不得重复"
    )
    if "stage_tasks" in row_counts:
        test_case.assertEqual(
            set(stage_task_ids), set(row_counts["stage_tasks"])
        )
        for table, counts in row_counts.items():
            non_zero_keys = {key for key, value in counts.items() if int(value) > 0}
            test_case.assertTrue(
                non_zero_keys.issubset(set(stage_task_ids)),
                f"表 {table} 存在孤儿阶段引用: {sorted(non_zero_keys - set(stage_task_ids))}",
            )
    for table, counts in row_counts.items():
        test_case.assertEqual(
            sum(int(value) for value in counts.values()),
            int(table_totals[table]),
            f"表 {table} 分组计数之和与 table_row_totals 不符",
        )


def _dir_file_hashes(directory: Path) -> dict[str, str]:
    if not directory.exists():
        return {}
    return {
        path.relative_to(directory).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


class _CursorFetchHook:
    def __init__(self, cursor, after_fetch, sql):
        self._cursor = cursor
        self._after_fetch = after_fetch
        self._sql = sql

    def fetchall(self):
        rows = self._cursor.fetchall()
        self._after_fetch(self._sql)
        return rows

    def fetchone(self):
        row = self._cursor.fetchone()
        self._after_fetch(self._sql)
        return row

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _ConnectionLifecycleProbe:
    """包装真实 sqlite3 连接记录 SQL 顺序与 rollback/close，并在查询 fetch 后触发钩子。"""

    def __init__(self, inner: sqlite3.Connection, on_fetch_done):
        self._inner = inner
        self._on_fetch_done = on_fetch_done
        self.statements: list[str] = []
        self.rollback_calls = 0
        self.close_calls = 0

    def execute(self, sql, *args, **kwargs):
        self.statements.append(str(sql))
        cursor = self._inner.execute(sql, *args, **kwargs)
        return _CursorFetchHook(cursor, self._on_fetch_done, str(sql))

    def rollback(self):
        self.rollback_calls += 1
        return self._inner.rollback()

    def close(self):
        self.close_calls += 1
        return self._inner.close()

    def __getattr__(self, name):
        return getattr(self._inner, name)


class RunDeletionInventoryConsistencyTests(unittest.TestCase):
    """S1.4f：清单单 SQLite 读事务快照、真交叉核对与认领前坏库/归属拒清。"""

    def _new_root(self) -> Path:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name) / "runs"

    def test_b7_inventory_uses_single_sqlite_snapshot(self):
        """固化独审 test_b7 与 C5：并发写提交后清单仍来自同一显式只读事务快照且 WAL 不变。"""
        real_connect = sqlite3.connect
        for trigger_mode in ("after_first_query", "after_stage_task_ids", "trace_frozen_documents"):
            with self.subTest(trigger_mode=trigger_mode):
                root = self._new_root()
                repository = RunRepository(root)
                layout, manifest = repository.create_run(
                    {"b7": trigger_mode}, run_id=RUN_ID, now=CREATED_AT
                )
                db_path = layout.resume_store_path
                store = SqliteResumeStore.for_production(db_path)
                store.create_task(_resume_task_request(RUN_ID, "cable_loss"))
                store.create_task(_resume_task_request(RUN_ID, "amplifier"))
                cable_sid = f"{RUN_ID}:cable_loss"
                store.save_attempt(
                    cable_sid,
                    AttemptRecord(
                        stage_task_id=cable_sid,
                        attempt_id=1,
                        started_at="2026-12-24T10:00:00Z",
                        ended_at=None,
                        outcome=AttemptOutcome.ACTIVE,
                    ),
                )
                keeper = real_connect(str(db_path), isolation_level=None)
                self.addCleanup(keeper.close)
                keeper.execute("PRAGMA journal_mode=WAL")
                keeper.execute("PRAGMA wal_autocheckpoint=0")
                keeper.execute("PRAGMA user_version = 20261225")

                main_bytes_before = db_path.read_bytes()
                main_sha_before = hashlib.sha256(main_bytes_before).hexdigest()
                wal_path = Path(f"{db_path}-wal")
                self.assertTrue(wal_path.is_file(), "夹具要求非空 -wal 存在")
                wal_bytes_before = wal_path.read_bytes()
                self.assertGreater(len(wal_bytes_before), 0)

                new_sid = f"{RUN_ID}:driver_mapping"
                write_state = {"committed": False, "in_progress": False}

                def concurrent_insert():
                    if write_state["in_progress"] or write_state["committed"]:
                        return
                    write_state["in_progress"] = True
                    try:
                        writer = real_connect(
                            str(db_path), isolation_level=None, timeout=5.0
                        )
                        try:
                            writer.execute("BEGIN IMMEDIATE")
                            src = writer.execute(
                                "SELECT * FROM stage_tasks WHERE stage_task_id = ?",
                                (f"{RUN_ID}:amplifier",),
                            ).fetchone()
                            columns = [
                                row[1]
                                for row in writer.execute(
                                    "PRAGMA table_info(stage_tasks)"
                                ).fetchall()
                            ]
                            values = dict(zip(columns, src))
                            values.update(
                                stage_task_id=new_sid,
                                stage="driver_mapping",
                                measurement_type="driver_power_mapping",
                                formal_result_schema_version="2.0",
                            )
                            writer.execute(
                                f"INSERT INTO stage_tasks ({','.join(columns)}) "
                                f"VALUES ({','.join('?' for _ in columns)})",
                                tuple(values[column] for column in columns),
                            )
                            writer.execute(
                                "INSERT INTO attempts "
                                "(stage_task_id, attempt_id, started_at, ended_at, outcome) "
                                "VALUES (?, 1, ?, NULL, 'active')",
                                (new_sid, "2026-12-24T10:10:00Z"),
                            )
                            writer.execute("COMMIT")
                        except Exception:
                            import traceback
                            write_state["error"] = traceback.format_exc()
                            writer.rollback()
                            raise
                        finally:
                            writer.close()
                        write_state["committed"] = True
                    finally:
                        write_state["in_progress"] = False

                probes: list[_ConnectionLifecycleProbe] = []
                connect_args: list[tuple[object, tuple, dict]] = []

                def hooked_connect(target, *args, **kwargs):
                    connect_args.append((target, args, kwargs))
                    is_inventory_ro = (
                        isinstance(target, str)
                        and target.startswith("file:")
                        and kwargs.get("uri") is True
                        and "mode=ro" in target
                        and not write_state["in_progress"]
                    )
                    inner = real_connect(target, *args, **kwargs)
                    if not is_inventory_ro:
                        return inner
                    def on_fetch_done(sql_text: str, _mode=trigger_mode):
                        normalized = " ".join(sql_text.upper().split())
                        if _mode == "after_first_query":
                            concurrent_insert()
                        elif _mode == "after_stage_task_ids" and normalized.startswith(
                            "SELECT STAGE_TASK_ID FROM STAGE_TASKS"
                        ):
                            concurrent_insert()

                    probe = _ConnectionLifecycleProbe(inner, on_fetch_done)
                    probes.append(probe)
                    if trigger_mode == "trace_frozen_documents":
                        def trace(sql: str):
                            normalized = sql.strip().upper()
                            if normalized.startswith("SELECT STAGE_TASK_ID, KIND, SHA256"):
                                concurrent_insert()

                        inner.set_trace_callback(trace)
                    return probe

                with patch.object(
                    run_repository_module.sqlite3, "connect", side_effect=hooked_connect
                ):
                    inventory = repository._build_run_deletion_inventory(layout, manifest)

                self.assertIsNone(write_state.get("error"), write_state.get("error"))
                self.assertTrue(write_state["committed"], "并发写者必须在清单期间真实提交")
                self.assertTrue(probes, "必须采集到清单只读连接探针")
                for probe in probes:
                    self.assertEqual(probe.rollback_calls, 1)
                    self.assertEqual(probe.close_calls, 1)
                    normalized = [
                        " ".join(statement.upper().split())
                        for statement in probe.statements
                    ]
                    self.assertIn("PRAGMA QUERY_ONLY = ON", normalized)
                    self.assertIn("BEGIN", normalized)
                    begin_index = normalized.index("BEGIN")
                    query_only_index = normalized.index("PRAGMA QUERY_ONLY = ON")
                    self.assertLess(query_only_index, begin_index)
                    select_indices = [
                        index
                        for index, statement in enumerate(normalized)
                        if statement.startswith("SELECT")
                    ]
                    self.assertTrue(select_indices)
                    self.assertLess(begin_index, min(select_indices))
                    quick_indices = [
                        index
                        for index, statement in enumerate(normalized)
                        if statement.startswith("PRAGMA QUICK_CHECK")
                    ]
                    self.assertTrue(quick_indices)
                    self.assertLess(begin_index, min(quick_indices))

                ro_uris = [
                    target
                    for target, _args, kwargs in connect_args
                    if isinstance(target, str)
                    and kwargs.get("uri") is True
                    and "mode=ro" in target
                ]
                self.assertTrue(ro_uris)
                for uri in ro_uris:
                    self.assertTrue(uri.startswith("file:"))
                    self.assertNotIn("immutable", uri.lower())

                self.assertNotIn("store_read_error", inventory)
                self.assertNotIn("ownership_error", inventory)
                _assert_inventory_sql_consistent(self, inventory)
                # 并发已提交的 driver_mapping 子表行也不得混入本事务快照的计数。
                self.assertEqual(len(inventory["stage_task_ids"]), 2)
                self.assertNotIn(new_sid, inventory["stage_task_ids"])
                self.assertNotIn(
                    new_sid, inventory["stage_task_row_counts"]["attempts"]
                )
                self.assertEqual(
                    inventory["session_and_attempt_records"]["attempt_rows"],
                    inventory["table_row_totals"]["attempts"],
                )
                self.assertEqual(
                    inventory["session_and_attempt_records"]["interruption_rows"],
                    inventory["table_row_totals"]["interruptions"],
                )
                self.assertEqual(
                    inventory["session_and_attempt_records"]["recovery_rows"],
                    inventory["table_row_totals"]["recoveries"],
                )

                # 主库未被清单读取 checkpoint 改写。
                self.assertEqual(
                    db_path.read_bytes(), main_bytes_before, "主库字节不得变化"
                )
                self.assertEqual(
                    hashlib.sha256(db_path.read_bytes()).hexdigest(),
                    main_sha_before,
                )
                # WAL 不得被读取器删除或截断清空：并发写追加的帧原样保留，长度不小于原 WAL。
                self.assertTrue(wal_path.is_file(), "清单读取不得删除已提交 WAL")
                self.assertTrue(
                    wal_path.read_bytes().startswith(wal_bytes_before[:32]),
                    "WAL 头与既有帧前缀不得被清单读取器改写",
                )
                self.assertGreaterEqual(
                    wal_path.stat().st_size, len(wal_bytes_before)
                )
                # 无并发写窗口下再次读取：主库与已提交 WAL 字节严格逐一不变。
                main_quiet = db_path.read_bytes()
                wal_quiet = wal_path.read_bytes()
                quiet_inventory = repository._build_run_deletion_inventory(
                    layout, manifest
                )
                self.assertNotIn("store_read_error", quiet_inventory)
                _assert_inventory_sql_consistent(self, quiet_inventory)
                self.assertEqual(db_path.read_bytes(), main_quiet)
                self.assertEqual(wal_path.read_bytes(), wal_quiet)
                self.assertTrue(keeper.execute("SELECT 1").fetchone())

                clean_inventory = repository._build_run_deletion_inventory(
                    layout, manifest
                )
                self.assertNotIn("store_read_error", clean_inventory)
                _assert_inventory_sql_consistent(self, clean_inventory)
                self.assertEqual(len(clean_inventory["stage_task_ids"]), 3)
                self.assertIn(new_sid, clean_inventory["stage_task_ids"])
                keeper.close()

                # discard_run 认领隔离后，扩展清单与事件均使用健康清单且可正常删除。
                repository.discard_run(RUN_ID)
                self.assertFalse(layout.run_directory.exists())

    def test_inventory_disk_cross_check_uses_independent_scan_and_rejects_tampering(self):
        root = self._new_root()
        repository = RunRepository(root)
        layout, manifest = repository.create_run(
            {"cross": 1}, run_id=RUN_ID, now=CREATED_AT
        )
        result = layout.results_dir / "result.json"
        result.write_text('{"ok": true}', encoding="utf-8")
        repository.register_file(RUN_ID, result)
        inventory = repository._build_run_deletion_inventory(layout, manifest)
        self.assertNotIn("store_read_error", inventory)
        self.assertIn("config.json", {item["path"] for item in inventory["entries"]})

        # AST 核对：listed_files 与 disk_files 来源不同函数/变量，且无同源恒真差集。
        source = inspect.getsource(RunRepository._build_run_deletion_inventory)
        tree = ast.parse(textwrap.dedent(source))
        self.assertNotIn("file_paths - listed_files", source)
        self.assertIn("_scan_run_regular_files", source)
        binop_subtracts = [
            ast.unparse(node)
            for node in ast.walk(tree)
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub)
        ]
        self.assertFalse(
            any("file_paths" in item and "listed_files" in item for item in binop_subtracts),
            f"不得保留同源差集伪校验: {binop_subtracts}",
        )
        self.assertTrue(callable(getattr(run_repository_module, "_scan_run_regular_files", None)))

        identity = run_lock_identity(root, RUN_ID)
        real_scan = run_repository_module._scan_run_regular_files

        def run_attempts_with_scan(fake_scan, label: str):
            before_hashes = _dir_file_hashes(layout.run_directory)
            ops_before = [
                record
                for _path, record in iter_operations(identity)
            ]
            with patch.object(
                run_repository_module, "_scan_run_regular_files", side_effect=fake_scan
            ):
                with self.assertRaises(ValueError, msg=label):
                    repository._build_run_deletion_inventory(layout, manifest)
                with self.assertRaises(ValueError, msg=label):
                    repository.discard_run(RUN_ID)
                with self.assertRaises(ValueError, msg=label):
                    FileRunDeletion(runs=repository).delete_run(RUN_ID)
            self.assertEqual(_dir_file_hashes(layout.run_directory), before_hashes)
            self.assertEqual(layout.run_directory.is_dir(), True)
            after_ops = [record for _path, record in iter_operations(identity)]
            self.assertEqual(after_ops, ops_before, f"{label} 不得产生 run_delete_intent")

        run_attempts_with_scan(
            lambda _directory: real_scan(layout.run_directory) | {"results/phantom.txt"},
            "磁盘扫描增列不存在路径",
        )
        run_attempts_with_scan(
            lambda _directory: real_scan(layout.run_directory) - {"config.json"},
            "磁盘扫描漏列真实文件",
        )

    def test_c5_inventory_subtable_snapshot_not_torn_by_concurrent_attempt_commit(self):
        """固化 C5 子表撕裂变体：stage_task_ids 与 frozen_documents 读取之间另一连接提交新阶段与 attempts 行。"""
        root = self._new_root()
        repository = RunRepository(root)
        layout, manifest = repository.create_run(
            {"c5": 1}, run_id=RUN_ID, now=CREATED_AT
        )
        db_path = layout.resume_store_path
        store = SqliteResumeStore.for_production(db_path)
        store.create_task(_resume_task_request(RUN_ID, "cable_loss"))
        store.create_task(_resume_task_request(RUN_ID, "amplifier"))
        real_connect = sqlite3.connect
        state = {"done": False}
        new_sid = f"{RUN_ID}:driver_mapping"

        def hooked_connect(target, *args, **kwargs):
            inner = real_connect(target, *args, **kwargs)
            if (
                isinstance(target, str)
                and target.startswith("file:")
                and kwargs.get("uri")
                and "mode=ro" in target
            ):
                def trace(sql: str):
                    normalized = sql.strip().upper()
                    if not state["done"] and normalized.startswith(
                        "SELECT STAGE_TASK_ID, KIND, SHA256"
                    ):
                        state["done"] = True
                        w = real_connect(str(db_path), isolation_level=None, timeout=5.0)
                        try:
                            w.execute("BEGIN IMMEDIATE")
                            src = w.execute(
                                "SELECT * FROM stage_tasks WHERE stage = 'cable_loss'"
                            ).fetchone()
                            cols = [
                                row[1]
                                for row in w.execute("PRAGMA table_info(stage_tasks)").fetchall()
                            ]
                            vals = dict(zip(cols, src))
                            vals.update(
                                stage_task_id=new_sid,
                                stage="driver_mapping",
                                measurement_type="driver_power_mapping",
                                formal_result_schema_version="2.0",
                            )
                            w.execute(
                                f"INSERT INTO stage_tasks ({','.join(cols)}) "
                                f"VALUES ({','.join('?' for _ in cols)})",
                                tuple(vals[c] for c in cols),
                            )
                            w.execute(
                                "INSERT INTO attempts "
                                "(stage_task_id, attempt_id, started_at, ended_at, outcome) "
                                "VALUES (?, 7, ?, NULL, 'active')",
                                (new_sid, "2026-12-24T11:00:00Z"),
                            )
                            w.execute("COMMIT")
                        except Exception:
                            w.rollback()
                            raise
                        finally:
                            w.close()

                inner.set_trace_callback(trace)
            return inner

        with patch.object(run_repository_module.sqlite3, "connect", side_effect=hooked_connect):
            inventory = repository._build_run_deletion_inventory(layout, manifest)

        self.assertTrue(state["done"], "并发写必须在 frozen_documents 查询时真实提交")
        self.assertNotIn("store_read_error", inventory)
        _assert_inventory_sql_consistent(self, inventory)
        self.assertEqual(len(inventory["stage_task_ids"]), 2)
        self.assertNotIn(new_sid, inventory["stage_task_row_counts"]["attempts"])
        # 库中确已新增该阶段与尝试行（证明旧无 BEGIN 实现会撕裂）。
        check_conn = real_connect(str(db_path))
        try:
            self.assertEqual(
                check_conn.execute(
                    "SELECT COUNT(*) FROM stage_tasks WHERE stage_task_id = ?", (new_sid,)
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                check_conn.execute(
                    "SELECT COUNT(*) FROM attempts WHERE stage_task_id = ?", (new_sid,)
                ).fetchone()[0],
                1,
            )
        finally:
            check_conn.close()

    def test_manifest_change_during_inventory_rejects_before_claim(self):
        root = self._new_root()
        repository = RunRepository(root)
        layout, manifest = repository.create_run(
            {"race": 1}, run_id=RUN_ID, now=CREATED_AT
        )
        original_build = repository._build_run_deletion_inventory
        identity = run_lock_identity(root, RUN_ID)

        def mutate_manifest_then_build(*args, **kwargs):
            built = original_build(*args, **kwargs)
            manifest_bytes = layout.manifest_path.read_bytes()
            layout.manifest_path.write_bytes(manifest_bytes + b"\n")
            return built

        ops_before = list(iter_operations(identity))
        with patch.object(
            repository,
            "_build_run_deletion_inventory",
            side_effect=mutate_manifest_then_build,
        ):
            with self.assertRaises(ValueError):
                repository.discard_run(RUN_ID)
        self.assertTrue(layout.run_directory.is_dir())
        self.assertTrue(layout.manifest_path.is_file())
        self.assertEqual(list(iter_operations(identity)), ops_before)

    def test_discard_rejects_corrupt_store_ownership_and_read_error_with_batch_continuation(self):
        """固化 P5/C5：坏头/截断/查询异常 store_read_error/归属不符均在认领前抛 ValueError 且批次继续。"""
        cases = ("bad_header", "truncated", "store_read_error", "ownership_mismatch")
        for case in cases:
            with self.subTest(case=case):
                root = self._new_root()
                repository = RunRepository(root)
                bad_layout, _ = repository.create_run(
                    {"bad": case}, run_id=RUN_ID, now=CREATED_AT
                )
                good_id = "20261023T160000Z_good001"
                good_layout, _ = repository.create_run(
                    {"good": True}, run_id=good_id, now=CREATED_AT
                )
                good_result = good_layout.results_dir / "good.json"
                good_result.write_text('{"good": true}', encoding="utf-8")
                repository.register_file(good_id, good_result)

                db_path = bad_layout.resume_store_path
                store = SqliteResumeStore.for_production(db_path)
                store.create_task(_resume_task_request(RUN_ID, "cable_loss"))
                store.create_task(_resume_task_request(RUN_ID, "amplifier"))
                # 确保无未 checkpoint 的伴随 WAL 干扰夹具预期。
                checkpoint = sqlite3.connect(str(db_path))
                checkpoint.execute("PRAGMA journal_mode=DELETE")
                checkpoint.close()

                selective_patch = None
                if case == "bad_header":
                    db_path.write_bytes(
                        b"NOT-A-SQLITE-DATABASE-CORRUPTED-HEADER" + bytes(range(256))
                    )
                elif case == "truncated":
                    raw = db_path.read_bytes()
                    self.assertGreater(len(raw), 8192)
                    db_path.write_bytes(raw[:5000])
                elif case == "ownership_mismatch":
                    conn = sqlite3.connect(str(db_path), isolation_level=None)
                    try:
                        conn.execute("PRAGMA foreign_keys = OFF")
                        conn.execute(
                            "UPDATE stage_tasks SET run_id = 'foreign_owner_99', "
                            "stage_task_id = 'foreign_owner_99:amplifier' "
                            "WHERE stage = 'amplifier'"
                        )
                    finally:
                        conn.close()
                elif case == "store_read_error":
                    real_connect2 = sqlite3.connect
                    bad_db_resolved = str(db_path.resolve())

                    def selective_fail_connect(target, *args, **kwargs):
                        inner = real_connect2(target, *args, **kwargs)
                        target_text = str(target)
                        is_bad = (
                            bad_db_resolved in target_text
                            or bad_db_resolved.replace("\\", "/") in target_text
                        )
                        if is_bad and target_text.startswith("file:"):

                            class _SelectiveProxy:
                                def __init__(self, conn):
                                    self._conn = conn

                                def execute(self, sql, *a, **kw):
                                    if str(sql).lstrip().upper().startswith("SELECT"):
                                        raise sqlite3.OperationalError(
                                            "injected store_read_error"
                                        )
                                    return self._conn.execute(sql, *a, **kw)

                                def __getattr__(self, name):
                                    return getattr(self._conn, name)

                            return _SelectiveProxy(inner)
                        return inner

                    selective_patch = patch.object(
                        run_repository_module.sqlite3,
                        "connect",
                        side_effect=selective_fail_connect,
                    )

                context = selective_patch if selective_patch is not None else nullcontext()
                with context:
                    inv_direct = repository._build_run_deletion_inventory(
                        bad_layout, repository.load_manifest(RUN_ID)
                    )
                    self.assertTrue(inv_direct.get("store_read_error"), inv_direct)
                    if case == "ownership_mismatch":
                        self.assertTrue(inv_direct.get("ownership_error"))

                    bad_before = _dir_file_hashes(bad_layout.run_directory)
                    identity = run_lock_identity(root, "recovery")
                    ops_before_ids = {
                        record["operation_id"]
                        for _path, record in iter_operations(identity)
                    }
                    control_runs_dir = (
                        run_lock_identity(root, RUN_ID).control_directory / "runs"
                    )
                    quarantine_before = (
                        set(control_runs_dir.glob("*"))
                        if control_runs_dir.exists()
                        else set()
                    )

                    for label, action in (
                        ("discard_run", lambda: repository.discard_run(RUN_ID)),
                        (
                            "FileRunDeletion",
                            lambda: FileRunDeletion(runs=repository).delete_run(RUN_ID),
                        ),
                    ):
                        with self.subTest(entry=label, case=case):
                            with self.assertRaises(ValueError) as caught:
                                action()
                            self.assertNotIsInstance(
                                caught.exception, sqlite3.Error
                            )
                            self.assertTrue(bad_layout.run_directory.is_dir())
                            self.assertEqual(
                                _dir_file_hashes(bad_layout.run_directory), bad_before
                            )

                    statuses = SimpleNamespace(
                        list_run_summaries=lambda: [
                            SimpleNamespace(run_id=RUN_ID, run_status=RunStatus.CREATED),
                            SimpleNamespace(run_id=good_id, run_status=RunStatus.CREATED),
                        ]
                    )
                    for with_ownership in (False, True):
                        from infrastructure.persistence.resume_session_lock import (
                            ResumeSessionOwnership,
                        )

                        service = RunHistoryService(
                            statuses=statuses,
                            deletions=FileRunDeletion(runs=repository),
                            session_ownership=(
                                ResumeSessionOwnership(root) if with_ownership else None
                            ),
                        )
                        outcome = service.delete_runs([RUN_ID, good_id])
                        self.assertIsInstance(outcome, RunDeletionOutcome)
                        self.assertEqual(outcome.deleted_run_ids, (good_id,), outcome)
                        self.assertEqual(
                            tuple(item.run_id for item in outcome.failures), (RUN_ID,)
                        )
                        self.assertTrue(outcome.failures[0].reason.strip())
                        self.assertTrue(bad_layout.run_directory.is_dir())
                        self.assertEqual(
                            _dir_file_hashes(bad_layout.run_directory), bad_before
                        )
                    self.assertFalse(good_layout.run_directory.exists())

                    all_records = [r for _p, r in iter_operations(identity)]
                    bad_intents = [
                        r
                        for r in all_records
                        if r.get("run_id") == RUN_ID and r["event"] == "run_delete_intent"
                    ]
                    self.assertEqual(bad_intents, [], "坏库不得产生 run_delete_intent")
                    good_ops = {
                        r["operation_id"]
                        for r in all_records
                        if r.get("run_id") == good_id
                    }
                    operations_root = identity.control_directory / "operations"
                    if operations_root.exists():
                        for directory in operations_root.iterdir():
                            if directory.is_dir():
                                self.assertIn(directory.name, good_ops)
                    quarantine_after = (
                        set(control_runs_dir.glob("*"))
                        if control_runs_dir.exists()
                        else set()
                    )
                    self.assertEqual(
                        quarantine_after - quarantine_before, set(), "不得残留坏库隔离目录"
                    )
                    self.assertTrue(ops_before_ids.issubset({d.name for d in operations_root.iterdir() if d.is_dir()}) if operations_root.exists() else True)

    def test_no_resume_store_legacy_and_schema_v1_and_journal_fixture_still_delete(self):
        """正对照：无续测库旧运行、schema v1 可读库、无 resume_meta 的 SQLite 库不被误伤。"""
        for mode in ("no_store", "schema_v1", "no_meta_plain_db"):
            with self.subTest(mode=mode):
                root = self._new_root()
                repository = RunRepository(root)
                layout, manifest = repository.create_run(
                    {"mode": mode}, run_id=RUN_ID, now=CREATED_AT
                )
                if mode == "schema_v1":
                    store = SqliteResumeStore.for_production(layout.resume_store_path)
                    store.create_task(_resume_task_request(RUN_ID, "cable_loss"))
                    conn = sqlite3.connect(str(layout.resume_store_path))
                    try:
                        conn.execute(
                            "UPDATE resume_meta SET value = '1' WHERE key = 'schema_version'"
                        )
                        conn.commit()
                    finally:
                        conn.close()
                elif mode == "no_meta_plain_db":
                    conn = sqlite3.connect(str(layout.resume_store_path))
                    try:
                        conn.execute("CREATE TABLE hot_marker (x INTEGER)")
                        conn.execute("INSERT INTO hot_marker VALUES (1)")
                        conn.commit()
                    finally:
                        conn.close()

                inventory = repository._build_run_deletion_inventory(layout, manifest)
                self.assertNotIn("store_read_error", inventory)
                self.assertNotIn("ownership_error", inventory)
                if mode == "no_store":
                    self.assertEqual(
                        inventory["resume_store"],
                        {
                            "relative_path": "resume.sqlite3",
                            "present": False,
                            "sha256": None,
                            "size_bytes": None,
                        },
                    )
                    self.assertEqual(inventory["stage_task_ids"], [])
                    self.assertEqual(inventory["stage_task_row_counts"], {})
                repository.discard_run(RUN_ID)
                self.assertFalse(layout.run_directory.exists())


if __name__ == "__main__":
    unittest.main()
