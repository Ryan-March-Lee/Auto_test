"""仿真运行装配与事务。

覆盖：

- ``prepare_simulated_run`` 在临时仿真根创建真实 ``PreparedRun``、写入并登记标记、
  生成唯一配置草稿，读数冻结为 DTO；
- 读数频率网格、来源摘要在任何运行目录创建之前失败；
- 标记写入/登记失败时撤销本次新建运行与草稿，不留下半成品；
- 仿真作用域结果查询只看仿真根；
- 快放 ``sleep_fn`` 只缩短休眠。

真实 ``runs/`` 与 ``test_results/`` 在测试前后必须保持不变。
"""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from app.simulation_runtime import (
    DEFAULT_SIMULATION_TIME_SCALE,
    discard_simulated_run,
    load_frozen_simulation_readings,
    prepare_simulated_run,
)
from application.configuration_authoring import (
    ConfigurationAuthoringService,
    ConfigurationEditingDocument,
)
from application.dto.measurement_results import MeasurementType
from application.dto.simulation_readings import SimulationReadingsError
from application.errors import ConfigurationError
from application.dto.simulated_run import (
    SimulatedRunAssembly,
    SimulationDiscardOutcome as ApplicationDiscardOutcome,
)
from application.inputs.mock_scenario import load_mock_scenario
from application.measurements.timing import simulation_sleep_fn
from application.mock_configuration_matcher import MockConfigurationMatcher
from application.simulation_run import (
    SIMULATION_MARKER_PATH,
    frozen_simulation_readings_path,
    read_simulation_marker,
)
from infrastructure.filesystem.paths import DEFAULT_MOCK_DATA_PATHS, DEFAULT_PATHS, PathService
from infrastructure.persistence.run_repository import RunRepository
from tests.support.directory_guard import DirectoryGuard

PROJECT_ROOT = Path(__file__).parents[1]
MOCK_CONFIG_PATH = PROJECT_ROOT / "config.mock.json"
MOCK_TYPES = (
    MeasurementType.CABLE_LOSS,
    MeasurementType.DRIVER_POWER_MAPPING,
    MeasurementType.AMPLIFIER,
)


def _candidate_and_match():
    raw = json.loads(MOCK_CONFIG_PATH.read_text(encoding="utf-8"))
    candidate = ConfigurationAuthoringService().author_document(
        ConfigurationEditingDocument.from_mapping(raw)
    )
    scenarios = tuple(
        load_mock_scenario(
            DEFAULT_MOCK_DATA_PATHS.require_scenario_path_for(kind.value),
            expected_measurement_type=kind,
        )
        for kind in MOCK_TYPES
    )
    return candidate, MockConfigurationMatcher(scenarios).match("Mock", candidate)


