"""步骤 10：用户显式选择阶段结果文件的读取边界。

文件选择器只负责给出路径；阶段目录边界、JSON、正式 DTO、类型、状态与身份由
阶段结果仓库校验。本模块验证结果查询适配器把这份能力交给页面时，既不扫描目录，
也不在失败时回退到“最新结果”。
"""

import json
import tempfile
import unittest
from pathlib import Path

from application.dto import (
    CableLossMeasurementResult,
    CableLossRow,
    generate_measurement_id,
)
from application.ports.stage_result_repository import (
    MeasurementStage,
    StageResultError,
)
from infrastructure.filesystem.paths import PathService
from infrastructure.gui_data_service import ResultQueryAdapter
from infrastructure.persistence.stage_result_repository import FileStageResultRepository


RUN_ID = "20261111T010203Z_a1b2c3d4"


class StageResultFileSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = PathService(Path(temporary.name))
        self.repository = FileStageResultRepository(paths=self.paths)

    def _adapter(self, *, with_stage_results=True):
        return ResultQueryAdapter(
            self.paths,
            run_history=None,
            stage_results=self.repository if with_stage_results else None,
        )

    def _saved_cable_loss(self):
        result = CableLossMeasurementResult(
            run_id=RUN_ID,
            measurement_id=generate_measurement_id(),
            points=(
                CableLossRow(
                    frequency_ghz="3.5", cable_losses={"cable1": 1.111}
                ),
            ),
        )
        return self.repository.save(MeasurementStage.CABLE_LOSS, result)

    def test_selected_stage_file_is_loaded_with_its_filename(self):
        reference = self._saved_cable_loss()

        loaded = self._adapter().load_stage_result(
            MeasurementStage.CABLE_LOSS, str(reference.path)
        )

        self.assertIsInstance(loaded.result, CableLossMeasurementResult)
        self.assertEqual(loaded.result.measurement_id, reference.measurement_id)
        self.assertEqual(loaded.result.cable_losses()["3.5"]["cable1"], 1.111)
        self.assertEqual(loaded.filename, reference.path.name)
        self.assertIn(reference.measurement_id, loaded.result_id)

    def test_a_file_outside_the_stage_directory_is_rejected(self):
        self._saved_cable_loss()
        outside = self.paths.test_results_dir / "cable_loss_results.json"
        outside.write_text("{}", encoding="utf-8")

        with self.assertRaisesRegex(StageResultError, "阶段目录"):
            self._adapter().load_stage_result(
                MeasurementStage.CABLE_LOSS, str(outside)
            )

    def test_a_corrupted_selected_file_is_rejected(self):
        identity = generate_measurement_id()
        self.paths.cable_loss_results_dir.mkdir(parents=True)
        broken = self.paths.cable_loss_results_dir / f"{identity}.json"
        broken.write_text(json.dumps({"broken": True}), encoding="utf-8")

        with self.assertRaises(ValueError):
            self._adapter().load_stage_result(
                MeasurementStage.CABLE_LOSS, str(broken)
            )

    def test_a_missing_stage_repository_rejects_the_selection(self):
        reference = self._saved_cable_loss()

        with self.assertRaisesRegex(ValueError, "阶段结果仓储未装配"):
            self._adapter(with_stage_results=False).load_stage_result(
                MeasurementStage.CABLE_LOSS, str(reference.path)
            )


class S43StageFileSelectionCompatibilityTests(unittest.TestCase):
    """S4.3：加载数据/阶段结果加载只消费 completed 正式结果，旧部分与暂存文件不进入。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = PathService(Path(temporary.name))
        self.repository = FileStageResultRepository(paths=self.paths)
        self.query = self._adapter()

    def _adapter(self):
        return ResultQueryAdapter(
            self.paths, run_history=None, stage_results=self.repository
        )

    def _write_stage_doc(self, name: str, payload: dict) -> Path:
        target_dir = self.paths.cable_loss_results_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_partial_staging_and_non_completed_documents_rejected_without_fallback(self):
        from application.dto import MeasurementStatus
        from application.inputs.explicit_stage_input import load_selected_stage_result
        from presentation.qt.stage_result_loading import load_selected_result

        good = CableLossMeasurementResult(
            run_id=RUN_ID,
            measurement_id=generate_measurement_id(),
            points=(CableLossRow(frequency_ghz="3.5", cable_losses={"cable1": 1.0}),),
        )
        ref = self.repository.save(MeasurementStage.CABLE_LOSS, good)
        base_doc = good.to_dict()

        # 1) cancelled 正文放在合规 <measurement_id>.json 名下：load / load_stage_result / 显式选择全拒。
        cancelled_id = generate_measurement_id()
        cancelled_doc = dict(
            base_doc,
            measurement_id=cancelled_id,
            status="cancelled",
            termination={"intent": "stop", "reason": "stop"},
        )
        cancelled_path = self._write_stage_doc(
            f"{cancelled_id}.json", cancelled_doc
        )
        partial_named_path = self._write_stage_doc(
            f"{good.measurement_id}_partial.json", base_doc
        )
        staging_path = (
            self.paths.cable_loss_results_dir
            / ".resume_staging"
            / f"{good.measurement_id}.op1.tmp.json"
        )
        staging_path.parent.mkdir(parents=True, exist_ok=True)
        staging_path.write_text(json.dumps(base_doc), encoding="utf-8")

        for bad_path in (cancelled_path, partial_named_path, staging_path):
            with self.assertRaises(ValueError):
                self.query.load_stage_result(
                    MeasurementStage.CABLE_LOSS, str(bad_path)
                )
            with self.assertRaises(ValueError):
                load_selected_stage_result(
                    self.repository, "cable_loss", bad_path, label="线损"
                )
            logs: list[str] = []
            self.assertIsNone(
                load_selected_result(
                    str(bad_path),
                    results=self.query,
                    stage="cable_loss",
                    label="线损",
                    log=logs.append,
                )
            )
            self.assertTrue(logs, "拒绝旧部分/暂存文件必须给用户可见日志原因")

        # 2) 正常 completed 文件仍原样加载；文件里出现诱饵 CSV/报告也不会混入校准路径。
        decoy_csv = ref.path.parent / f"{good.measurement_id}.csv"
        decoy_csv.write_text("a,b\n1,2\n", encoding="utf-8")
        loaded = self.query.load_stage_result(
            MeasurementStage.CABLE_LOSS, str(ref.path)
        )
        self.assertIs(loaded.result.status, MeasurementStatus.COMPLETED)
        self.assertEqual(loaded.sha256, ref.sha256)
        self.assertEqual(loaded.result.measurement_id, good.measurement_id)

        # 3) 选择时摘要被改后再次复核拒绝（不回退到最新 completed 文件）。
        from application.dto.measurement_requests import StageResultDigest
        from application.run_stages import StageInputUnavailable

        with self.assertRaises(StageInputUnavailable):
            load_selected_stage_result(
                self.repository,
                MeasurementStage.CABLE_LOSS,
                ref.path,
                digest=StageResultDigest(sha256="0" * 64, size_bytes=ref.size_bytes),
                label="线损",
            )


if __name__ == "__main__":
    unittest.main()
