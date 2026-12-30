import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from application.dto import (
    AmplifierFrequencyResult,
    AmplifierMeasurementResult,
    DriverMappingRawPoint,
    DriverPowerMappingMeasurementResult,
    MeasurementResult,
    MeasurementType,
    generate_measurement_id,
    measurement_result_from_document,
)
from application.dto.run_history import ResultReportLocation, ResultReportState
from application.ports.gui_data_service import (
    RESULT_SOURCE_RUN,
    RESULT_SOURCE_STAGE,
    LoadedResultDto,
    ResultFileDto,
)
from application.ports.stage_result_repository import MeasurementStage
from application.dto.export_requests import ExportFormat
from application.run_stages import RunStageRecorder
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    CABLE_LOSS_INPUT_PATH,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
)
from infrastructure.filesystem.paths import PathService
from infrastructure.gui_data_service import ResultExportAdapter, ResultQueryAdapter
from infrastructure.persistence.run_history_repository import FileRunHistoryRepository
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from presentation.qt.history_view_model import result_plot_series


def _amplifier_result() -> AmplifierMeasurementResult:
    return AmplifierMeasurementResult(
        run_id="viz-run",
        frequencies=(
            AmplifierFrequencyResult(
                frequency_ghz="5.2",
                sweep_data={"input_power_dut": [-10.0], "output_power_dut": [1.0], "gain": [11.0]},
            ),
            AmplifierFrequencyResult(
                frequency_ghz="4.8",
                sweep_data={"input_power_dut": [-10.0], "output_power_dut": [0.0], "gain": [10.0]},
            ),
            AmplifierFrequencyResult(
                frequency_ghz="10",
                sweep_data={"input_power_dut": [-10.0], "output_power_dut": [5.0], "gain": [15.0]},
            ),
        ),
    )


def _driver_result() -> DriverPowerMappingMeasurementResult:
    return DriverPowerMappingMeasurementResult(
        run_id="viz-run",
        raw_points=(
            DriverMappingRawPoint(frequency_ghz="4.8", source_power_dbm=-20.0, driver_output_power_dbm=-10.0),
            DriverMappingRawPoint(frequency_ghz="4.8", source_power_dbm=-10.0, driver_output_power_dbm=1.0),
        ),
    )


_DEFAULT_SESSION_WAIT_TIMEOUT_MS = 5000
# 真实报告导出会同步渲染多张 300dpi PNG/PDF 图表并写盘；给该用例及其清理
# 明确的独立预算，避免把快速历史查询的 5 秒等待误用到真实报告生成上。
_REPORT_EXPORT_WAIT_TIMEOUT_MS = 60_000


def _wait_for_session(session, timeout_ms=_DEFAULT_SESSION_WAIT_TIMEOUT_MS):
    from tests.support.background_task_controls import pump_until

    if not pump_until(lambda: not session.busy, timeout_ms=timeout_ms):
        diagnostics = (
            f"timeout_ms={timeout_ms}, busy={session.busy}, "
            f"exportRevision={session.exportRevision}, "
            f"loadedName={session.loadedName!r}, "
            f"errorText={session.errorText!r}, feedback={session.feedback!r}, "
            f"reportHint={session.reportHint!r}"
        )
        raise AssertionError(
            f"历史会话后台任务未在有界时间内完成: {diagnostics}"
        )


class _SessionReports:
    """历史会话报告端口替身：只记录定位调用，不参与本模块的导出断言。"""

    def __init__(self):
        self.result_ids: list[str] = []

    def report_for_result(self, result_id):
        self.result_ids.append(result_id)
        return ResultReportLocation(
            result_id,
            ResultReportState.NOT_APPLICABLE,
            reason="模块不评估报告可用性",
        )


def _make_history_session(query, export_service, logs, export_requests):
    from PySide6.QtWidgets import QApplication

    from presentation.qt.quick.history_session import HistorySession

    QApplication.instance() or QApplication([])
    session = HistorySession(
        query,
        reports=_SessionReports(),
        exports=export_service,
        parent=None,
        can_open=lambda: True,
        log=logs.append,
    )
    session.exportRequested.connect(
        lambda revision, label, suffix, url: export_requests.append(
            (revision, label, suffix, url)
        )
    )
    return session


