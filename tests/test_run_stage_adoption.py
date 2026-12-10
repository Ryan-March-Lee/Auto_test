"""PG-04 C3：外部阶段结果采用用例与组合边界。"""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.gui_runtime import (
    GuiExternalStageResultAdoption,
    adopt_external_stage_result,
    build_external_stage_result_adoption,
)
from application.dto.measurement_requests import StageResultDigest
from application.dto.prepared_run import PreparedRun
from application.inputs.result_input_reader import LoadedResultInputReader
from application.ports.result_input_reader import LoadedMeasurementResultReader
from application.ports.stage_result_adoption import ExternalStageResultAdoptionPort
from application.ports.stage_result_repository import MeasurementStage
from application.run_service import RunNotResumable
from application.run_stage_adoption import ExternalStageResultAdoption
from application.run_stages import StageInputUnavailable
from domain.configuration.models import RunConfiguration, TestPlan
from domain.run.models import RunStatus, default_manifest
from tests.contract_doubles import loaded_stage_result


DIGEST = StageResultDigest(sha256="a" * 64, size_bytes=100)
PATH = Path("test_results/cable_loss/20260101T000000Z_abcd.json")


def _prepared_run(*, driver_enabled=False):
    configuration = RunConfiguration(
        test_plan=TestPlan.from_dict(
            {
                "frequencies": {"values": [2.4], "unit": "GHz"},
                "driver_mode": {"enabled": driver_enabled},
            }
        ),
        run_mapping={},
    )
    repository = Mock()
    repository.load_manifest.return_value = default_manifest("run-1", status=RunStatus.CREATED)
    return PreparedRun(
        configuration=configuration,
        context=SimpleNamespace(run_id="run-1"),
        run_directory=Path("runs/run-1"),
        run_repository=repository,
    )


def _loaded(stage=MeasurementStage.CABLE_LOSS):
    return loaded_stage_result(
        stage,
        run_id="source-run",
        sha256=DIGEST.sha256,
        size_bytes=DIGEST.size_bytes,
        cable_losses={
            "2.4": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
        },
    )


class ExternalStageResultAdoptionTests(unittest.TestCase):
    def setUp(self):
        self.loaded = _loaded()
        self.stage_results = Mock()
        self.stage_results.load.return_value = self.loaded
        self.recorder = Mock()
        self.recorder.adopt_external_stage_result.return_value = True
        self.recorder_factory = Mock(return_value=self.recorder)
        self.use_case = ExternalStageResultAdoption(
            stage_results=self.stage_results,
            input_reader=LoadedResultInputReader(),
            recorder_factory=self.recorder_factory,
        )

    def adopt(self, **overrides):
        arguments = {
            "digest": DIGEST,
            "consumer": "amplifier",
        }
        arguments.update(overrides)
        with patch(
            "application.run_stage_adoption.ensure_run_snapshots_are_intact"
        ) as verify:
            result = self.use_case.adopt(_prepared_run(), "cable_loss", PATH, **arguments)
        verify.assert_called_once()
        return result

    def test_success_preserves_path_digest_source_identity_and_note(self):
        self.assertTrue(self.adopt())
        self.stage_results.load.assert_called_once_with(MeasurementStage.CABLE_LOSS, PATH)
        self.recorder_factory.assert_called_once()
        self.recorder.adopt_external_stage_result.assert_called_once_with(
            MeasurementStage.CABLE_LOSS,
            self.loaded.reference,
            note="采用外部导入的线损结果",
        )
        self.assertEqual(self.loaded.result.run_id, "source-run")

    def test_selection_digest_mismatch_fails_before_recorder(self):
        with self.assertRaisesRegex(StageInputUnavailable, "修改或替换"):
            self.adopt(digest=StageResultDigest(sha256="b" * 64, size_bytes=101))
        self.recorder_factory.assert_not_called()

    def test_illegal_stage_source_fails_before_recorder(self):
        self.stage_results.load.side_effect = ValueError("阶段结果路径必须直接位于 cable_loss 阶段目录")
        with self.assertRaisesRegex(ValueError, "阶段目录"):
            self.adopt()
        self.recorder_factory.assert_not_called()

    def test_incompatible_cable_loss_fails_before_recorder(self):
        self.loaded = loaded_stage_result(
            MeasurementStage.CABLE_LOSS,
            run_id="source-run",
            sha256=DIGEST.sha256,
            size_bytes=DIGEST.size_bytes,
            cable_losses={
                "3.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
            },
        )
        self.stage_results.load.return_value = self.loaded
        with self.assertRaises(ValueError):
            self.adopt()
        self.recorder_factory.assert_not_called()

    def test_snapshot_integrity_failure_precedes_result_loading(self):
        with patch(
            "application.run_stage_adoption.ensure_run_snapshots_are_intact",
            side_effect=RunNotResumable("冻结快照已变化"),
        ), self.assertRaisesRegex(RunNotResumable, "冻结快照已变化"):
            self.use_case.adopt(
                _prepared_run(), "cable_loss", PATH, digest=DIGEST, consumer="amplifier"
            )
        self.stage_results.load.assert_not_called()
        self.recorder_factory.assert_not_called()

    def test_missing_run_contract_fails_before_loading_result(self):
        with self.assertRaises(RunNotResumable):
            self.use_case.adopt(
                object(), "cable_loss", PATH, digest=DIGEST, consumer="amplifier"
            )
        self.stage_results.load.assert_not_called()

    def test_driver_mapping_requires_enabled_driver_mode_and_amplifier_consumer(self):
        with patch(
            "application.run_stage_adoption.ensure_run_snapshots_are_intact"
        ), self.assertRaisesRegex(StageInputUnavailable, "启用驱动模式"):
            self.use_case.adopt(
                _prepared_run(),
                "driver_mapping",
                PATH,
                digest=DIGEST,
                consumer="amplifier",
            )
        self.recorder_factory.assert_not_called()

    def test_driver_mapping_uses_frozen_target_grid_before_adoption(self):
        prepared = _prepared_run(driver_enabled=True)
        mapping = _loaded(MeasurementStage.DRIVER_MAPPING)
        self.stage_results.load.return_value = mapping
        mapping_input = object()
        self.use_case._input_reader = Mock()
        self.use_case._input_reader.read_driver_mapping_result.return_value = mapping_input
        formal_inputs = object()
        with patch(
            "application.run_stage_adoption.ensure_run_snapshots_are_intact"
        ), patch(
            "application.run_stage_adoption.AmplifierMeasurementInputs.from_run_configuration",
            return_value=formal_inputs,
        ), patch(
            "application.run_stage_adoption.require_driver_target_grid"
        ) as require_grid:
            self.assertTrue(
                self.use_case.adopt(
                    prepared,
                    "driver_mapping",
                    PATH,
                    digest=DIGEST,
                    consumer="amplifier",
                )
            )
        self.assertIs(require_grid.call_args.args[0], formal_inputs)
        self.assertIs(require_grid.call_args.args[1], mapping_input)
        self.assertEqual(
            self.recorder.adopt_external_stage_result.call_args.kwargs["note"],
            "采用外部导入的驱动映射结果",
        )


