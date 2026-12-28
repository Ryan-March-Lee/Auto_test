"""步骤 D/6 测试：历史查看/导出与正式运行输入的隔离。

覆盖三条独立职责：

- 历史查看：只读端口只能看到运行目录内已登记的结果，``test_results`` 根目录下的
  旧全局结果文件不再被发现。
- 迁移副本登记：本步骤之后生产代码不再写全局兼容副本；历史目录里的旧文件即使
  存在也不参与历史查看，更不会登记进运行 manifest。
- 正式运行输入：只来自用户显式选择的阶段结果文件；运行内兼容读取仍只认当前运行
  登记的相对路径，更新的全局历史文件不会被隐式选入正式运行。

注意：这里的全局历史文件由测试**直接写入磁盘**，模拟步骤 3 之前已存在的旧数据。
"""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from application.inputs import ResultInputReader
from application.run_stages import RunStageRecorder
from application.ports.gui_data_service import RESULT_SOURCE_RUN
from domain.measurement.values import Decibels
from domain.run.models import CABLE_LOSS_INPUT_PATH, STAGE_CABLE_LOSS
from infrastructure.filesystem.paths import PathService
from infrastructure.gui_data_service import ResultQueryAdapter
from infrastructure.persistence.result_repository import FileMeasurementResultRepository
from infrastructure.persistence.run_history_repository import FileRunHistoryRepository
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.stage_result_repository import FileStageResultRepository


RUN_ID = "20261023T090000Z_a1b2c3d4"
CREATED_AT = datetime(2026, 10, 23, 9, 0, tzinfo=timezone.utc)
RUN_LOSSES = {"1.0": {"cable2": 2.0}}
LEGACY_LOSSES = {"1.0": {"cable2": 99.0}}


class HistoryIsolationTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        self.paths = PathService(self.base)
        self.runs = RunRepository(self.base / "runs")
        self.results = FileMeasurementResultRepository(
            results_directory=self.paths.test_results_dir
        )
        self.adapter = ResultQueryAdapter(
            self.paths,
            run_history=FileRunHistoryRepository(runs=self.runs),
        )

    def _complete_cable_loss(self, *, cable_losses=RUN_LOSSES):
        layout, _manifest = self.runs.create_run(
            {"run_id": RUN_ID}, run_id=RUN_ID, now=CREATED_AT
        )
        recorder = RunStageRecorder(self.runs, RUN_ID)
        recorder.start(STAGE_CABLE_LOSS, now=CREATED_AT)
        recorder.complete(
            STAGE_CABLE_LOSS,
            {
                "run_id": RUN_ID,
                "measurement_type": "cable_loss",
                "status": "completed",
                "cable_losses": cable_losses,
            },
            now=CREATED_AT,
        )
        return layout, recorder

    def _write_global_history_copy(self, cable_losses=LEGACY_LOSSES):
        """直接写一份旧全局历史文件，模拟步骤 3 之前产生的兼容副本。"""
        results_dir = self.paths.test_results_dir
        results_dir.mkdir(parents=True, exist_ok=True)
        path = results_dir / "cable_loss_results.json"
        path.write_text(
            json.dumps(
                {
                    "run_id": RUN_ID,
                    "compatibility_copy": True,
                    "cable_losses": cable_losses,
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_global_history_copy_is_not_browsable_and_not_a_run_input(self):
        layout, _recorder = self._complete_cable_loss()

        copy_path = self._write_global_history_copy()

        # 迁移副本明确标记为非权威兼容结果，且不落在运行目录内。
        payload = json.loads(copy_path.read_text(encoding="utf-8"))
        self.assertTrue(payload["compatibility_copy"])
        self.assertEqual(payload["run_id"], RUN_ID)
        self.assertNotEqual(copy_path.parent.resolve(), layout.run_directory.resolve())

        # 历史查看只列运行目录结果：根目录的旧文件不在列表里。
        rows = self.adapter.list_results()
        self.assertEqual({row.source for row in rows}, {RESULT_SOURCE_RUN})
        self.assertNotIn(copy_path.name, [row.filename for row in rows])
        self.assertEqual(
            self.adapter.load(rows[0].result_id).result.cable_losses(),
            RUN_LOSSES,
        )

        # 它没有被登记进运行 manifest，也不是阶段输入。
        manifest = self.runs.load_manifest(RUN_ID)
        self.assertNotIn(
            "cable_loss_results.json", {item.path for item in manifest.inputs}
        )
        self.assertEqual(
            manifest.stage(STAGE_CABLE_LOSS).result, CABLE_LOSS_INPUT_PATH
        )

    def test_browsed_run_result_is_already_the_formal_result(self):
        """历史查询返回的已经是正式结果 DTO，不需要再解析文档。"""
        from application.dto import CableLossMeasurementResult

        self._complete_cable_loss()

        row = self.adapter.list_results()[0]
        result = self.adapter.load(row.result_id).result

        self.assertIsInstance(result, CableLossMeasurementResult)
        self.assertEqual(result.run_id, RUN_ID)
        self.assertEqual(result.points[0].cable_losses.cable2, Decibels(2.0))

    def test_run_manifest_input_path_stays_inside_the_current_run(self):
        """阶段输入路径始终归属于当前运行目录，不受更新的全局副本影响。

        真实测量链是否消费全局历史文件由
        ``tests/test_driver_mapping_run_stage.py::test_newer_global_history_file_is_not_used_as_formal_input``
        覆盖；这里只验证 manifest 登记的输入路径归属。
        """
        layout, recorder = self._complete_cable_loss()

        self._write_global_history_copy()

        verified = recorder.verified_result_path(STAGE_CABLE_LOSS)

        self.assertEqual(verified, layout.run_directory / CABLE_LOSS_INPUT_PATH)
        verified.relative_to(layout.run_directory)
        self.assertEqual(
            json.loads(verified.read_text(encoding="utf-8"))["cable_losses"],
            RUN_LOSSES,
        )


class PartialResultHistoricalViewOnlyTests(unittest.TestCase):
    """S4.1 旧 results/*_partial.json 与旧运行部分结果仅历史查看，不进正式仓储/校准输入。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = PathService(self.base)
        self.runs = RunRepository(self.base / "runs")
        self.history = FileRunHistoryRepository(runs=self.runs)
        self.stage_repo = FileStageResultRepository(paths=self.paths)
        self.adapter = ResultQueryAdapter(
            self.paths, run_history=self.history, stage_results=self.stage_repo
        )

    def test_old_partial_json_is_historically_readable_but_rejected_as_calibration_input(self):
        run_id = "20261023T100000Z_part0001"
        self.runs.create_run({"run_id": run_id}, run_id=run_id)
        recorder = RunStageRecorder(self.runs, run_id)
        partial_doc = {
            "run_id": run_id, "measurement_type": "cable_loss",
            "status": "cancelled",
            "termination": {"intent": "stop", "reason": "用户停止"},
            "cable_losses": {"1.0": {"cable2": 2.0}},
        }
        recorder.save_partial("cable_loss", partial_doc, now=CREATED_AT)
        recorder.cancel("cable_loss", reason="用户停止", now=CREATED_AT)

        # 1) 历史查看仍能读取它（FileRunHistoryRepository 与 ResultQueryAdapter 原始读取）
        hist_entries = self.history.list_results(run_id)
        self.assertEqual([e.result_id for e in hist_entries], ["results/cable_loss_partial.json"])
        loaded_hist = self.history.load(run_id, "results/cable_loss_partial.json")
        self.assertEqual(loaded_hist["status"], "cancelled")
        raw_bytes = self.history.read_bytes(run_id, "results/cable_loss_partial.json")
        self.assertIn(b"cable_losses", raw_bytes)

        # 2) 阶段结果仓储不列它，也不能加载它（即便复制到阶段目录或使用 *_partial.json 名称）
        self.assertEqual(self.stage_repo.list_results("cable_loss"), ())
        with self.assertRaises(ValueError):
            self.stage_repo.load("cable_loss", self.runs.layout(run_id).run_directory / "results" / "cable_loss_partial.json")

        stage_dir = self.paths.cable_loss_results_dir
        stage_dir.mkdir(parents=True, exist_ok=True)
        (stage_dir / "cable_loss_partial.json").write_text(json.dumps(partial_doc), encoding="utf-8")
        self.assertEqual(self.stage_repo.list_results("cable_loss"), ())
        with self.assertRaises(ValueError):
            self.stage_repo.load("cable_loss", stage_dir / "cable_loss_partial.json")

        # 3) 正式校准输入读取（load_selected_stage_result）拒绝 cancelled/部分/暂存文件；
        # RunStageRecorder.verified_result_path 拒绝未 completed 阶段
        from application.inputs.explicit_stage_input import load_selected_stage_result
        from application.run_stages import StageInputUnavailable

        for bad_path in (stage_dir / "cable_loss_partial.json", self.runs.layout(run_id).run_directory / "results" / "cable_loss_partial.json"):
            with self.assertRaises(ValueError):
                load_selected_stage_result(self.stage_repo, "cable_loss", bad_path, label="线损")

        with self.assertRaises(StageInputUnavailable):
            recorder.verified_result_path("cable_loss")


class S43HistoryCompatibilityIsolationTests(unittest.TestCase):
    """S4.3：部分结果与旧副本在多种目录残留并存时仍不进入正式输入。"""

    def test_partial_in_outputs_does_not_resolve_as_formal_stage_reference(self):
        from application.dto import measurement_result_from_document
        from application.inputs.explicit_stage_input import load_selected_stage_result

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            paths = PathService(base)
            runs = RunRepository(base / "runs")
            run_id = "20261023T110000Z_iso0001"
            layout, _ = runs.create_run({"run_id": run_id}, run_id=run_id)
            recorder = RunStageRecorder(runs, run_id, stage_results=None)
            partial_doc = {
                "run_id": run_id,
                "measurement_type": "cable_loss",
                "status": "cancelled",
                "termination": {"intent": "stop", "reason": "stop"},
                "cable_losses": {"1.0": {"cable2": 1.1}},
            }
            recorder.save_partial("cable_loss", partial_doc, now=CREATED_AT)
            recorder.cancel("cable_loss", reason="用户停止", now=CREATED_AT)

            # 旧部分结果在运行目录只读可读，但 parse 为 DTO 后仍非 completed。
            hist = FileRunHistoryRepository(runs=runs)
            loaded_doc = hist.load(run_id, "results/cable_loss_partial.json")
            dto = measurement_result_from_document(loaded_doc)
            self.assertEqual(dto.status.value, "cancelled")
            self.assertIsNone(runs.load_manifest(run_id).stage("cable_loss").result)

            # 若有人把 partial 内容放到阶段目录伪装成 <id>.json，阶段仓储仍拒加载。
            stage_repo = FileStageResultRepository(paths=paths)
            fake_mid = "20261023T110000Z_abcd1234"
            fake_stage_file = (
                paths.cable_loss_results_dir / f"{fake_mid}.json"
            )
            fake_stage_file.parent.mkdir(parents=True, exist_ok=True)
            fake_doc = dict(loaded_doc, measurement_id=fake_mid, created_at="2026-10-23T11:00:00Z")
            fake_stage_file.write_text(json.dumps(fake_doc), encoding="utf-8")
            self.assertEqual(stage_repo.list_results("cable_loss"), ())
            with self.assertRaises(ValueError):
                load_selected_stage_result(
                    stage_repo, "cable_loss", fake_stage_file, label="线损"
                )
            self.assertFalse(layout.resume_store_path.exists())


if __name__ == "__main__":
    unittest.main()