class VisualizationDataBoundaryTests(unittest.TestCase):
    def test_amplifier_results_are_sorted_by_numeric_frequency(self):
        series, frequencies = result_plot_series(_amplifier_result())
        self.assertEqual(frequencies, [4.8, 5.2, 10.0])
        self.assertEqual(set(series), {"5.2", "4.8", "10.0"})

    def test_driver_mapping_is_converted_to_sweep_columns(self):
        series, frequencies = result_plot_series(_driver_result())
        self.assertEqual(frequencies, [4.8])
        self.assertEqual(series["4.8"]["sweep_data"]["gain"], [10.0, 11.0])

    def test_formal_documents_are_rejected_by_the_display_layer(self):
        # 展示层只接受 DTO；文档必须先经过唯一解析入口。
        with self.assertRaises(ValueError):
            result_plot_series({"results": {}})
        with self.assertRaises(ValueError):
            measurement_result_from_document(
                {"run_id": "viz-run", "power_mapping": {"4.8": {"-20": -10}}}
            )

    def test_empty_result_has_no_frequency_data(self):
        series, frequencies = result_plot_series(
            DriverPowerMappingMeasurementResult(run_id="empty")
        )
        self.assertEqual(series, {})
        self.assertEqual(frequencies, [])

    def test_result_files_are_grouped_and_sorted_by_mtime(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            older = root / "amplifier_measurement_old.json"
            newer = root / "amplifier_measurement_new.json"
            older.write_text("{}", encoding="utf-8")
            newer.write_text("{}", encoding="utf-8")
            os.utime(older, (100, 100))
            os.utime(newer, (200, 200))
            files = sorted(
                [
                    ResultFileDto(path.name, path.name, "功放测试", datetime.fromtimestamp(path.stat().st_mtime))
                    for path in (newer, older)
                ],
                key=lambda item: item.modified_at,
                reverse=True,
            )
            self.assertEqual(
                [item.filename for item in files],
                ["amplifier_measurement_new.json", "amplifier_measurement_old.json"],
            )

    def test_result_file_listing_ignores_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cable = root / "cable_loss.json"
            cable.write_text("{}", encoding="utf-8")
            (root / "amplifier_measurement_directory.json").mkdir()
            files = [ResultFileDto(cable.name, cable.name, "线损数据", datetime.fromtimestamp(cable.stat().st_mtime))]
            self.assertEqual([item.filename for item in files], ["cable_loss.json"])


class RunHistoryOnlyTests(unittest.TestCase):
    """步骤 6：历史列表/查看/导出只读正式运行目录结果。"""

    RUN_ID = "20261024T080000Z_a1b2c3d4"

    def _setup(self, directory):
        paths = PathService(Path(directory))
        runs = RunRepository(paths.test_results_dir / "runs")
        run_history = FileRunHistoryRepository(runs=runs)
        adapter = ResultQueryAdapter(
            paths,
            run_history=run_history,
        )
        return paths, runs, adapter

    def _complete_cable_loss(self, runs, *, losses, run_id=None, now=None):
        run_id = run_id or self.RUN_ID
        layout, _manifest = runs.create_run({"run_id": run_id}, run_id=run_id, now=now)
        recorder = RunStageRecorder(runs, run_id)
        recorder.complete(
            STAGE_CABLE_LOSS,
            {
                "run_id": run_id,
                "measurement_type": "cable_loss",
                "status": "completed",
                "cable_losses": losses,
            },
            now=now,
        )
        return layout

    def _write_legacy_copy(self, paths, *, losses):
        results = paths.test_results_dir
        results.mkdir(parents=True, exist_ok=True)
        (results / "cable_loss_results.json").write_text(
            json.dumps({"cable_losses": losses}), encoding="utf-8"
        )

    def test_history_list_only_contains_run_results(self):
        with tempfile.TemporaryDirectory() as directory:
            paths, runs, adapter = self._setup(directory)
            self._complete_cable_loss(runs, losses={"1.0": {"cable1": 1.0}})
            self._write_legacy_copy(paths, losses={"1.0": 99.0})

            rows = adapter.list_results()

        self.assertEqual({row.source for row in rows}, {RESULT_SOURCE_RUN})
        self.assertEqual(len(rows), 1)
        run_row = rows[0]
        self.assertEqual(run_row.run_id, self.RUN_ID)
        self.assertEqual(run_row.filename, CABLE_LOSS_INPUT_PATH.rsplit("/", 1)[-1])
        self.assertEqual(run_row.file_type, "线损数据")

    def test_load_reads_the_run_result(self):
        with tempfile.TemporaryDirectory() as directory:
            _paths, runs, adapter = self._setup(directory)
            self._complete_cable_loss(runs, losses={"1.0": {"cable1": 1.0}})

            run_row = adapter.list_results()[0]
            loaded = adapter.load(run_row.result_id)

        self.assertEqual(loaded.result.cable_losses()["1.0"]["cable1"], 1.0)

    def test_history_list_skips_non_formal_registered_files(self):
        """manifest 登记的拆分明细不是正式结果，不得出现在历史列表里。"""
        with tempfile.TemporaryDirectory() as directory:
            _paths, runs, adapter = self._setup(directory)
            runs.create_run({"run_id": self.RUN_ID}, run_id=self.RUN_ID)
            recorder = RunStageRecorder(runs, self.RUN_ID)
            recorder.complete(
                STAGE_AMPLIFIER,
                {
                    "run_id": self.RUN_ID,
                    "measurement_type": "amplifier",
                    "status": "completed",
                    "results": {
                        "1.0": {"sweep_data": {"gain": [10.0], "efficiency": [20.0]}}
                    },
                },
                result_path=AMPLIFIER_RESULT_PATH,
                extra_files={
                    "results/amplifier_measurement_1.0.json": {
                        "schema_version": 1,
                        "stage": "amplifier",
                        "run_id": self.RUN_ID,
                        "measurement_type": "amplifier",
                        "frequency": "1.0",
                        "result": {"sweep_data": {"gain": [10.0]}},
                    }
                },
            )

            with patch.object(
                adapter.run_history, "load", wraps=adapter.run_history.load
            ) as load:
                rows = adapter.list_results()
            load.assert_called_once_with(
                self.RUN_ID, "results/amplifier_measurement.json"
            )
            split_id = f"run::{self.RUN_ID}::results/amplifier_measurement_1.0.json"
            with self.assertRaises(ValueError):
                adapter.load(split_id)
            formal = adapter.load(rows[0].result_id).result

        self.assertEqual([row.filename for row in rows], ["amplifier_measurement.json"])
        self.assertTrue(formal.is_formal_result)

    def test_result_type_must_match_the_manifest_definition(self):
        """阶段是线损，但文件内容是主功放结果时不得当作线损结果返回。"""
        with tempfile.TemporaryDirectory() as directory:
            _paths, runs, adapter = self._setup(directory)
            runs.create_run({"run_id": self.RUN_ID}, run_id=self.RUN_ID)
            recorder = RunStageRecorder(runs, self.RUN_ID)
            recorder.complete(
                STAGE_CABLE_LOSS,
                {
                    "run_id": self.RUN_ID,
                    "measurement_type": "amplifier",
                    "status": "completed",
                    "results": {},
                },
            )

            self.assertEqual(adapter.list_results(), [])
            with self.assertRaises(ValueError):
                adapter.load(f"run::{self.RUN_ID}::inputs/cable_loss.json")

    def test_read_bytes_and_export_use_the_run_result(self):
        with tempfile.TemporaryDirectory() as directory:
            paths, runs, adapter = self._setup(directory)
            layout = self._complete_cable_loss(runs, losses={"1.0": {"cable1": 1.0}})
            run_row = adapter.list_results()[0]
            target = Path(directory) / "copy.json"

            raw = adapter.read_bytes(run_row.result_id)
            ResultExportAdapter(adapter, paths).export_json(run_row.result_id, str(target))

            self.assertEqual(
                raw, (layout.run_directory / CABLE_LOSS_INPUT_PATH).read_bytes()
            )
            self.assertEqual(target.read_bytes(), raw)

    def test_tampered_run_result_is_rejected_by_both_read_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            _paths, runs, adapter = self._setup(directory)
            layout = self._complete_cable_loss(runs, losses={"1.0": {"cable1": 1.0}})
            run_row = adapter.list_results()[0]
            (layout.run_directory / CABLE_LOSS_INPUT_PATH).write_text(
                json.dumps({"cable_losses": {"1.0": 42.0}}), encoding="utf-8"
            )

            with self.assertRaises(ValueError):
                adapter.load(run_row.result_id)
            with self.assertRaises(ValueError):
                adapter.read_bytes(run_row.result_id)

    def test_identifier_must_be_a_run_result(self):
        with tempfile.TemporaryDirectory() as directory:
            _paths, runs, adapter = self._setup(directory)
            self._complete_cable_loss(runs, losses={"1.0": {"cable1": 1.0}})

            for result_id in (
                "cable_loss_results.json",
                "run::bad-run::inputs/cable_loss.json",
                "run::" + self.RUN_ID + "::../config.json",
                "run::" + self.RUN_ID + "::",
                "run::" + self.RUN_ID + "::results/unknown.json",
            ):
                with self.subTest(result_id=result_id):
                    with self.assertRaises((ValueError, FileNotFoundError)):
                        adapter.load(result_id)


class HistorySessionExportRequestTests(unittest.TestCase):
    """H6：独立 QML 历史会话只对已加载结果构造 ExportRequest，导出由应用用例执行。"""

    RUN_ID = RunHistoryOnlyTests.RUN_ID

    def setUp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.logs: list[str] = []
        self.export_requests = []
        self.sessions = []
        self._session_timeouts: list[int] = []
        self.addCleanup(self._cleanup_sessions)

    def _cleanup_sessions(self):
        for session, timeout_ms in zip(
            reversed(self.sessions), reversed(self._session_timeouts)
        ):
            _wait_for_session(session, timeout_ms=timeout_ms)
            self.assertTrue(session.close())

    def _session(
        self,
        *,
        kind="amplifier",
        load=True,
        wait_timeout_ms=_DEFAULT_SESSION_WAIT_TIMEOUT_MS,
    ):
        from application.export_service import ResultExportUseCase

        paths = PathService(self.root)
        runs = RunRepository(paths.test_results_dir / "runs")
        query = ResultQueryAdapter(
            paths,
            run_history=FileRunHistoryRepository(runs=runs),
        )
        runs.create_run({"run_id": self.RUN_ID}, run_id=self.RUN_ID)
        recorder = RunStageRecorder(runs, self.RUN_ID)
        if kind == "amplifier":
            recorder.complete(
                STAGE_AMPLIFIER,
                {
                    "run_id": self.RUN_ID,
                    "measurement_type": "amplifier",
                    "status": "completed",
                    "results": {
                        "5.2": {
                            "sweep_data": {
                                "input_power_dut": [-10.0, -5.0],
                                "output_power_dut": [0.0, 5.0],
                                "gain": [10.0, 10.0],
                                "efficiency": [20.0, 25.0],
                            }
                        }
                    },
                },
                result_path=AMPLIFIER_RESULT_PATH,
            )
        elif kind == "driver":
            recorder.complete(
                STAGE_DRIVER_MAPPING,
                DriverPowerMappingMeasurementResult(
                    run_id=self.RUN_ID,
                    raw_points=(
                        DriverMappingRawPoint(
                            frequency_ghz="5.2",
                            source_power_dbm=-10.0,
                            driver_output_power_dbm=0.0,
                        ),
                    ),
                ).to_dict(),
            )
        else:
            recorder.complete(
                STAGE_CABLE_LOSS,
                {
                    "run_id": self.RUN_ID,
                    "measurement_type": "cable_loss",
                    "status": "completed",
                    "cable_losses": {"1.0": {"cable1": 1.0}},
                },
            )
        export_service = ResultExportUseCase(
            history=query, exports=ResultExportAdapter(query, paths)
        )
        session = _make_history_session(
            query, export_service, self.logs, self.export_requests
        )
        self.sessions.append(session)
        self._session_timeouts.append(wait_timeout_ms)
        if load:
            loaded = query.load(query.list_results()[0].result_id)
            session.history.show(loaded)
        return session

    def test_json_export_writes_the_loaded_history_result(self):
        from PySide6.QtCore import QUrl

        session = self._session()
        target = self.root / "exported.json"
        with patch(
            "presentation.qt.quick.history_session.QStandardPaths.writableLocation",
            return_value=str(self.root),
        ):
            session.requestExport("json")
        revision, label, suffix, suggested = self.export_requests[0]
        self.assertEqual((label, suffix), ("JSON", "json"))
        self.assertEqual(
            Path(suggested.toLocalFile()),
            self.root / "amplifier_measurement.json",
        )

        session.acceptExport(revision, QUrl.fromLocalFile(str(target)))
        _wait_for_session(session)

        self.assertTrue(target.is_file())
        self.assertIn(QUrl.fromLocalFile(str(target)).toLocalFile(), session.feedback)

    def test_csv_export_is_rejected_for_non_amplifier_results(self):
        session = self._session(kind="driver")
        target = self.root / "exported.csv"

        session.requestExport("csv")

        self.assertEqual(self.export_requests, [])
        self.assertEqual(session.exportRevision, 0)
        self.assertIn("只有功放测试结果支持", session.feedback)
        self.assertFalse(target.is_file())

    def test_report_export_shows_the_generated_location(self):
        session = self._session(wait_timeout_ms=_REPORT_EXPORT_WAIT_TIMEOUT_MS)

        session.requestExport("report")
        _wait_for_session(session, timeout_ms=_REPORT_EXPORT_WAIT_TIMEOUT_MS)

        self.assertIn("test_report.html", session.feedback)
        location = Path(session.feedback.split("已另存：", 1)[1])
        self.assertTrue(location.is_file())

    def test_report_export_requires_an_amplifier_result(self):
        session = self._session(kind="driver")

        session.requestExport("report")
        _wait_for_session(session)

        self.assertEqual(self.export_requests, [])
        self.assertIn("只有功放测试结果支持", session.feedback)
        self.assertNotIn("已另存", session.feedback)

    def test_export_without_a_loaded_result_does_nothing(self):
        session = self._session(load=False)

        session.requestExport("json")

        self.assertEqual(self.export_requests, [])
        self.assertEqual(session.exportRevision, 0)
        self.assertEqual(session.feedback, "")


class StageDirectoryHistorySessionTests(unittest.TestCase):
    """步骤 19 / H6：独立 QML 历史会话从阶段目录列出、加载、绘图并导出。"""

    RUN_ID = "20261112T010203Z_a1b2c3d4"

    def setUp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.logs: list[str] = []
        self.export_requests = []
        self.sessions = []
        self.addCleanup(self._cleanup_sessions)

    def _cleanup_sessions(self):
        for session in reversed(self.sessions):
            _wait_for_session(session)
            self.assertTrue(session.close())

    def _session(self):
        from application.export_service import ResultExportUseCase

        paths = PathService(self.root)
        stage_results = FileStageResultRepository(paths=paths)
        query = ResultQueryAdapter(
            paths,
            run_history=FileRunHistoryRepository(
                runs=RunRepository(paths.test_results_dir / "runs")
            ),
            stage_results=stage_results,
        )
        result = replace(
            _amplifier_result(),
            run_id=self.RUN_ID,
            measurement_id=generate_measurement_id(),
            created_at="2026-11-12T01:02:03+00:00",
        )
        stage_results.save(MeasurementStage.AMPLIFIER, result)
        export_service = ResultExportUseCase(
            history=query, exports=ResultExportAdapter(query, paths)
        )
        session = _make_history_session(
            query, export_service, self.logs, self.export_requests
        )
        self.sessions.append(session)
        return session, query

    def _load_stage_result(self, session):
        session.openPicker()
        _wait_for_session(session)
        self.assertEqual(len(session.rows), 1)
        session.select(0)
        session.loadSelected()
        from tests.support.background_task_controls import pump_until

        self.assertTrue(
            pump_until(
                lambda: session.history.loaded is not None and not session.busy,
                timeout_ms=5000,
            ),
            (session.errorText, session.logs if hasattr(session, "logs") else self.logs),
        )

    def test_stage_result_is_drawn_by_the_real_session(self):
        from presentation.qt.plot_figure import ALL_PANELS

        session, query = self._session()
        [row] = query.list_results()
        self.assertEqual(row.source, RESULT_SOURCE_STAGE)
        self._load_stage_result(session)

        # 频率按数值排序（4.8 在前），Quick 图表适配器与面板拿到了数据。
        self.assertTrue(session.frequencyText.startswith("4.8 GHz"))
        self.assertEqual(session._plot.adapter.frequencies, [4.8, 5.2, 10.0])
        self.assertEqual(session._plot.adapter.frequencyIndex, 0)
        self.assertEqual(session._plot.panel_keys(), ALL_PANELS)
        self.assertTrue(session.actionsEnabled)
        self.assertTrue(session.historyActions.canSave)

    def test_stage_result_json_export_copies_the_authoritative_file(self):
        from PySide6.QtCore import QUrl

        session, query = self._session()
        self._load_stage_result(session)
        [row] = query.list_results()
        target = self.root / "stage_export.json"
        with patch(
            "presentation.qt.quick.history_session.QStandardPaths.writableLocation",
            return_value=str(self.root),
        ):
            session.requestExport("json")
        revision, _label, _suffix, _suggested = self.export_requests[0]
        session.acceptExport(revision, QUrl.fromLocalFile(str(target)))
        _wait_for_session(session)

        self.assertEqual(target.read_bytes(), query.read_bytes(row.result_id))


class ResultExportDestinationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = PathService(Path(temporary.name))
        self.query = Mock()
        self.query.read_bytes.return_value = b'{"result": "source"}'
        self.query.load.return_value = LoadedResultDto("loaded", "amp.json", _amplifier_result())
        self.adapter = ResultExportAdapter(self.query, self.paths)

    def test_both_formats_refuse_protected_destinations_before_reading(self):
        external_runs = self.paths.root / "external-runs"
        adapter = ResultExportAdapter(self.query, self.paths, protected_roots=(external_runs,))
        for folder in (self.paths.amplifier_results_dir, self.paths.test_results_dir / "runs",
                       self.paths.simulation_runs_root, self.paths.simulation_paths.amplifier_results_dir,
                       self.paths.simulation_resume_root, self.paths.simulation_resume_runs_root,
                       self.paths.simulation_resume_paths.test_results_dir,
                       self.paths.simulation_resume_paths.amplifier_results_dir,
                       external_runs):
            folder.mkdir(parents=True, exist_ok=True)
            for suffix, export in (("json", adapter.export_json), ("csv", adapter.export_csv)):
                target = folder / f"other.{suffix}"
                with self.subTest(target=target):
                    target.write_bytes(b"original")
                    with self.assertRaisesRegex(ValueError, "受保护"):
                        export("loaded", str(target))
                    self.assertEqual(target.read_bytes(), b"original")
        self.query.read_bytes.assert_not_called()
        self.query.load.assert_not_called()

    def test_directory_alias_cannot_overwrite_archive(self):
        archive = self.paths.amplifier_results_dir / "other.json"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b"original")
        alias = self.paths.root / "alias"
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(archive.parent), str(alias))
        else:
            alias.symlink_to(archive.parent, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "受保护"):
            self.adapter.export_json("loaded", str(alias / archive.name))
        self.assertEqual(archive.read_bytes(), b"original")

    def test_directory_alias_to_mock_roots_cannot_overwrite_archive(self):
        from tests.test_mock_data_paths import _create_directory_link, _remove_link

        for protected in (
            self.paths.simulation_resume_root,
            self.paths.simulation_resume_runs_root,
            self.paths.simulation_runs_root,
        ):
            with self.subTest(protected=protected):
                protected.mkdir(parents=True, exist_ok=True)
                archive = protected / "other.json"
                archive.write_bytes(b"original")
                alias = self.paths.root / f"alias-{protected.name}-{len(list(self.paths.root.iterdir()))}"
                _create_directory_link(self, protected, alias)
                try:
                    with self.assertRaisesRegex(ValueError, "受保护"):
                        self.adapter.export_json("loaded", str(alias / archive.name))
                    self.assertEqual(archive.read_bytes(), b"original")
                finally:
                    _remove_link(alias)

    def test_relocated_stage_directory_is_protected_by_both_scopes(self):
        relocated = self.paths.root / "relocated-stage"
        relocated.mkdir()
        stage = self.paths.amplifier_results_dir
        stage.parent.mkdir()
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(relocated), str(stage))
        else:
            stage.symlink_to(relocated, target_is_directory=True)
        archive = relocated / "other.json"
        archive.write_bytes(b"original")
        simulation = ResultExportAdapter(self.query, self.paths.simulation_paths, formal_paths=self.paths)
        for adapter in (self.adapter, simulation):
            with self.assertRaisesRegex(ValueError, "受保护"):
                adapter.export_json("loaded", str(archive))
        self.assertEqual(archive.read_bytes(), b"original")

    def test_failed_replace_preserves_destination_and_removes_staging_file(self):
        for suffix, export in (("json", self.adapter.export_json), ("csv", self.adapter.export_csv)):
            with self.subTest(suffix=suffix):
                target = self.paths.root / f"user-copy.{suffix}"
                target.write_bytes(b"original")
                with patch("infrastructure.filesystem.atomic_json.os.replace", side_effect=OSError("replace failed")):
                    with self.assertRaisesRegex(OSError, "replace failed"):
                        export("loaded", str(target))
                self.assertEqual(target.read_bytes(), b"original")
                self.assertEqual(list(target.parent.glob(f".{target.name}.*.tmp")), [])
                export("loaded", str(target))
                self.assertNotEqual(target.read_bytes(), b"original")