class CompositionContractTests(unittest.TestCase):
    def test_use_case_satisfies_narrow_port(self):
        use_case = ExternalStageResultAdoption(
            stage_results=Mock(),
            input_reader=LoadedResultInputReader(),
            recorder_factory=Mock(),
        )
        self.assertIsInstance(use_case, ExternalStageResultAdoptionPort)
        self.assertIsInstance(use_case._input_reader, LoadedMeasurementResultReader)

    def test_qt_and_app_expose_the_same_adoption_builder(self):
        from app import qt_composition

        self.assertIs(
            qt_composition.build_stage_result_adoption,
            build_external_stage_result_adoption,
        )

    def test_compatibility_wrappers_delegate_to_the_shared_builder(self):
        prepared = _prepared_run()
        adoption = Mock(spec=ExternalStageResultAdoption)
        adoption.adopt.return_value = True
        with patch(
            "app.gui_runtime.build_external_stage_result_adoption",
            return_value=adoption,
        ) as build:
            wrapper = GuiExternalStageResultAdoption(paths=Mock())
            self.assertTrue(
                wrapper.adopt(
                    prepared, "cable_loss", PATH, digest=DIGEST, consumer="amplifier"
                )
            )
            self.assertTrue(
                adopt_external_stage_result(
                    prepared,
                    "cable_loss",
                    PATH,
                    digest=DIGEST,
                    consumer="amplifier",
                    paths=Mock(),
                )
            )
        self.assertEqual(build.call_count, 2)
        self.assertEqual(adoption.adopt.call_count, 2)
        adoption.adopt.assert_called_with(
            prepared, "cable_loss", PATH, digest=DIGEST, consumer="amplifier"
        )

    def test_app_wrapper_only_composes_repositories_and_delegates(self):
        prepared = _prepared_run()
        with patch(
            "app.gui_runtime.ExternalStageResultAdoption.adopt", return_value=True
        ) as adopt:
            self.assertTrue(
                adopt_external_stage_result(
                    prepared,
                    "cable_loss",
                    PATH,
                    digest=DIGEST,
                    consumer="amplifier",
                )
            )
        adopt.assert_called_once_with(
            prepared, "cable_loss", PATH, digest=DIGEST, consumer="amplifier"
        )
        self.assertIsInstance(GuiExternalStageResultAdoption(), ExternalStageResultAdoption)


if __name__ == "__main__":
    unittest.main()