class SimulationRuntimeTestCase(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        self.paths = PathService(self.base)
        self.simulation_root = self.paths.simulation_root
        self.runs_root = self.paths.simulation_resume_runs_root
        self.configs_dir = self.paths.simulation_resume_configs_dir
        self.resume_root = self.paths.simulation_resume_root
        self._guard = DirectoryGuard(DEFAULT_PATHS.root)

    def tearDown(self):
        try:
            self._guard.assert_untouched()
        finally:
            super().tearDown()

    def _prepare(self, **overrides):
        candidate, match = _candidate_and_match()
        return prepare_simulated_run(
            candidate,
            match,
            mock_paths=DEFAULT_MOCK_DATA_PATHS,
            paths=self.paths,
            **overrides,
        )


class SimulationRuntimeSnapshotTests(unittest.TestCase):
    def test_parity_evidence_is_ignored_but_business_results_are_not(self):
        with tempfile.TemporaryDirectory() as directory:
            results_root = Path(directory) / "test_results"
            guard = DirectoryGuard(Path(directory))
            parity = results_root / "parity" / "baseline.json"
            parity.parent.mkdir(parents=True)
            parity.write_text("evidence", encoding="utf-8")
            artifact = Path(directory) / "artifacts" / "pg05" / "record.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text("evidence", encoding="utf-8")
            guard.assert_untouched()

            business_result = results_root / "cable_loss" / "result.json"
            business_result.parent.mkdir(parents=True)
            business_result.write_text("business result", encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, 'cable_loss/result.json'):
                guard.assert_untouched()

    def test_directory_guard_reports_added_modified_and_deleted_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = root / 'test_results' / 'cable_loss' / 'result.json'
            item.parent.mkdir(parents=True)
            item.write_text('before', encoding='utf-8')
            guard = DirectoryGuard(root)
            item.write_text('changed size', encoding='utf-8')
            # Some filesystems update the parent directory mtime on overwrite too.
            with self.assertRaisesRegex(AssertionError, r'修改 .*cable_loss/result\.json'):
                guard.assert_untouched()

            item.unlink()
            with self.assertRaisesRegex(AssertionError, r'删除 .*cable_loss/result\.json'):
                guard.assert_untouched()

    def test_legacy_pg05_and_runs_remain_protected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            guard = DirectoryGuard(root)
            for relative in ('test_results/pg05/F7', 'runs/parity'):
                target = root / relative
                target.mkdir(parents=True)
                (target / 'probe.log').write_text('probe', encoding='utf-8')
            with self.assertRaises(AssertionError) as caught:
                guard.assert_untouched()
            self.assertIn('pg05/F7/probe.log', str(caught.exception))
            self.assertIn('parity/probe.log', str(caught.exception))

    def test_directory_guard_tracks_empty_protected_root_and_symlink_without_following(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            guard = DirectoryGuard(root)
            (root / 'runs').mkdir()
            with self.assertRaises(AssertionError):
                guard.assert_untouched()

        from tests.test_mock_data_paths import _create_directory_link, _remove_link

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root.parent / f'{root.name}-outside'
            target.mkdir()
            link = root / 'runs' / 'external'
            link.parent.mkdir()
            _create_directory_link(self, target, link)
            guard = DirectoryGuard(root)
            try:
                guard.assert_untouched()
                (target / 'outside.txt').write_text('outside', encoding='utf-8')
                guard.assert_untouched()
            finally:
                _remove_link(link)
                (target / 'outside.txt').unlink(missing_ok=True)
                target.rmdir()


class SimulationContractTests(SimulationRuntimeTestCase):
    def test_app_module_keeps_only_its_own_composition_contracts(self):
        import app.simulation_runtime as runtime

        for name in (
            "SimulatedRunAssembly",
            "SimulationDiscardOutcome",
            "simulation_sleep_fn",
        ):
            with self.subTest(name=name):
                self.assertNotIn(name, runtime.__all__)
                self.assertNotIn(
                    name,
                    runtime.__dict__,
                    f"app.simulation_runtime 不应再导出 {name}",
                )

    def test_assembly_freezes_readings_and_rejects_stage_mismatch(self):
        assembly = self._prepare()
        self.assertIsInstance(assembly, SimulatedRunAssembly)
        with self.assertRaises(TypeError):
            assembly.readings[MeasurementType.CABLE_LOSS] = object()
        readings = dict(assembly.readings)
        readings[MeasurementType.AMPLIFIER] = readings[MeasurementType.CABLE_LOSS]
        with self.assertRaisesRegex(ValueError, "阶段"):
            SimulatedRunAssembly(
                prepared_run=assembly.prepared_run,
                readings=readings,
                paths=assembly.paths,
                run_repository=assembly.run_repository,
                results=assembly.results,
                marker=assembly.marker,
                config_draft=assembly.config_draft,
                time_scale=assembly.time_scale,
            )


class PrepareSimulatedRunTests(SimulationRuntimeTestCase):
    def test_prepare_creates_a_real_run_marker_and_frozen_readings(self):
        assembly = self._prepare()

        prepared = assembly.prepared_run
        self.assertTrue(prepared.has_run_contract)
        self.assertEqual(Path(prepared.run_directory).parent, self.runs_root)
        self.assertTrue(Path(prepared.run_directory).is_relative_to(self.resume_root))
        self.assertFalse(self.paths.simulation_root.exists())
        self.assertTrue(prepared.hardware_connection_path().is_file())
        self.assertTrue((Path(prepared.run_directory) / "config.json").is_file())

        self.assertEqual(
            set(assembly.readings), set(MOCK_TYPES)
        )
        for measurement_type, readings in assembly.readings.items():
            self.assertIs(readings.measurement_type, measurement_type)
        self.assertEqual(assembly.paths.root, self.paths.simulation_resume_paths.root)
        self.assertIsNone(assembly.results.list_results() or None)

        marker_path = Path(prepared.run_directory) / SIMULATION_MARKER_PATH
        self.assertTrue(marker_path.is_file())
        marker = read_simulation_marker(assembly.run_repository, prepared.run_id)
        self.assertIsNotNone(marker)
        self.assertEqual(marker.run_id, prepared.run_id)
        self.assertEqual(marker.snapshot_name, "Mock")
        self.assertEqual(marker.time_scale, DEFAULT_SIMULATION_TIME_SCALE)
        self.assertEqual(
            {item.measurement_type for item in marker.readings}, set(MOCK_TYPES)
        )
        for item in marker.readings:
            self.assertTrue(item.readings_path.startswith("mock_data/"))
            self.assertTrue(item.scenario_path.endswith("scenario.json"))
            frozen_relative = frozen_simulation_readings_path(item.measurement_type)
            frozen_path = Path(prepared.run_directory) / Path(*frozen_relative.split("/"))
            self.assertTrue(frozen_path.is_file(), frozen_relative)
            raw = frozen_path.read_bytes()
            self.assertEqual(len(raw), item.readings_size_bytes)
            self.assertEqual(
                __import__("hashlib").sha256(raw).hexdigest(),
                item.readings_sha256,
            )
        manifest_inputs = {
            reference.path for reference in assembly.run_repository.load_manifest(
                prepared.run_id
            ).inputs
        }
        for measurement_type in MOCK_TYPES:
            self.assertIn(
                frozen_simulation_readings_path(measurement_type),
                manifest_inputs,
            )
        reopened = load_frozen_simulation_readings(
            assembly.run_repository, prepared.run_id
        )
        self.assertEqual(set(reopened), set(MOCK_TYPES))
        for measurement_type, loaded in reopened.items():
            self.assertEqual(
                loaded.readings, assembly.readings[measurement_type]
            )

        self.assertTrue(assembly.config_draft.is_file())
        self.assertEqual(assembly.config_draft.parent, self.configs_dir)
        self.assertEqual(
            sorted(path.name for path in self.runs_root.iterdir()),
            [prepared.run_id],
        )

    def test_frozen_snapshot_missing_drift_and_marker_missing_are_rejected(self):
        from application.run_service import RunNotResumable

        assembly = self._prepare()
        run_id = assembly.prepared_run.run_id
        run_dir = Path(assembly.prepared_run.run_directory)
        frozen = run_dir / Path(
            *frozen_simulation_readings_path(
                MeasurementType.CABLE_LOSS
            ).split("/")
        )
        original = frozen.read_bytes()

        # 缺快照：删除文件后重新加载失败关闭。
        frozen.unlink()
        with self.assertRaises(SimulationReadingsError):
            load_frozen_simulation_readings(assembly.run_repository, run_id)
        frozen.write_bytes(original)

        # 摘要漂移：同大小但内容变化也必须拒绝。
        drifted = bytearray(original)
        drifted[-1] ^= 0x01
        frozen.write_bytes(bytes(drifted))
        with self.assertRaises(SimulationReadingsError):
            load_frozen_simulation_readings(assembly.run_repository, run_id)
        frozen.write_bytes(original)

        # 标记缺失或未登记：无法证明 Mock 身份。
        marker_path = run_dir / SIMULATION_MARKER_PATH
        marker_bytes = marker_path.read_bytes()
        marker_path.unlink()
        with self.assertRaises(RunNotResumable):
            load_frozen_simulation_readings(assembly.run_repository, run_id)
        marker_path.write_bytes(marker_bytes)
        self.assertEqual(
            set(load_frozen_simulation_readings(assembly.run_repository, run_id)),
            set(MOCK_TYPES),
        )

    def test_draft_names_are_unique_across_entries(self):
        first = self._prepare()
        second = self._prepare(now=None)
        self.assertNotEqual(first.config_draft, second.config_draft)
        self.assertNotEqual(
            first.prepared_run.run_id, second.prepared_run.run_id
        )
        self.assertEqual(
            len(list(self.configs_dir.iterdir())), 2
        )

    def test_readings_grid_mismatch_fails_before_any_run_is_created(self):
        candidate, match = _candidate_and_match()
        with patch(
            "app.simulation_runtime._test_frequencies",
            return_value=(1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 9.9),
        ):
            with self.assertRaises(SimulationReadingsError):
                prepare_simulated_run(
                    candidate,
                    match,
                    mock_paths=DEFAULT_MOCK_DATA_PATHS,
                    paths=self.paths,
                )
        self.assertFalse((self.runs_root).exists())
        self.assertFalse(self.configs_dir.exists())

    def test_source_digest_mismatch_fails_before_any_run_is_created(self):
        candidate, match = _candidate_and_match()
        from application.inputs import simulation_readings as reader

        original = reader.load_simulation_readings

        def corrupted(path, **kwargs):
            loaded = original(path, **kwargs)
            if loaded.readings.measurement_type is MeasurementType.CABLE_LOSS:
                source = replace(loaded.readings.source, scenario_sha256="0" * 64)
                readings = replace(loaded.readings, source=source)
                return replace(loaded, readings=readings)
            return loaded

        with patch(
            "app.simulation_runtime.load_simulation_readings", side_effect=corrupted
        ):
            with self.assertRaises(SimulationReadingsError):
                prepare_simulated_run(
                    candidate,
                    match,
                    mock_paths=DEFAULT_MOCK_DATA_PATHS,
                    paths=self.paths,
                )
        self.assertFalse((self.runs_root).exists())
        self.assertFalse(self.configs_dir.exists())

    def test_marker_registration_failure_discards_the_run_and_draft(self):
        candidate, match = _candidate_and_match()
        with patch.object(
            RunRepository,
            "register_file",
            autospec=True,
            side_effect=OSError("manifest 写入失败"),
        ):
            with self.assertRaises(OSError):
                prepare_simulated_run(
                    candidate,
                    match,
                    mock_paths=DEFAULT_MOCK_DATA_PATHS,
                    paths=self.paths,
                )
        self.assertEqual(list(self.runs_root.iterdir()), [])
        self.assertEqual(list(self.configs_dir.iterdir()), [])

    def test_time_scale_must_be_positive(self):
        candidate, match = _candidate_and_match()
        for value in (0, -1, float("inf"), True, "50"):
            with self.subTest(value=value):
                with self.assertRaises((TypeError, ValueError)):
                    prepare_simulated_run(
                        candidate,
                        match,
                        mock_paths=DEFAULT_MOCK_DATA_PATHS,
                        paths=self.paths,
                        time_scale=value,
                    )
        self.assertFalse(self.paths.simulation_root.exists())
        self.assertFalse(self.paths.simulation_resume_root.exists())

    def test_persistent_root_link_to_formal_or_legacy_is_rejected_before_write(self):
        from tests.test_mock_data_paths import (
            _create_directory_link,
            _remove_link,
        )

        candidate, match = _candidate_and_match()
        for relative in (("test_results",), ("temp", "simulation_runs")):
            with self.subTest(target=relative), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                paths = PathService(root)
                target = root.joinpath(*relative)
                target.mkdir(parents=True)
                sentinel = target / "sentinel.txt"
                sentinel.write_text("keep", encoding="utf-8")
                link = root / "simulation_resume"
                _create_directory_link(self, target, link)
                try:
                    with self.assertRaises(ConfigurationError):
                        prepare_simulated_run(
                            candidate,
                            match,
                            mock_paths=DEFAULT_MOCK_DATA_PATHS,
                            paths=paths,
                        )
                    self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
                    self.assertEqual(
                        sorted(item.name for item in target.iterdir()),
                        ["sentinel.txt"],
                    )
                    self.assertFalse((link / "configs").exists())
                    self.assertFalse((link / "runs").exists())
                finally:
                    _remove_link(link)

    def test_persistent_subdirectory_link_is_rejected_before_write(self):
        from tests.test_mock_data_paths import (
            _create_directory_link,
            _remove_link,
        )

        candidate, match = _candidate_and_match()
        for relative in (
            ("configs",),
            ("runs",),
            ("test_results",),
            ("test_results", "cable_loss"),
        ):
            with self.subTest(subdir=relative), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                paths = PathService(root)
                target = root / "test_results"
                if relative[-1] == "cable_loss":
                    target = target / "cable_loss"
                target.mkdir(parents=True)
                sentinel = target / "sentinel.txt"
                sentinel.write_text("keep", encoding="utf-8")
                resume_root = root / "simulation_resume"
                parent = resume_root.joinpath(*relative[:-1])
                parent.mkdir(parents=True)
                link = parent / relative[-1]
                _create_directory_link(self, target, link)
                try:
                    with self.assertRaises(ConfigurationError):
                        prepare_simulated_run(
                            candidate,
                            match,
                            mock_paths=DEFAULT_MOCK_DATA_PATHS,
                            paths=paths,
                        )
                    self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
                    self.assertEqual(
                        sorted(item.name for item in target.iterdir()),
                        ["sentinel.txt"],
                    )
                finally:
                    _remove_link(link)

    def test_data_root_named_simulation_resume_writes_nested_persistent_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "simulation_resume"
            paths = PathService(root)
            candidate, match = _candidate_and_match()
            assembly = prepare_simulated_run(
                candidate,
                match,
                mock_paths=DEFAULT_MOCK_DATA_PATHS,
                paths=paths,
            )
            expected_resume = (root / "simulation_resume").resolve()
            self.assertEqual(assembly.paths.root, expected_resume)
            self.assertTrue(
                Path(assembly.prepared_run.run_directory).is_relative_to(
                    expected_resume / "runs"
                )
            )
            self.assertTrue(assembly.config_draft.is_relative_to(expected_resume))
            self.assertFalse((root / "test_results").exists())
            self.assertFalse((root / "temp").exists())


class DiscardSimulatedRunTests(SimulationRuntimeTestCase):
    """提交失败补偿：结果必须能区分“已清理”与“仍有残留”。"""

    def test_discard_removes_the_run_and_the_draft(self):
        assembly = self._prepare()

        outcome = discard_simulated_run(assembly)

        self.assertIsInstance(outcome, ApplicationDiscardOutcome)
        self.assertTrue(outcome.ok, outcome.describe())
        self.assertTrue(outcome.run_removed)
        self.assertTrue(outcome.draft_removed)
        self.assertEqual(outcome.errors, ())
        self.assertFalse(
            (self.runs_root / assembly.prepared_run.run_id).exists()
        )
        self.assertFalse(assembly.config_draft.exists())

    def test_run_removal_failure_is_reported_and_draft_still_attempted(self):
        assembly = self._prepare()

        with patch(
            "app.simulation_runtime.discard_unstarted_run",
            side_effect=OSError("manifest 被占用"),
        ):
            outcome = discard_simulated_run(assembly)

        self.assertFalse(outcome.ok)
        self.assertFalse(outcome.run_removed)
        self.assertTrue(outcome.draft_removed)
        self.assertEqual(len(outcome.errors), 1)
        self.assertIn("manifest 被占用", outcome.describe())
        # 草稿清理不因运行目录失败而跳过。
        self.assertFalse(assembly.config_draft.exists())
        self.assertTrue(
            (self.runs_root / assembly.prepared_run.run_id).exists()
        )

    def test_draft_removal_failure_is_reported_after_the_run_is_removed(self):
        assembly = self._prepare()
        # 用目录占住草稿路径：``unlink`` 在 Windows/POSIX 上都会以 OSError 失败，
        # 从而模拟“草稿被其它进程占用”的残留。
        assembly.config_draft.unlink()
        assembly.config_draft.mkdir()

        outcome = discard_simulated_run(assembly)

        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.run_removed)
        self.assertFalse(outcome.draft_removed)
        self.assertEqual(len(outcome.errors), 1)
        self.assertIn("输入草稿", outcome.describe())
        self.assertFalse(
            (self.runs_root / assembly.prepared_run.run_id).exists()
        )


class SimulationSleepTests(unittest.TestCase):
    def test_default_scale_shortens_sleep_without_changing_order(self):
        self.assertEqual(DEFAULT_SIMULATION_TIME_SCALE, 50)
        sleep = simulation_sleep_fn(DEFAULT_SIMULATION_TIME_SCALE)
        with patch("application.measurements.timing.time.sleep") as sleeper:
            sleep(10)
            sleep(1)
        self.assertEqual(
            [call.args[0] for call in sleeper.call_args_list], [0.2, 0.02]
        )

    def test_non_positive_delay_does_not_sleep(self):
        sleep = simulation_sleep_fn(50)
        with patch("application.measurements.timing.time.sleep") as sleeper:
            sleep(0)
            sleep(-3)
        sleeper.assert_not_called()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