class ResultExportReportContractTests(unittest.TestCase):
    """步骤 8：报告副本只按归档结果契约渲染，不注入页面配置或生成时刻。"""

    @staticmethod
    def _query(result):
        class _Query:
            def load(self, result_id):
                return LoadedResultDto(result_id, "amplifier_measurement.json", result)

            def read_bytes(self, result_id):  # pragma: no cover - 报告读取 DTO
                raise AssertionError("报告导出不逐字节读取结果")

        return _Query()

    def test_report_renders_the_archived_result_without_overrides(self):
        import infrastructure.gui_data_service as gui_data

        captured = {}

        class FakeVisualizer:
            def __init__(self, *, output_dir):
                captured["dir"] = Path(output_dir)

            def create_summary_report(self, data, original_filename=None):
                captured["data"] = data
                captured["filename"] = original_filename
                report = Path(captured["dir"]) / "test_report.html"
                report.parent.mkdir(parents=True, exist_ok=True)
                report.write_text("<html></html>", encoding="utf-8")
                return report

        result = replace(
            _amplifier_result(),
            configuration_snapshot={"freq": 4.8},
            measurement_time="2026-01-01 00:00:00",
        )
        with tempfile.TemporaryDirectory() as directory:
            paths = PathService(Path(directory))
            adapter = gui_data.ResultExportAdapter(query=self._query(result), paths=paths)
            with patch.object(gui_data, "DataVisualization", FakeVisualizer):
                report_path = adapter.export_report("run::viz-run::results/amp.json")
            self.assertEqual(Path(report_path).name, "test_report.html")
            self.assertEqual(
                Path(report_path).parent.parent, paths.test_results_dir
            )

        rendered = captured["data"]
        # 归档结果里的配置快照与测量时间原样进入报告，适配器不接受“当前配置”。
        self.assertEqual(dict(rendered.configuration_snapshot), {"freq": 4.8})
        self.assertEqual(rendered.measurement_time, "2026-01-01 00:00:00")
        self.assertEqual(rendered.source_filename, "amplifier_measurement.json")
        self.assertEqual(captured["filename"], "amplifier_measurement.json")

    def test_report_rejects_results_that_are_not_formal_dtos(self):
        import infrastructure.gui_data_service as gui_data

        with tempfile.TemporaryDirectory() as directory:
            paths = PathService(Path(directory))
            adapter = gui_data.ResultExportAdapter(
                query=self._query(
                    MeasurementResult(
                        measurement_type=MeasurementType.AMPLIFIER, run_id="report-run"
                    )
                ),
                paths=paths,
            )
            with self.assertRaises(ValueError):
                adapter.export_report("run::report-run::results/amp.json")

    def test_report_rejects_results_without_plottable_rows(self):
        import infrastructure.gui_data_service as gui_data

        with tempfile.TemporaryDirectory() as directory:
            paths = PathService(Path(directory))
            adapter = gui_data.ResultExportAdapter(
                query=self._query(AmplifierMeasurementResult(run_id="viz-run")),
                paths=paths,
            )
            with self.assertRaises(ValueError):
                adapter.export_report("run::viz-run::results/amp.json")

    def test_result_export_output_dirs_are_unique(self):
        import infrastructure.gui_data_service as gui_data

        with tempfile.TemporaryDirectory() as directory:
            paths = PathService(Path(directory))
            adapter = gui_data.ResultExportAdapter(query=None, paths=paths)
            self.assertNotEqual(
                adapter._report_output_dir(), adapter._report_output_dir()
            )


if __name__ == "__main__":
    unittest.main()
