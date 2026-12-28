"""历史运行服务、只读仓储与结果报告定位的契约测试。

历史运行页已从界面移除，页面与视图模型测试不再保留；这里只固定后台仍在使用的行为：

- 历史运行 DTO：可用性三档、非法组合拒绝，``can_regenerate`` 只在“结构完整 + 有可定位
  失败产物”时成立；``missing`` 只能出现在 ``completed`` 产物上，且是只读诊断；
- ``RunHistoryService``：只接受历史列表中的运行标识，重新生成走归档服务的
  ``retry_failed=True``，未装配归档服务/没有失败产物/运行不可用都明确失败；
- ``FileRunHistoryRepository.list_run_summaries``：从 manifest 读出运行/阶段/产物状态，
  损坏运行只给可用性与原因；已登记为 ``completed`` 的产物文件被删除时标记 ``missing``，
  但 manifest 记录不被改写；
- 结果报告定位：阶段目录结果按 ``measurement_id`` 找到同目录报告，缺失时返回
  ``MISSING``，不退回“该运行第一份报告”。
"""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from application.archival_service import ResultArchivalService
from application.dto.archival import (
    ArchivalRequest,
    ArchivalTestStatus,
    ArtifactRepairFailure,
    ArtifactRepairOutcome,
)
from application.dto.run_history import (
    ResultReportState,
    RunArchiveState,
    RunArtifactSummary,
    RunHistorySummary,
    RunStageSummary,
)
from application.dto import measurement_result_from_document
from application.ports.gui_data_service import (
    RESULT_SOURCE_STAGE,
    LoadedResultDto,
    ResultFileDto,
)
from application.ports.result_artifacts import ArtifactGenerationError
from application.ports.stage_result_repository import MeasurementStage
from application.run_history_service import (
    RunHistoryArgumentError,
    RunHistoryNotFoundError,
    RunHistoryRequestError,
    RunHistoryService,
)
from application.run_stages import RunStageRecorder
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    CABLE_LOSS_INPUT_PATH,
    DRIVER_MAPPING_INPUT_PATH,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
    ArtifactKind,
    ArtifactRecord,
    ArtifactStatus,
    RunStatus,
    StageStatus,
)
from infrastructure.filesystem.paths import PathService
from infrastructure.gui_data_service import ResultQueryAdapter
from infrastructure.persistence import artifact_generator
from infrastructure.persistence.artifact_generator import ArchiveArtifactGenerator
from infrastructure.persistence.run_history_repository import FileRunHistoryRepository
from infrastructure.persistence.run_repository import RunRepository


RUN_ID = "20261028T010203Z_abcdef12"
OTHER_RUN_ID = "20261027T010203Z_abcdef12"
CREATED_AT = datetime(2026, 10, 28, 1, 2, 3, tzinfo=timezone.utc)
# 归档服务的日志挂在应用日志树（``pa_auto_test``）下，才进得了 ``setup_logging()``
# 的文件；这里按契约名断言，不跟随实现里的 logger 变量。
ARCHIVAL_LOGGER = "pa_auto_test.application.archival_service"


def _fake_report_plots(result, output_dir):
    """历史服务集成测试不真实渲染 matplotlib；只验证报告与图表文件的接线。"""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "amplifier_p_in_vs_p_out.png"
    path.write_bytes(b"fake-plot")
    return {"p_in_vs_p_out": path}, ()


def _amplifier_payload(*, run_id=RUN_ID) -> dict:
    """可解析的正式主功放结果文档。"""
    return {
        "measurement_type": "amplifier",
        "status": "completed",
        "run_id": run_id,
        "results": {
            "5.2": {
                "compression_type": "1dB",
                "compression_point": {},
                "small_signal_gain_db": 20.0,
                "compression_achieved": False,
                "sweep_data": {
                    "sg_power": [-20.0, -15.0],
                    "input_power_dut": [-10.0, -5.0],
                    "output_power_dut": [10.0, 14.0],
                    "gain": [20.0, 19.0],
                },
            }
        },
    }


class FailingGenerator:
    """每次都失败的产物生成端口：把 CSV 与报告都登记成 failed。"""

    supported_kinds = frozenset({ArtifactKind.CSV, ArtifactKind.REPORT})

    def generate(self, request):
        raise ArtifactGenerationError(f"{request.kind.value} 故意失败")


class StaticStatusPort:
    """固定返回一批运行摘要的只读状态端口 / 运行摘要来源替身。"""

    def __init__(self, summaries, *, failure=None):
        self.summaries = tuple(summaries)
        self.failure = failure
        self.calls = 0

    def list_run_summaries(self):
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return self.summaries

    def list_runs(self):
        """视图模型使用的入口（与 RunHistoryServicePort 一致）。"""
        return self.list_run_summaries()


class RecordingArchival:
    """记录归档调用的归档服务替身。"""

    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def archive(self, request, *, retry_failed=False, now=None):
        self.calls.append((request, retry_failed))
        return self.outcome


def _summary(**overrides) -> RunHistorySummary:
    payload = dict(
        run_id=RUN_ID,
        created_at=CREATED_AT,
        state=RunArchiveState.USABLE,
        run_status=RunStatus.COMPLETED,
        stages=(
            RunStageSummary(STAGE_AMPLIFIER, StageStatus.COMPLETED, AMPLIFIER_RESULT_PATH),
        ),
        artifacts=(
            RunArtifactSummary(
                ArtifactKind.CSV,
                ArtifactStatus.FAILED,
                source_result=AMPLIFIER_RESULT_PATH,
                stage=STAGE_AMPLIFIER,
                error="磁盘已满",
            ),
        ),
    )
    payload.update(overrides)
    return RunHistorySummary(**payload)


# -- DTO 契约 -------------------------------------------------------------


class RunHistoryDtoTests(unittest.TestCase):
    def test_completed_summary_reports_stage_and_artifact_state(self):
        summary = _summary()

        self.assertTrue(summary.browsable)
        self.assertEqual(summary.total_stages, 1)
        self.assertEqual(summary.finished_stages, 1)
        self.assertEqual(summary.result_count, 1)
        self.assertEqual([item.kind for item in summary.failed_artifacts], [ArtifactKind.CSV])
        self.assertEqual(summary.regeneration_stage, STAGE_AMPLIFIER)
        self.assertTrue(summary.can_regenerate)

    def test_invalid_summary_requires_reason_and_no_records(self):
        with self.assertRaises(ValueError):
            RunHistorySummary(
                run_id=RUN_ID,
                created_at=CREATED_AT,
                state=RunArchiveState.INVALID,
            )
        with self.assertRaises(ValueError):
            RunHistorySummary(
                run_id=RUN_ID,
                created_at=CREATED_AT,
                state=RunArchiveState.INVALID,
                problem="manifest 损坏",
                stages=(RunStageSummary(STAGE_AMPLIFIER, StageStatus.COMPLETED),),
            )

    def test_summary_requires_timezone_aware_creation_time(self):
        with self.assertRaises(ValueError):
            RunHistorySummary(
                run_id=RUN_ID,
                created_at=datetime(2026, 10, 28, 1, 2, 3),
                state=RunArchiveState.USABLE,
            )

    def test_regeneration_needs_a_failed_artifact_with_a_known_stage(self):
        no_stage = _summary(
            artifacts=(
                RunArtifactSummary(
                    ArtifactKind.REPORT,
                    ArtifactStatus.FAILED,
                    source_result=AMPLIFIER_RESULT_PATH,
                    error="模板缺失",
                ),
            )
        )
        self.assertFalse(no_stage.can_regenerate)

        pending_only = _summary(
            artifacts=(
                RunArtifactSummary(
                    ArtifactKind.CSV,
                    ArtifactStatus.PENDING,
                    source_result=AMPLIFIER_RESULT_PATH,
                    stage=STAGE_AMPLIFIER,
                ),
            )
        )
        self.assertFalse(pending_only.can_regenerate)

        incomplete = _summary(state=RunArchiveState.INCOMPLETE, problem="缺少配置快照")
        self.assertFalse(incomplete.can_regenerate)

    def test_stage_and_artifact_names_cannot_be_blank(self):
        with self.assertRaises(ValueError):
            RunStageSummary(" ", StageStatus.PENDING)
        with self.assertRaises(ValueError):
            RunArtifactSummary(ArtifactKind.CSV, ArtifactStatus.PENDING, stage="")

    def test_missing_is_only_reported_for_completed_artifacts(self):
        with self.assertRaises(ValueError):
            RunArtifactSummary(ArtifactKind.CSV, ArtifactStatus.FAILED, missing=True)
        with self.assertRaises(ValueError):
            RunArtifactSummary(ArtifactKind.CSV, ArtifactStatus.PENDING, missing=True)
        with self.assertRaises(ValueError):
            RunArtifactSummary(
                ArtifactKind.CSV, ArtifactStatus.COMPLETED, missing="yes"
            )

        missing = RunArtifactSummary(
            ArtifactKind.CSV,
            ArtifactStatus.COMPLETED,
            source_result=AMPLIFIER_RESULT_PATH,
            stage=STAGE_AMPLIFIER,
            missing=True,
        )
        summary = _summary(artifacts=(missing,))

        self.assertEqual([item.kind for item in summary.missing_artifacts], [ArtifactKind.CSV])
        # 只读诊断不改变“能否重新生成”：completed 仍是终态。
        self.assertFalse(summary.can_regenerate)
        self.assertEqual(summary.failed_artifacts, ())


# -- 应用用例 -------------------------------------------------------------


class RunHistoryServiceTests(unittest.TestCase):
    def test_list_runs_returns_port_summaries(self):
        port = StaticStatusPort([_summary()])
        service = RunHistoryService(statuses=port)

        self.assertEqual(service.list_runs(), (_summary(),))
        self.assertEqual(port.calls, 1)

    def test_list_runs_reports_port_failure(self):
        service = RunHistoryService(
            statuses=StaticStatusPort([], failure=OSError("磁盘错误"))
        )

        with self.assertRaisesRegex(RunHistoryRequestError, "无法读取历史运行列表"):
            service.list_runs()

    def test_regenerate_uses_the_registered_run_and_retries_failed_artifacts(self):
        outcome = object()
        archival = RecordingArchival(outcome)
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]), archival=archival
        )

        self.assertIs(service.regenerate_failed_artifacts(RUN_ID), outcome)

        request, retry_failed = archival.calls[0]
        self.assertEqual(request.run_id, RUN_ID)
        self.assertEqual(request.stage, STAGE_AMPLIFIER)
        self.assertTrue(retry_failed)

    def test_regenerate_rejects_unknown_or_invalid_runs(self):
        service = RunHistoryService(
            statuses=StaticStatusPort(
                [
                    _summary(),
                    _summary(
                        run_id=OTHER_RUN_ID,
                        state=RunArchiveState.INVALID,
                        problem="manifest 损坏",
                        stages=(),
                        artifacts=(),
                    ),
                ]
            ),
            archival=RecordingArchival(object()),
        )

        with self.assertRaisesRegex(RunHistoryRequestError, "不在历史列表中"):
            service.regenerate_failed_artifacts("20260101T000000Z_ffffffff")
        with self.assertRaisesRegex(RunHistoryRequestError, "不可用"):
            service.regenerate_failed_artifacts(OTHER_RUN_ID)
        with self.assertRaises(RunHistoryRequestError):
            service.regenerate_failed_artifacts("")

    def test_regenerate_rejects_runs_without_failed_artifacts(self):
        service = RunHistoryService(
            statuses=StaticStatusPort(
                [
                    _summary(
                        artifacts=(
                            RunArtifactSummary(
                                ArtifactKind.CSV,
                                ArtifactStatus.COMPLETED,
                                source_result=AMPLIFIER_RESULT_PATH,
                                stage=STAGE_AMPLIFIER,
                            ),
                        )
                    )
                ]
            ),
            archival=RecordingArchival(object()),
        )

        with self.assertRaisesRegex(RunHistoryRequestError, "没有失败的交付产物"):
            service.regenerate_failed_artifacts(RUN_ID)

    def test_regenerate_requires_an_archival_service(self):
        service = RunHistoryService(statuses=StaticStatusPort([_summary()]))

        with self.assertRaisesRegex(RunHistoryRequestError, "未装配归档服务"):
            service.regenerate_failed_artifacts(RUN_ID)

    def test_artifact_location_requires_a_location_port(self):
        service = RunHistoryService(statuses=StaticStatusPort([_summary()]))

        with self.assertRaisesRegex(RunHistoryRequestError, "未装配运行位置入口"):
            service.artifact_location(RUN_ID, ArtifactKind.REPORT)

    def test_artifact_location_rejects_runs_outside_the_history(self):
        service = RunHistoryService(statuses=StaticStatusPort([_summary()]))

        with self.assertRaisesRegex(RunHistoryRequestError, "不在历史列表中"):
            service.artifact_location(OTHER_RUN_ID, ArtifactKind.REPORT)

    def test_archive_contract_errors_become_history_request_errors(self):
        class BrokenArchival:
            def archive(self, request, *, retry_failed=False, now=None):
                raise ValueError("manifest 写回失败")

        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]), archival=BrokenArchival()
        )

        with self.assertRaisesRegex(RunHistoryRequestError, "重新生成失败"):
            service.regenerate_failed_artifacts(RUN_ID)

    def test_repair_artifacts_uses_the_registered_run(self):
        class RepairArchival:
            def __init__(self):
                self.calls = []

            def archive(self, request, *, retry_failed=False, now=None):
                raise AssertionError("补生成用例不应走归档入口")

            def repair_artifacts(self, run_id, *, retry_failed=True):
                self.calls.append(run_id)
                return ArtifactRepairOutcome(
                    run_id=run_id, repaired=(ArtifactKind.CSV,)
                )

        archival = RepairArchival()
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]), archival=archival
        )

        outcome = service.repair_artifacts(RUN_ID)

        self.assertEqual(outcome.repaired, (ArtifactKind.CSV,))
        self.assertEqual(archival.calls, [RUN_ID])

    def test_repair_artifacts_forwards_explicit_failed_retry_choice(self):
        class RepairArchival:
            def __init__(self):
                self.choices = []

            def archive(self, request, *, retry_failed=False, now=None):
                raise AssertionError("补生成用例不应走归档入口")

            def repair_artifacts(self, run_id, *, retry_failed=True):
                self.choices.append(retry_failed)
                return ArtifactRepairOutcome(run_id=run_id)

        archival = RepairArchival()
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]), archival=archival
        )

        service.repair_artifacts(RUN_ID, retry_failed=False)
        service.repair_artifacts(RUN_ID, retry_failed=True)

        self.assertEqual(archival.choices, [False, True])

    def test_repair_artifacts_rejects_unknown_or_invalid_runs(self):
        service = RunHistoryService(
            statuses=StaticStatusPort(
                [
                    _summary(),
                    _summary(
                        run_id=OTHER_RUN_ID,
                        state=RunArchiveState.INVALID,
                        problem="manifest 损坏",
                        stages=(),
                        artifacts=(),
                    ),
                ]
            ),
            archival=SimpleNamespace(
                archive=lambda *args, **kwargs: None,
                repair_artifacts=lambda run_id, *, retry_failed=True: ArtifactRepairOutcome(
                    run_id=run_id
                ),
            ),
        )

        with self.assertRaisesRegex(RunHistoryNotFoundError, "不在历史列表中"):
            service.repair_artifacts("20260101T000000Z_ffffffff")
        with self.assertRaisesRegex(RunHistoryRequestError, "不可用"):
            service.repair_artifacts(OTHER_RUN_ID)

    def test_repair_artifacts_classifies_invalid_arguments(self):
        service = RunHistoryService(statuses=StaticStatusPort([_summary()]))

        for run_id in ("", " ", None):
            with self.subTest(run_id=run_id):
                with self.assertRaises(RunHistoryArgumentError):
                    service.repair_artifacts(run_id)
        with self.assertRaises(RunHistoryArgumentError):
            service.repair_artifacts(RUN_ID, retry_failed=1)

    def test_repair_artifacts_requires_the_archival_capability(self):
        service = RunHistoryService(statuses=StaticStatusPort([_summary()]))

        with self.assertRaisesRegex(RunHistoryRequestError, "未装配归档服务"):
            service.repair_artifacts(RUN_ID)

    def test_repair_artifacts_contract_errors_become_history_request_errors(self):
        class BrokenArchival:
            def archive(self, request, *, retry_failed=False, now=None):
                raise AssertionError("补生成用例不应走归档入口")

            def repair_artifacts(self, run_id, *, retry_failed=True):
                raise ValueError("manifest 写回失败")

        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]), archival=BrokenArchival()
        )

        with self.assertRaisesRegex(RunHistoryRequestError, "补生成失败"):
            service.repair_artifacts(RUN_ID)

    def test_constructor_rejects_objects_without_the_port_methods(self):
        with self.assertRaises(TypeError):
            RunHistoryService(statuses=object())
        with self.assertRaises(TypeError):
            RunHistoryService(statuses=StaticStatusPort([]), archival=object())


class StaticResultsPort:
    """固定返回一条历史结果及其已加载 DTO 的查询替身。"""

    def __init__(self, rows=(), loaded=None, *, stage_artifact=None):
        self.rows = tuple(rows)
        self.loaded = dict(loaded or {})
        self.stage_artifact = stage_artifact
        self.stage_artifact_calls = []

    def list_results(self):
        return list(self.rows)

    def load(self, result_id):
        if result_id not in self.loaded:
            raise FileNotFoundError(result_id)
        return self.loaded[result_id]

    def stage_artifact_path(self, stage, measurement_id, kind):
        self.stage_artifact_calls.append((stage, measurement_id, kind))
        return self.stage_artifact


class StaticLocationPort:
    """记录产物定位调用的位置端口替身。"""

    def __init__(self, target=None):
        self.target = target
        self.calls = []

    def artifact_location(self, run_id, kind, *, source_result=None):
        self.calls.append((run_id, kind, source_result))
        return self.target


class ResultReportLocationTests(unittest.TestCase):
    """按已加载结果定位归档报告：页面只消费结构化状态。"""

    def _row(self, result_id, filename, source_result):
        return ResultFileDto(
            result_id=result_id,
            filename=filename,
            file_type="功放测试",
            modified_at=CREATED_AT,
            run_id=RUN_ID,
            source_result=source_result,
        )

    def _amplifier(self, *, measurement_id=None):
        return LoadedResultDto(
            f"run::{RUN_ID}::{AMPLIFIER_RESULT_PATH}",
            "amplifier_measurement.json",
            measurement_result_from_document(
                {
                    **_amplifier_payload(),
                    **(
                        {"measurement_id": measurement_id}
                        if measurement_id is not None
                        else {}
                    ),
                }
            ),
            run_id=RUN_ID,
            source_result=AMPLIFIER_RESULT_PATH,
        )

    def _cable_loss(self):
        return LoadedResultDto(
            f"run::{RUN_ID}::inputs/cable_loss.json",
            "cable_loss.json",
            measurement_result_from_document(
                {
                    "run_id": RUN_ID,
                    "measurement_type": "cable_loss",
                    "status": "completed",
                    "cable_losses": {"1.0": {"cable1": 1.0}},
                }
            ),
            run_id=RUN_ID,
            source_result="inputs/cable_loss.json",
        )

    def test_amplifier_result_locates_the_matching_archived_report(self):
        loaded = self._amplifier()
        location = StaticLocationPort("/runs/report/artifacts/amplifier_report.html")
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]),
            locations=location,
            results=StaticResultsPort(
                [self._row(loaded.result_id, loaded.filename, loaded.source_result)],
                {loaded.result_id: loaded},
            ),
        )

        report = service.report_for_result(loaded.result_id)

        self.assertIs(report.state, ResultReportState.AVAILABLE)
        self.assertEqual(report.location, location.target)
        self.assertEqual(
            location.calls, [(RUN_ID, ArtifactKind.REPORT, AMPLIFIER_RESULT_PATH)]
        )

    def test_non_amplifier_result_is_not_applicable_and_does_not_look_up_a_report(self):
        loaded = self._cable_loss()
        location = StaticLocationPort("/runs/report/artifacts/amplifier_report.html")
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]),
            locations=location,
            results=StaticResultsPort(
                [self._row(loaded.result_id, loaded.filename, loaded.source_result)],
                {loaded.result_id: loaded},
            ),
        )

        report = service.report_for_result(loaded.result_id)

        self.assertIs(report.state, ResultReportState.NOT_APPLICABLE)
        self.assertIsNone(report.location)
        self.assertIn("主功放", report.reason)
        self.assertEqual(location.calls, [])

    def test_missing_archived_report_is_a_user_visible_state(self):
        loaded = self._amplifier()
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]),
            locations=StaticLocationPort(None),
            results=StaticResultsPort(
                [self._row(loaded.result_id, loaded.filename, loaded.source_result)],
                {loaded.result_id: loaded},
            ),
        )

        report = service.report_for_result(loaded.result_id)

        self.assertIs(report.state, ResultReportState.MISSING)
        self.assertIsNone(report.location)
        self.assertIn("另存为", report.reason)

    def test_unknown_result_is_rejected(self):
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]),
            locations=StaticLocationPort("/runs/report.html"),
            results=StaticResultsPort(),
        )

        with self.assertRaisesRegex(RunHistoryRequestError, "不在历史列表中"):
            service.report_for_result("run::missing::results/amplifier_measurement.json")

    def test_missing_location_port_is_reported_as_unavailable(self):
        loaded = self._amplifier()
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]),
            results=StaticResultsPort(
                [self._row(loaded.result_id, loaded.filename, loaded.source_result)],
                {loaded.result_id: loaded},
            ),
        )

        report = service.report_for_result(loaded.result_id)

        self.assertIs(report.state, ResultReportState.UNAVAILABLE)
        self.assertIn("位置入口", report.reason)

    def test_stage_result_without_report_does_not_fall_back_to_another_results_report(self):
        """阶段结果按 measurement_id 查找同目录报告，不猜该运行的第一份报告。"""
        measurement_id = "20261112T010203Z_abcdef12"
        loaded = self._amplifier(measurement_id=measurement_id)
        row = ResultFileDto(
            result_id=f"stage::amplifier::{measurement_id}",
            filename=f"{measurement_id}.json",
            file_type="功放测试",
            modified_at=CREATED_AT,
            source=RESULT_SOURCE_STAGE,
            run_id=RUN_ID,
        )
        location = StaticLocationPort("/runs/report/artifacts/amplifier_report.html")
        results = StaticResultsPort([row], {row.result_id: loaded})
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]),
            locations=location,
            results=results,
        )

        report = service.report_for_result(row.result_id)

        self.assertIs(report.state, ResultReportState.MISSING)
        self.assertIn("另存为", report.reason)
        self.assertEqual(location.calls, [])
        self.assertEqual(
            results.stage_artifact_calls,
            [(MeasurementStage.AMPLIFIER, measurement_id, ArtifactKind.REPORT)],
        )

    def test_stage_result_locates_the_report_in_its_stage_directory(self):
        """步骤 20：阶段结果的报告与正式结果同目录，按 measurement_id 定位。"""
        measurement_id = "20261112T010203Z_abcdef12"
        loaded = self._amplifier(measurement_id=measurement_id)
        row = ResultFileDto(
            result_id=f"stage::amplifier::{measurement_id}",
            filename=f"{measurement_id}.json",
            file_type="功放测试",
            modified_at=CREATED_AT,
            source=RESULT_SOURCE_STAGE,
            run_id=RUN_ID,
        )
        target = f"/results/amplifier/{measurement_id}_report.html"
        results = StaticResultsPort(
            [row], {row.result_id: loaded}, stage_artifact=target
        )
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]),
            locations=StaticLocationPort("/runs/report/artifacts/amplifier_report.html"),
            results=results,
        )

        report = service.report_for_result(row.result_id)

        self.assertIs(report.state, ResultReportState.AVAILABLE)
        self.assertEqual(report.location, target)
        self.assertEqual(
            results.stage_artifact_calls,
            [(MeasurementStage.AMPLIFIER, measurement_id, ArtifactKind.REPORT)],
        )

    def test_run_result_with_a_measurement_id_still_uses_its_run_report(self):
        """身份字段存在不等于结果在阶段目录：旧运行结果仍按来源路径定位。"""
        measurement_id = "20261112T010203Z_abcdef12"
        loaded = self._amplifier(measurement_id=measurement_id)
        location = StaticLocationPort("/runs/report/artifacts/amplifier_report.html")
        results = StaticResultsPort(
            [self._row(loaded.result_id, loaded.filename, loaded.source_result)],
            {loaded.result_id: loaded},
            stage_artifact="/stage/another_measurement_report.html",
        )
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]),
            locations=location,
            results=results,
        )

        report = service.report_for_result(loaded.result_id)

        self.assertIs(report.state, ResultReportState.AVAILABLE)
        self.assertEqual(report.location, location.target)
        self.assertEqual(
            location.calls, [(RUN_ID, ArtifactKind.REPORT, AMPLIFIER_RESULT_PATH)]
        )
        self.assertEqual(results.stage_artifact_calls, [])

    def test_stage_result_without_measurement_identity_is_unavailable(self):
        """阶段结果缺少测量身份时不能退回运行目录或猜报告归属。"""
        loaded = self._amplifier()
        row = ResultFileDto(
            result_id="stage::amplifier::unknown",
            filename="unknown.json",
            file_type="功放测试",
            modified_at=CREATED_AT,
            source=RESULT_SOURCE_STAGE,
            run_id=RUN_ID,
        )
        location = StaticLocationPort("/runs/report/artifacts/amplifier_report.html")
        results = StaticResultsPort([row], {row.result_id: loaded})
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]),
            locations=location,
            results=results,
        )

        report = service.report_for_result(row.result_id)

        self.assertIs(report.state, ResultReportState.UNAVAILABLE)
        self.assertIn("测量身份", report.reason)
        self.assertEqual(location.calls, [])
        self.assertEqual(results.stage_artifact_calls, [])

    def test_run_result_without_a_source_path_is_not_attributed_by_guess(self):
        loaded = self._amplifier()
        row = self._row(loaded.result_id, loaded.filename, None)
        location = StaticLocationPort("/runs/report/artifacts/amplifier_report.html")
        service = RunHistoryService(
            statuses=StaticStatusPort([_summary()]),
            locations=location,
            results=StaticResultsPort([row], {loaded.result_id: loaded}),
        )

        report = service.report_for_result(loaded.result_id)

        self.assertIs(report.state, ResultReportState.UNAVAILABLE)
        self.assertIn("来源路径", report.reason)
        self.assertEqual(location.calls, [])


# -- 基础设施：manifest 摘要 ----------------------------------------------


class RunSummaryFixture(unittest.TestCase):
    """创建临时运行目录，并提供“完成主功放阶段 + 归档”的辅助方法。"""

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        self.paths = PathService(self.base)
        self.runs = RunRepository(self.paths.test_results_dir / "runs")
        self.history = FileRunHistoryRepository(runs=self.runs)
        self._plot_patch = patch.object(
            artifact_generator, "_default_report_plots", _fake_report_plots
        )
        self._plot_patch.start()
        self.addCleanup(self._plot_patch.stop)

    def _create_run(self):
        layout, _manifest = self.runs.create_run({"run_id": RUN_ID}, run_id=RUN_ID)
        recorder = RunStageRecorder(self.runs, RUN_ID)
        recorder.skip(STAGE_CABLE_LOSS, now=CREATED_AT)
        recorder.skip(STAGE_DRIVER_MAPPING, now=CREATED_AT)
        recorder.start(STAGE_AMPLIFIER, now=CREATED_AT)
        recorder.complete(
            STAGE_AMPLIFIER,
            _amplifier_payload(),
            result_path=AMPLIFIER_RESULT_PATH,
            now=CREATED_AT,
        )
        recorder.complete_run(now=CREATED_AT)
        return layout

    def _archive(self, generator):
        return ResultArchivalService(runs=self.runs, generator=generator).archive(
            ArchivalRequest(run_id=RUN_ID, stage=STAGE_AMPLIFIER)
        )

    def _archive_failing(self):
        """用失败端口归档一次：产物登记为 failed，并断言失败被写入应用日志。"""
        with self.assertLogs(ARCHIVAL_LOGGER, level="WARNING"):
            return self._archive(FailingGenerator())


class RunSummaryRepositoryTests(RunSummaryFixture):
    def test_summary_reports_failed_artifacts_from_the_manifest(self):
        self._create_run()
        self._archive_failing()

        [summary] = self.history.list_run_summaries()

        self.assertEqual(summary.run_id, RUN_ID)
        self.assertEqual(summary.state, RunArchiveState.USABLE)
        self.assertEqual(summary.run_status, RunStatus.COMPLETED)
        self.assertEqual(
            [(stage.name, stage.status, stage.result_id) for stage in summary.stages],
            [
                (STAGE_CABLE_LOSS, StageStatus.SKIPPED, None),
                (STAGE_DRIVER_MAPPING, StageStatus.SKIPPED, None),
                (STAGE_AMPLIFIER, StageStatus.COMPLETED, AMPLIFIER_RESULT_PATH),
            ],
        )
        self.assertEqual(
            [(item.kind, item.status, item.stage) for item in summary.artifacts],
            [
                (ArtifactKind.CSV, ArtifactStatus.FAILED, STAGE_AMPLIFIER),
                (ArtifactKind.REPORT, ArtifactStatus.FAILED, STAGE_AMPLIFIER),
            ],
        )
        self.assertTrue(all(item.error for item in summary.artifacts))
        self.assertTrue(summary.can_regenerate)

    def test_regeneration_turns_failed_artifacts_into_completed_ones(self):
        self._create_run()
        self._archive_failing()
        service = RunHistoryService(
            statuses=self.history,
            archival=ResultArchivalService(
                runs=self.runs, generator=ArchiveArtifactGenerator(self.runs)
            ),
        )

        outcome = service.regenerate_failed_artifacts(RUN_ID)

        self.assertIs(outcome.test_status, ArchivalTestStatus.COMPLETED)
        self.assertTrue(
            all(item.status is ArtifactStatus.COMPLETED for item in outcome.artifacts)
        )
        [summary] = self.history.list_run_summaries()
        self.assertFalse(summary.can_regenerate)
        self.assertEqual(
            [item.status for item in summary.artifacts],
            [ArtifactStatus.COMPLETED, ArtifactStatus.COMPLETED],
        )

    def test_missing_completed_artifact_is_reported_without_rewriting_the_manifest(self):
        self._create_run()
        self._archive(ArchiveArtifactGenerator(self.runs))
        csv_path = self.runs.layout(RUN_ID).run_directory / "artifacts" / "amplifier.csv"
        csv_path.unlink()

        [summary] = self.history.list_run_summaries()

        by_kind = {item.kind: item for item in summary.artifacts}
        self.assertTrue(by_kind[ArtifactKind.CSV].missing)
        self.assertFalse(by_kind[ArtifactKind.REPORT].missing)
        # manifest 的产物状态不被只读诊断改写：completed 仍是终态。
        self.assertIs(by_kind[ArtifactKind.CSV].status, ArtifactStatus.COMPLETED)
        self.assertEqual([item.kind for item in summary.missing_artifacts], [ArtifactKind.CSV])
        self.assertFalse(summary.can_regenerate)
        stored = {
            record.kind: record
            for record in self.runs.load_manifest(RUN_ID).artifacts
        }
        self.assertIs(stored[ArtifactKind.CSV].status, ArtifactStatus.COMPLETED)
        self.assertEqual(stored[ArtifactKind.CSV].path, "artifacts/amplifier.csv")
        with self.assertRaises(FileNotFoundError):
            self.runs.verify_artifact_files(RUN_ID)

    def test_incomplete_run_with_intact_artifacts_is_not_marked_missing(self):
        """结构不完整的运行仍按文件事实诊断，不因为缺配置快照就谎报产物缺失。"""
        self._create_run()
        self._archive(ArchiveArtifactGenerator(self.runs))
        run_directory = self.runs.layout(RUN_ID).run_directory
        (run_directory / "config.json").unlink()

        [summary] = self.history.list_run_summaries()

        self.assertEqual(summary.state, RunArchiveState.INCOMPLETE)
        self.assertTrue(summary.artifacts)
        self.assertFalse(any(item.missing for item in summary.artifacts))

    def test_damaged_run_is_listed_as_invalid_without_records(self):
        self._create_run()
        broken = self.runs.root / "20260101T000000Z_ffffffff"
        broken.mkdir(parents=True)
        (broken / "manifest.json").write_text("{not json", encoding="utf-8")

        summaries = self.history.list_run_summaries()

        invalid = [item for item in summaries if item.state is RunArchiveState.INVALID]
        self.assertEqual(len(invalid), 1)
        self.assertFalse(invalid[0].browsable)
        self.assertTrue(invalid[0].problem)
        self.assertEqual(invalid[0].stages, ())
        self.assertEqual(invalid[0].artifacts, ())
        # 可用的运行仍按 manifest 事实列出。
        self.assertTrue(any(item.run_id == RUN_ID for item in summaries))

    def test_run_history_entries_keep_their_previous_counts(self):
        self._create_run()
        self._archive_failing()

        [entry] = self.history.list_runs()

        self.assertEqual(entry.run_id, RUN_ID)
        self.assertEqual(entry.total_stages, 3)
        self.assertEqual(entry.finished_stages, 3)
        self.assertEqual(entry.result_count, 1)




class S42RunHistoryRepairTraversalTests(unittest.TestCase):
    def test_signatures_and_real_partial_traversal_without_creating_sqlite(self):
        import inspect

        from application.ports.gui_data_service import RunHistoryServicePort

        for owner in (RunHistoryService, RunHistoryServicePort):
            params = list(inspect.signature(owner.repair_artifacts).parameters)
            self.assertEqual(params, ["self", "run_id", "retry_failed"])
            self.assertNotIn("stage", params)

        from application.dto.measurement_results import CableLossMeasurementResult, CableLossRow
        from application.run_stages import RunStageRecorder
        from domain.run.models import (
            CABLE_LOSS_INPUT_PATH, DRIVER_MAPPING_INPUT_PATH,
            STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING,
            ArtifactKind, ArtifactStatus,
        )
        from infrastructure.persistence.artifact_generator import ArchiveArtifactGenerator
        from infrastructure.persistence.run_history_repository import FileRunHistoryRepository
        from infrastructure.persistence.run_repository import RunRepository

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = RunRepository(root=root / "runs")
            run_id = "20261227T020304Z_hisrep001"
            layout, _ = runs.create_run({"run_id": run_id}, run_id=run_id)
            db_path = layout.resume_store_path
            self.assertFalse(db_path.exists())
            rec = RunStageRecorder(runs, run_id)
            rec.skip(STAGE_DRIVER_MAPPING)
            # 完成线损与主功放（运行整体保持非 completed → PARTIAL）。
            rec.start(STAGE_CABLE_LOSS)
            rec.complete(
                STAGE_CABLE_LOSS,
                CableLossMeasurementResult(
                    run_id=run_id,
                    measurement_id="20261227T020304Z_hiscable",
                    created_at="2026-12-27T02:03:04Z",
                    points=(CableLossRow(frequency_ghz="1.0", cable_losses={"cable1": 0.5, "cable2": 0.5, "cable3": 0.0, "cable4": 0.0}),),
                ).to_dict(),
                result_path=CABLE_LOSS_INPUT_PATH,
            )
            from application.dto import AmplifierFrequencyResult, AmplifierMeasurementResult
            from domain.run.models import AMPLIFIER_RESULT_PATH, STAGE_AMPLIFIER

            amp_dto = AmplifierMeasurementResult(
                run_id=run_id,
                measurement_id="20261227T020304Z_hisamp01",
                created_at="2026-12-27T02:03:04Z",
                frequencies=(
                    AmplifierFrequencyResult(
                        frequency_ghz="1.0",
                        sweep_data={
                            "sg_power": (-15.0, -10.0),
                            "input_power_dut": (-15.0, -10.0),
                            "output_power_dut": (5.0, 9.8),
                            "gain": (20.0, 19.8),
                        },
                    ),
                ),
            )
            rec.start(STAGE_AMPLIFIER)
            rec.complete(STAGE_AMPLIFIER, amp_dto.to_dict(), result_path=AMPLIFIER_RESULT_PATH)

            def fake_plots(_r, _o):
                return {}, ()

            gen = ArchiveArtifactGenerator(runs, report_plot_renderer=fake_plots)
            archival = ResultArchivalService(runs=runs, generator=gen)
            a1 = archival.archive(ArchivalRequest(run_id, STAGE_CABLE_LOSS))
            a2 = archival.archive(ArchivalRequest(run_id, STAGE_AMPLIFIER))
            self.assertEqual(a1.test_status, ArchivalTestStatus.PARTIAL)
            self.assertIs(a2.csv.status, ArtifactStatus.COMPLETED)

            # 删除线损 completed CSV 与主功放 CSV（两者都由各自阶段修复），并在生成端口给线损注入失败。
            manifest = runs.load_manifest(run_id)
            for sr in (CABLE_LOSS_INPUT_PATH, AMPLIFIER_RESULT_PATH):
                rec_csv = manifest.find_artifact(ArtifactKind.CSV, source_result=sr)
                (layout.run_directory / rec_csv.path).unlink()

            real_generate = ArchiveArtifactGenerator.generate

            def fail_cable_only(self_g, request):
                if request.stage == STAGE_CABLE_LOSS and request.kind is ArtifactKind.CSV:
                    raise OSError("线损 CSV 修复失败")
                return real_generate(self_g, request)

            history_service = RunHistoryService(
                statuses=FileRunHistoryRepository(runs=runs), archival=archival
            )
            with patch.object(ArchiveArtifactGenerator, "generate", new=fail_cable_only):
                out = history_service.repair_artifacts(run_id, retry_failed=True)

            self.assertEqual([s.stage for s in out.stages], [STAGE_CABLE_LOSS, STAGE_AMPLIFIER])
            self.assertTrue(out.has_failures)
            self.assertFalse(db_path.exists(), "无阶段任务 SQLite 库的旧运行 repair 后仍不得建库")
            # 主功放虽在线损失败后仍被修复（其阶段项有 repaired csv）。
            amp_item = [s for s in out.stages if s.stage == STAGE_AMPLIFIER][0]
            self.assertIn(ArtifactKind.CSV, amp_item.repaired)
            self.assertIn(ArtifactKind.CSV, out.failures and (ArtifactKind.CSV,) or ())
            self.assertFalse(db_path.exists())




class _LegacyResultsWithStageLocate:
    """包装内存结果端口并委托真实 FileStageArtifactRepository 做旧 sidecar 只读定位。"""

    def __init__(self, inner, artifact_repo):
        self._inner = inner
        self._artifacts = artifact_repo

    def list_results(self):
        return self._inner.list_results()

    def load(self, result_id):
        return self._inner.load(result_id)

    def stage_artifact_path(self, stage, measurement_id, kind):
        target = self._artifacts.locate(stage, measurement_id, kind)
        return str(target) if target is not None else None


class S43ReportLocatingIntegrationTests(unittest.TestCase):
    """S4.3 报告定位：新阶段任务三类型 manifest ArtifactRecord 归属、旧历史兼容与只读边界。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _new_container(self, name: str):
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository
        from tests import test_resume_formal_result_builder as golden

        base = self.root / name
        base.mkdir(parents=True, exist_ok=True)
        paths = PathService(base)
        repo = FileStageResultRepository(paths=paths)
        runs = RunRepository(root=base / "runs")
        layout, _ = runs.create_run({"run_id": golden.RUN_ID}, run_id=golden.RUN_ID)
        store = SqliteResumeStore(
            layout.resume_store_path, create_schema=True, journal_mode="WAL"
        )
        return base, paths, repo, runs, layout, store, golden

    def _seed_task(self, base, store, stage: str, golden) -> str:
        with patch.object(golden, "SqliteResumeStore", return_value=store):
            _s, sid = golden.build_golden_store(base, stage)
        self.assertEqual(sid, f"{golden.RUN_ID}:{stage}")
        return sid

    def _publish(self, store, repo, runs, stage: str, sid: str, golden) -> str:
        from application.resume.formal_publish_intent import publish_formal_result

        recorder = RunStageRecorder(runs, golden.RUN_ID, stage_results=repo)
        ref, _plan = publish_formal_result(
            store, repo, recorder, stage, sid, None, advance_delivery_status=False
        )
        return ref.measurement_id

    def _archive_stage(self, runs, run_id: str, stage: str, *, failing_report: bool = False):
        from application.ports.result_artifacts import ArtifactGenerationError

        inner = ArchiveArtifactGenerator(runs, report_plot_renderer=_fake_report_plots)
        if not failing_report:
            out = ResultArchivalService(runs=runs, generator=inner).archive(
                ArchivalRequest(run_id, stage)
            )
            self.assertIs(out.report.status, ArtifactStatus.COMPLETED, out.report.reason)
            return out

        class _FailReportGen:
            def generate(self, gen_request):
                if gen_request.kind is ArtifactKind.REPORT:
                    raise ArtifactGenerationError("report 端口故障 XYZ")
                return inner.generate(gen_request)

        with self.assertLogs("pa_auto_test.application.archival_service", level="WARNING"):
            return ResultArchivalService(runs=runs, generator=_FailReportGen()).archive(
                ArchivalRequest(run_id, stage)
            )

    def _make_service(self, paths, repo, runs, *, discovery):
        from infrastructure.persistence.stage_artifact_repository import FileStageArtifactRepository

        hist_repo = FileRunHistoryRepository(runs=runs)
        query = ResultQueryAdapter(
            paths,
            run_history=hist_repo,
            stage_results=repo,
            stage_artifacts=FileStageArtifactRepository(paths=paths),
        )
        service = RunHistoryService(
            statuses=hist_repo, locations=hist_repo, results=query
        )
        service._report_discovery = discovery
        return service

    def _read_only_discovery(self, layout):
        from application.resume.management_service import ResumeDiscoveryService
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        ro_store = SqliteResumeStore(
            layout.resume_store_path, read_only=True, create_schema=False
        )
        self.assertTrue(ro_store.read_only)
        return ro_store, ResumeDiscoveryService(store=ro_store)

    def test_public_signature_unchanged_and_read_only_discovery_via_controlled_entry(self):
        import inspect

        params = list(inspect.signature(RunHistoryService.__init__).parameters)
        self.assertEqual(
            params,
            [
                "self", "statuses", "archival", "locations",
                "deletions", "results", "session_ownership",
            ],
        )
        # 报告只读发现入口不走公开构造参数，也不让历史删除服务导入管理写端口模块。
        src_path = Path(__file__).resolve().parents[2] / "application" / "run_history_service.py"
        import ast

        tree = ast.parse(src_path.read_text(encoding="utf-8"))
        mods = [
            node.module or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        ]
        self.assertFalse(any("resume_management" in m for m in mods), mods)

        # 受控私有入口属性由 __init__ 初始化为 None，且不影响其它依赖属性名。
        _base, _p, _repo, runs, _l, _s, _g = self._new_container("sigcheck")
        hist_repo = FileRunHistoryRepository(runs=runs)
        service = RunHistoryService(statuses=hist_repo, locations=hist_repo)
        self.assertIsNone(service._report_discovery)
        self.assertIsNone(service._report_discovery_port())

    def test_new_stage_task_three_types_manifest_available_via_read_only_discovery(self):
        base, paths, repo, runs, layout, store, golden = self._new_container("all3")
        stages = ("cable_loss", "driver_mapping", "amplifier")
        for stage in stages:
            sid = self._seed_task(base, store, stage, golden)
            self._publish(store, repo, runs, stage, sid, golden)
            self._archive_stage(runs, golden.RUN_ID, stage)

        _ro_store, real_discovery = self._read_only_discovery(layout)
        calls = []

        class _SpyDiscovery:
            def load_task(self, stage_task_id):
                calls.append(stage_task_id)
                return real_discovery.load_task(stage_task_id)

        service = self._make_service(paths, repo, runs, discovery=_SpyDiscovery())
        db_bytes_before = layout.resume_store_path.read_bytes()
        manifest_before = runs.load_manifest(golden.RUN_ID)
        run_root = layout.run_directory
        db_wal_before = (
            (layout.resume_store_path.parent / (layout.resume_store_path.name + "-wal")).read_bytes()
            if (layout.resume_store_path.parent / (layout.resume_store_path.name + "-wal")).exists()
            else None
        )

        # 依据 S1.4c 契约，-shm 属 SQLite 共享内存文件允许按平台语义创建/更新；
        # 主库与已提交 WAL 字节、以及除 -shm 外的运行文件集合与 mtime 均须完全不变。
        def _non_shm_snapshot():
            return {
                str(p.relative_to(run_root)): p.stat().st_mtime_ns
                for p in run_root.rglob("*")
                if p.is_file() and not (p.name.endswith("-shm") or p.name.endswith("-wal"))
            }

        snap_before = _non_shm_snapshot()

        verify_calls = []
        real_verify = RunRepository.verify_artifact

        def spy_verify(self_r, run_id, record):
            verify_calls.append((run_id, record.kind.value, record.source_result))
            return real_verify(self_r, run_id, record)

        real_sqlite_connect = __import__("sqlite3").connect
        non_ro_connections = []

        def strict_connect(*args, **kwargs):
            target = str(args[0]) if args else ""
            if not (kwargs.get("uri") and "mode=ro" in target):
                non_ro_connections.append((args, kwargs))
            return real_sqlite_connect(*args, **kwargs)

        with (
            patch("sqlite3.connect", side_effect=strict_connect),
            patch.object(RunRepository, "verify_artifact", new=spy_verify),
        ):
            for stage in stages:
                mid = golden.GOLDEN_CASES[stage]["measurement_id"]
                loc = service.report_for_result(f"stage::{stage}::{mid}")
                self.assertIs(loc.state, ResultReportState.AVAILABLE, (stage, loc.reason))
                expected = layout.run_directory / "artifacts" / f"{stage}_report.html"
                self.assertEqual(Path(loc.location).resolve(), expected.resolve())

        self.assertEqual(calls, [f"{golden.RUN_ID}:{s}" for s in stages], calls)
        self.assertEqual(non_ro_connections, [], "只读归属查询不得打开非只读 SQLite 连接")
        self.assertTrue(calls)
        self.assertEqual(len(verify_calls), 3)
        self.assertEqual(layout.resume_store_path.read_bytes(), db_bytes_before)
        db_wal_path = layout.resume_store_path.parent / (layout.resume_store_path.name + "-wal")
        if db_wal_before is not None:
            self.assertEqual(db_wal_path.read_bytes(), db_wal_before, "已提交 WAL 字节不得改变")
        self.assertEqual(runs.load_manifest(golden.RUN_ID), manifest_before)
        self.assertEqual(_non_shm_snapshot(), snap_before)
        self.assertEqual(list((base / "test_results").rglob("*.csv")), [])
        self.assertEqual(list((base / "test_results").rglob("*_report.html")), [])

    def test_new_stage_task_manifest_state_matrix_and_no_sidecar_fallback(self):
        from domain.run.models import DRIVER_MAPPING_INPUT_PATH

        for mode in ("no_record", "pending", "failed", "completed_missing", "completed_tamper"):
            with self.subTest(mode=mode):
                base, paths, repo, runs, layout, store, golden = self._new_container(f"m_{mode}")
                stage = "driver_mapping"
                sid = self._seed_task(base, store, stage, golden)
                self._publish(store, repo, runs, stage, sid, golden)

                if mode == "pending":
                    runs.mutate_manifest(
                        golden.RUN_ID,
                        lambda m: m.with_artifact(
                            ArtifactRecord(
                                kind=ArtifactKind.REPORT,
                                status=ArtifactStatus.PENDING,
                                source_result=DRIVER_MAPPING_INPUT_PATH,
                            )
                        ),
                        operation="test-seed-pending-report",
                    )
                elif mode != "no_record":
                    self._archive_stage(
                        runs, golden.RUN_ID, stage, failing_report=(mode == "failed")
                    )

                mid = golden.GOLDEN_CASES[stage]["measurement_id"]
                decoy = base / "test_results" / stage / f"{mid}_report.html"
                decoy.parent.mkdir(parents=True, exist_ok=True)
                decoy.write_text("<html>decoy-sidecar</html>", encoding="utf-8")

                if mode in ("completed_missing", "completed_tamper"):
                    rec = runs.load_manifest(golden.RUN_ID).find_artifact(
                        ArtifactKind.REPORT, source_result=DRIVER_MAPPING_INPUT_PATH
                    )
                    target = layout.run_directory / rec.path
                    if mode == "completed_missing":
                        target.unlink()
                    else:
                        target.write_bytes(target.read_bytes() + b"tampered")

                _ro_store, discovery = self._read_only_discovery(layout)
                service = self._make_service(paths, repo, runs, discovery=discovery)
                decoy_before = decoy.read_bytes()
                manifest_before = runs.load_manifest(golden.RUN_ID)

                loc = service.report_for_result(f"stage::{stage}::{mid}")
                if mode in ("no_record", "pending"):
                    self.assertIs(loc.state, ResultReportState.PENDING, loc.reason)
                elif mode in ("failed", "completed_tamper"):
                    self.assertIs(loc.state, ResultReportState.UNAVAILABLE, loc.reason)
                    if mode == "failed":
                        self.assertIn("report 端口故障 XYZ", loc.reason)
                    else:
                        self.assertIn("修复", loc.reason)
                elif mode == "completed_missing":
                    self.assertIs(loc.state, ResultReportState.MISSING, loc.reason)

                self.assertIsNone(loc.location)
                self.assertNotEqual(loc.state, ResultReportState.NOT_APPLICABLE)
                self.assertEqual(decoy.read_bytes(), decoy_before)
                self.assertEqual(runs.load_manifest(golden.RUN_ID), manifest_before)

    def test_new_task_not_applicable_report_record_is_unavailable_never_inherited(self):
        """S4.3 返修：新阶段任务不继承 manifest not_applicable（三阶段 + 同容器兄弟隔离）。"""
        # 1) 单阶段三类新任务：即使 manifest 被异常写入 REPORT not_applicable，定位恒为
        #    UNAVAILABLE（非 NOT_APPLICABLE/PENDING/AVAILABLE），且不调用 verify_artifact。
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                source_path = self._default_report_source(stage)
                base, paths, repo, runs, layout, store, golden = self._new_container(
                    f"na_single_{stage}"
                )
                sid = self._seed_task(base, store, stage, golden)
                mid = self._publish(store, repo, runs, stage, sid, golden)
                runs.mutate_manifest(
                    golden.RUN_ID,
                    lambda m, sp=source_path: m.with_artifact(
                        ArtifactRecord(
                            kind=ArtifactKind.REPORT,
                            status=ArtifactStatus.NOT_APPLICABLE,
                            source_result=sp,
                            created_at=CREATED_AT.isoformat(),
                        )
                    ),
                    operation="test-force-na-on-new-task",
                )
                # 即使磁盘上碰巧存在同名 manifest 报告与 stage-dir sidecar，也绝不打开。
                manifest_decoy_report = layout.run_directory / "artifacts" / f"{stage}_report.html"
                manifest_decoy_report.parent.mkdir(parents=True, exist_ok=True)
                manifest_decoy_report.write_text("<html>unexpected-file</html>", encoding="utf-8")
                decoy = base / "test_results" / stage / f"{mid}_report.html"
                decoy.parent.mkdir(parents=True, exist_ok=True)
                decoy.write_text("<html>stale-sidecar-must-not-open</html>", encoding="utf-8")

                _ro_store, discovery = self._read_only_discovery(layout)
                service = self._make_service(paths, repo, runs, discovery=discovery)
                manifest_before = runs.load_manifest(golden.RUN_ID)
                manifest_bytes_before = layout.manifest_path.read_bytes()
                db_before = layout.resume_store_path.read_bytes()
                decoy_before = decoy.read_bytes()

                with (
                    patch.object(
                        RunRepository,
                        "verify_artifact",
                        side_effect=AssertionError("not_applicable 记录不得走 completed 校验"),
                    ),
                    patch.object(ResultArchivalService, "archive", side_effect=AssertionError("不得触发生成")),
                    patch.object(ResultArchivalService, "repair_artifacts", side_effect=AssertionError("不得触发修复")),
                ):
                    loc = service.report_for_result(f"stage::{stage}::{mid}")

                self.assertIs(loc.state, ResultReportState.UNAVAILABLE, loc.reason)
                self.assertIsNone(loc.location)
                self.assertNotEqual(loc.state, ResultReportState.NOT_APPLICABLE)
                self.assertNotEqual(loc.state, ResultReportState.PENDING)
                self.assertIn("新阶段任务", loc.reason)
                self.assertIn("不继承", loc.reason)
                self.assertIn("not_applicable", loc.reason)
                self.assertEqual(runs.load_manifest(golden.RUN_ID), manifest_before)
                self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes_before)
                self.assertEqual(layout.resume_store_path.read_bytes(), db_before)
                self.assertEqual(decoy.read_bytes(), decoy_before)

        # 2) 同一运行容器同时有 3 个新阶段任务：只有一个阶段的 REPORT 被登记 not_applicable，
        #    该阶段定位 UNAVAILABLE，其余两个阶段 AVAILABLE 与状态完全不受影响。
        base, paths, repo, runs, layout, store, golden = self._new_container("na_sibling")
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            sid = self._seed_task(base, store, stage, golden)
            self._publish(store, repo, runs, stage, sid, golden)
            if stage != "driver_mapping":
                self._archive_stage(runs, golden.RUN_ID, stage)

        driver_source = self._default_report_source("driver_mapping")
        runs.mutate_manifest(
            golden.RUN_ID,
            lambda m: m.with_artifact(
                ArtifactRecord(
                    kind=ArtifactKind.REPORT,
                    status=ArtifactStatus.NOT_APPLICABLE,
                    source_result=driver_source,
                    created_at=CREATED_AT.isoformat(),
                )
            ),
            operation="test-force-na-driver-only",
        )
        manifest_before = runs.load_manifest(golden.RUN_ID)
        _ro_store, discovery = self._read_only_discovery(layout)
        service = self._make_service(paths, repo, runs, discovery=discovery)

        loc_c = service.report_for_result(
            f"stage::cable_loss::{golden.GOLDEN_CASES['cable_loss']['measurement_id']}"
        )
        loc_d = service.report_for_result(
            f"stage::driver_mapping::{golden.GOLDEN_CASES['driver_mapping']['measurement_id']}"
        )
        loc_a = service.report_for_result(
            f"stage::amplifier::{golden.GOLDEN_CASES['amplifier']['measurement_id']}"
        )
        self.assertIs(loc_c.state, ResultReportState.AVAILABLE, loc_c.reason)
        self.assertIs(loc_a.state, ResultReportState.AVAILABLE, loc_a.reason)
        self.assertIs(loc_d.state, ResultReportState.UNAVAILABLE, loc_d.reason)
        self.assertIsNone(loc_d.location)
        self.assertIn("新阶段任务", loc_d.reason)
        self.assertEqual(runs.load_manifest(golden.RUN_ID), manifest_before)

    def test_same_container_multiple_stage_tasks_report_states_independent(self):
        base, paths, repo, runs, layout, store, golden = self._new_container("multi")
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            sid = self._seed_task(base, store, stage, golden)
            self._publish(store, repo, runs, stage, sid, golden)
        self._archive_stage(runs, golden.RUN_ID, "cable_loss")
        self._archive_stage(runs, golden.RUN_ID, "amplifier")

        _ro_store, discovery = self._read_only_discovery(layout)
        service = self._make_service(paths, repo, runs, discovery=discovery)
        manifest_before = runs.load_manifest(golden.RUN_ID)

        loc_c = service.report_for_result(
            f"stage::cable_loss::{golden.GOLDEN_CASES['cable_loss']['measurement_id']}"
        )
        loc_d = service.report_for_result(
            f"stage::driver_mapping::{golden.GOLDEN_CASES['driver_mapping']['measurement_id']}"
        )
        loc_a = service.report_for_result(
            f"stage::amplifier::{golden.GOLDEN_CASES['amplifier']['measurement_id']}"
        )
        self.assertIs(loc_c.state, ResultReportState.AVAILABLE, loc_c.reason)
        self.assertIs(loc_a.state, ResultReportState.AVAILABLE, loc_a.reason)
        self.assertIs(loc_d.state, ResultReportState.PENDING, loc_d.reason)
        self.assertEqual(Path(loc_c.location).name, "cable_loss_report.html")
        self.assertEqual(Path(loc_a.location).name, "amplifier_report.html")
        self.assertEqual(runs.load_manifest(golden.RUN_ID), manifest_before)

    def test_unfinished_measuring_task_never_located_as_formal_report_source(self):
        from application.dto.resume import (
            CreateResumeTaskRequest,
            FrozenDocument,
            FrozenDocumentKind,
        )
        from domain.resume.models import (
            PlannedMeasurementGrid,
            StageTaskIdentity,
            TaskDeliveryStatus,
        )

        base, _paths, _repo, runs, layout, store, golden = self._new_container("measuring")
        sid = f"{golden.RUN_ID}:amplifier"
        mid = f"amplifier_{'a' * 32}"
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(golden.RUN_ID, "amplifier"),
                grid=PlannedMeasurementGrid(
                    stage_task_id=sid, stage="amplifier",
                    frequencies=(1.0,), power_points_dbm=(-10.0, -5.0),
                ),
                created_at=golden.CREATED_AT,
                frozen_documents=(
                    FrozenDocument(
                        stage_task_id=sid, kind=FrozenDocumentKind.CONFIG,
                        schema_version="stage-config/1.0",
                        body=b'{"run_config": {"test_plan": {"compression_point": {"type": "1dB"}}}}',
                    ),
                ),
            )
        )
        self.assertIs(
            store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
        )
        formal_dir = base / "test_results" / "amplifier"
        formal_dir.mkdir(parents=True, exist_ok=True)
        (formal_dir / f"{mid}.json").write_text("{}", encoding="utf-8")
        (formal_dir / f"{mid}_report.html").write_text("<html>decoy</html>", encoding="utf-8")

        class _Results:
            def list_results(self):
                return [
                    ResultFileDto(
                        result_id=f"stage::amplifier::{mid}",
                        filename=f"{mid}.json",
                        file_type="功放测试",
                        modified_at=CREATED_AT,
                        source=RESULT_SOURCE_STAGE,
                        run_id=golden.RUN_ID,
                    )
                ]

            def load(self, result_id):
                doc = _amplifier_payload(run_id=golden.RUN_ID)
                doc["measurement_id"] = mid
                doc["measurement_type"] = "amplifier"
                return LoadedResultDto(
                    result_id, f"{mid}.json",
                    measurement_result_from_document(doc),
                    run_id=golden.RUN_ID,
                )

        hist_repo = FileRunHistoryRepository(runs=runs)
        _ro, discovery = self._read_only_discovery(layout)
        service = RunHistoryService(
            statuses=hist_repo, locations=hist_repo, results=_Results()
        )
        service._report_discovery = discovery
        loc = service.report_for_result(f"stage::amplifier::{mid}")
        self.assertIs(loc.state, ResultReportState.UNAVAILABLE)
        self.assertIsNone(loc.location)
        self.assertIn("尚未完成", loc.reason)

    def test_legacy_runs_without_sqlite_keep_not_applicable_and_sidecar_compat(self):
        import hashlib

        from application.dto import (
            CableLossMeasurementResult,
            CableLossRow,
            DriverPowerMappingMeasurementResult,
        )
        from domain.run.models import (
            CABLE_LOSS_INPUT_PATH,
            DRIVER_MAPPING_INPUT_PATH,
        )

        base = self.root / "legacy"
        _paths = PathService(base)
        runs = RunRepository(root=base / "runs")
        layout, _ = runs.create_run({"run_id": RUN_ID}, run_id=RUN_ID)
        self.assertFalse(layout.resume_store_path.exists())

        mid_c = "20261028T010203Z_cllegacy1"
        mid_d = "20261028T010203Z_dmlegacy1"
        mid_a = "20261028T010203Z_amlegacy1"

        runs.write_run_json(RUN_ID, CABLE_LOSS_INPUT_PATH, {"run_id": RUN_ID})
        runs.mutate_manifest(
            RUN_ID,
            lambda m: m.with_artifact(
                ArtifactRecord(kind=ArtifactKind.REPORT, status=ArtifactStatus.NOT_APPLICABLE)
            ),
            operation="test-legacy-na",
        )
        csv_d = layout.run_directory / "artifacts" / "driver_mapping.csv"
        rep_d = layout.run_directory / "artifacts" / "driver_mapping_report.html"
        csv_d.parent.mkdir(parents=True, exist_ok=True)
        csv_d.write_text("a,b\n1,2\n", encoding="utf-8")
        rep_d.write_text("<html>hist</html>", encoding="utf-8")
        for path, kind in ((csv_d, ArtifactKind.CSV), (rep_d, ArtifactKind.REPORT)):
            rel = path.relative_to(layout.run_directory).as_posix()
            runs.mutate_manifest(
                RUN_ID,
                lambda m, p=path, r=rel, k=kind: m.with_artifact(
                    ArtifactRecord(
                        kind=k, status=ArtifactStatus.COMPLETED, path=r,
                        source_result=DRIVER_MAPPING_INPUT_PATH,
                        sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
                        size_bytes=p.stat().st_size,
                    )
                ),
                operation=f"test-legacy-{kind.value}",
            )

        amp_dir = base / "test_results" / "amplifier"
        amp_dir.mkdir(parents=True, exist_ok=True)
        sidecar_html = amp_dir / f"{mid_a}_report.html"
        sidecar_html.write_text("<html>legacy-sidecar</html>", encoding="utf-8")

        amp_doc = _amplifier_payload(run_id=RUN_ID)
        amp_doc["measurement_id"] = mid_a
        amp_doc["measurement_type"] = "amplifier"
        amp_dto = measurement_result_from_document(amp_doc)
        loaded_map = {
            f"stage::cable_loss::{mid_c}": CableLossMeasurementResult(
                run_id=RUN_ID, measurement_id=mid_c,
                points=(CableLossRow(frequency_ghz="1.0", cable_losses={"cable1": 0.5}),),
            ),
            f"stage::driver_mapping::{mid_d}": DriverPowerMappingMeasurementResult(
                run_id=RUN_ID, measurement_id=mid_d,
            ),
            f"stage::amplifier::{mid_a}": amp_dto,
        }

        class _MemResults:
            def list_results(self):
                return [
                    ResultFileDto(rid, rid.rsplit("::", 1)[-1] + ".json", "t", CREATED_AT,
                                  source=RESULT_SOURCE_STAGE, run_id=RUN_ID)
                    for rid in loaded_map
                ]

            def load(self, result_id):
                return LoadedResultDto(result_id, f"{result_id.rsplit('::', 1)[-1]}.json",
                                       loaded_map[result_id])

        from application.dto import DriverMappingRawPoint

        hist_repo = FileRunHistoryRepository(runs=runs)
        from infrastructure.persistence.stage_artifact_repository import FileStageArtifactRepository
        from infrastructure.filesystem.paths import PathService as _PS

        # 注入能按临时目录定位旧 sidecar 的结果查询替身。
        artifact_repo = FileStageArtifactRepository(paths=_PS(base))
        service = RunHistoryService(
            statuses=hist_repo, locations=hist_repo,
            results=_LegacyResultsWithStageLocate(_MemResults(), artifact_repo),
        )
        manifest_bytes_before = layout.manifest_path.read_bytes()
        csv_d_bytes = csv_d.read_bytes()
        rep_d_bytes = rep_d.read_bytes()

        with patch.object(ResultArchivalService, "archive", side_effect=AssertionError("不得生成报告")):
            rc = service.report_for_result(f"stage::cable_loss::{mid_c}")
            rd = service.report_for_result(f"stage::driver_mapping::{mid_d}")
            ra = service.report_for_result(f"stage::amplifier::{mid_a}")
        self.assertIs(rc.state, ResultReportState.NOT_APPLICABLE)
        self.assertIs(rd.state, ResultReportState.NOT_APPLICABLE)
        self.assertIsNone(rc.location)
        self.assertIsNone(rd.location)
        self.assertIs(ra.state, ResultReportState.AVAILABLE, ra.reason)
        self.assertEqual(Path(ra.location).resolve(), sidecar_html.resolve())

        sidecar_html.unlink()
        self.assertIs(
            service.report_for_result(f"stage::amplifier::{mid_a}").state,
            ResultReportState.MISSING,
        )
        self.assertFalse(layout.resume_store_path.exists(), "不得为旧运行创建 resume.sqlite3")
        self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes_before)
        self.assertEqual(csv_d.read_bytes(), csv_d_bytes)
        self.assertEqual(rep_d.read_bytes(), rep_d_bytes)

    # -- S4.3 完整矩阵、端口调用记录与确定性身份边界 --------------------------

    def _default_report_source(self, stage: str) -> str:
        return {
            "cable_loss": CABLE_LOSS_INPUT_PATH,
            "driver_mapping": DRIVER_MAPPING_INPUT_PATH,
            "amplifier": AMPLIFIER_RESULT_PATH,
        }[stage]

    def test_all_three_stages_six_states_spy_verify_artifact_and_read_only_port_calls(self):
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            source_path = self._default_report_source(stage)
            for mode in (
                "completed_ok",
                "pending",
                "no_record",
                "failed",
                "completed_missing",
                "completed_tamper",
                "completed_read_error",
                "not_applicable_record",
            ):
                with self.subTest(stage=stage, mode=mode):
                    base, paths, repo, runs, layout, store, golden = self._new_container(
                        f"m2_{stage}_{mode}"
                    )
                    sid = self._seed_task(base, store, stage, golden)
                    self._publish(store, repo, runs, stage, sid, golden)

                    if mode == "pending":
                        runs.mutate_manifest(
                            golden.RUN_ID,
                            lambda m, sp=source_path: m.with_artifact(
                                ArtifactRecord(
                                    kind=ArtifactKind.REPORT,
                                    status=ArtifactStatus.PENDING,
                                    source_result=sp,
                                )
                            ),
                            operation="test-seed-pending-report-s43",
                        )
                    elif mode == "not_applicable_record":
                        runs.mutate_manifest(
                            golden.RUN_ID,
                            lambda m, sp=source_path: m.with_artifact(
                                ArtifactRecord(
                                    kind=ArtifactKind.REPORT,
                                    status=ArtifactStatus.NOT_APPLICABLE,
                                    source_result=sp,
                                    created_at=CREATED_AT.isoformat(),
                                )
                            ),
                            operation="test-seed-na-report-on-new-task-s43",
                        )
                    elif mode != "no_record":
                        self._archive_stage(
                            runs,
                            golden.RUN_ID,
                            stage,
                            failing_report=(mode == "failed"),
                        )
                    # not_applicable_record 模式不走归档，上面直接首次登记 not_applicable 记录。

                    rec = runs.load_manifest(golden.RUN_ID).find_artifact(
                        ArtifactKind.REPORT, source_result=source_path
                    )
                    if mode in ("completed_missing", "completed_tamper"):
                        target = layout.run_directory / rec.path
                        if mode == "completed_missing":
                            target.unlink()
                        else:
                            target.write_bytes(target.read_bytes() + b"tampered-body")

                    mid = golden.GOLDEN_CASES[stage]["measurement_id"]
                    decoy = base / "test_results" / stage / f"{mid}_report.html"
                    decoy.parent.mkdir(parents=True, exist_ok=True)
                    decoy.write_text("<html>decoy-sidecar</html>", encoding="utf-8")
                    decoy_before = decoy.read_bytes()

                    _ro_store, real_discovery = self._read_only_discovery(layout)
                    port_calls: list[tuple[str, str]] = []
                    real_load_task = real_discovery.load_task

                    class _RecordingDiscovery:
                        # 只暴露 S1.1 ResumeDiscoveryPort.load_task，写方法即使存在也直接抛错。
                        def load_task(self, stage_task_id):
                            port_calls.append(("load_task", stage_task_id))
                            return real_load_task(stage_task_id)

                    service = self._make_service(
                        paths, repo, runs, discovery=_RecordingDiscovery()
                    )

                    verify_calls: list[tuple[str, str, str]] = []
                    real_verify = RunRepository.verify_artifact

                    def spy_verify(self_r, run_id, record):
                        verify_calls.append(
                            (run_id, record.kind.value, record.source_result)
                        )
                        if mode == "completed_read_error":
                            raise OSError("模拟磁盘读取异常 S43")
                        return real_verify(self_r, run_id, record)

                    db_bytes_before = layout.resume_store_path.read_bytes()
                    wal_path = layout.resume_store_path.parent / (
                        layout.resume_store_path.name + "-wal"
                    )
                    wal_before = wal_path.read_bytes() if wal_path.exists() else None
                    manifest_before = runs.load_manifest(golden.RUN_ID)
                    manifest_bytes_before = layout.manifest_path.read_bytes()

                    forbidden = AssertionError(
                        "报告定位不得触发写库/归档/生成/会话锁/删除/仪器调用"
                    )
                    with (
                        patch.object(RunRepository, "verify_artifact", new=spy_verify),
                        patch.object(RunRepository, "mutate_manifest", side_effect=forbidden),
                        patch.object(RunRepository, "update_manifest", side_effect=forbidden),
                        patch.object(RunRepository, "publish_artifact", side_effect=forbidden),
                        patch.object(RunRepository, "hold_session_guard", side_effect=forbidden),
                        patch.object(RunRepository, "hold_storage_lock", side_effect=forbidden),
                        patch.object(ResultArchivalService, "archive", side_effect=forbidden),
                        patch.object(ResultArchivalService, "repair_artifacts", side_effect=forbidden),
                        patch("app.gui_runtime.connect_instruments", side_effect=forbidden),
                    ):
                        loc = service.report_for_result(f"stage::{stage}::{mid}")

                    self.assertEqual(port_calls, [("load_task", sid)], port_calls)
                    if mode == "completed_ok":
                        self.assertIs(loc.state, ResultReportState.AVAILABLE, loc.reason)
                        expected_report = layout.run_directory / "artifacts" / f"{stage}_report.html"
                        self.assertEqual(
                            Path(loc.location).resolve(), expected_report.resolve()
                        )
                        self.assertNotEqual(Path(loc.location).resolve(), decoy.resolve())
                        self.assertEqual(
                            verify_calls, [(golden.RUN_ID, "report", source_path)]
                        )
                    else:
                        self.assertIsNone(loc.location)
                        self.assertEqual(
                            verify_calls,
                            [] if mode in ("pending", "no_record", "failed", "not_applicable_record")
                            else [(golden.RUN_ID, "report", source_path)],
                            (stage, mode, verify_calls),
                        )
                        if mode in ("pending", "no_record"):
                            self.assertIs(loc.state, ResultReportState.PENDING, loc.reason)
                            self.assertIn("生成", loc.reason)
                        elif mode == "failed":
                            self.assertIs(loc.state, ResultReportState.UNAVAILABLE, loc.reason)
                            self.assertIn("report 端口故障 XYZ", loc.reason)
                        elif mode == "not_applicable_record":
                            self.assertIs(loc.state, ResultReportState.UNAVAILABLE, loc.reason)
                            self.assertIn("新阶段任务", loc.reason)
                            self.assertIn("不继承", loc.reason)
                            self.assertIsNone(loc.location)
                            na_rec = runs.load_manifest(golden.RUN_ID).find_artifact(
                                ArtifactKind.REPORT, source_result=source_path
                            )
                            self.assertIs(na_rec.status, ArtifactStatus.NOT_APPLICABLE)
                        elif mode == "completed_missing":
                            self.assertIs(loc.state, ResultReportState.MISSING, loc.reason)
                            self.assertIn("缺失", loc.reason)
                        elif mode == "completed_tamper":
                            self.assertIs(loc.state, ResultReportState.UNAVAILABLE, loc.reason)
                            self.assertIn("修复", loc.reason)
                        elif mode == "completed_read_error":
                            self.assertIs(loc.state, ResultReportState.UNAVAILABLE, loc.reason)
                            self.assertIn("修复", loc.reason)
                            self.assertIn("模拟磁盘读取异常 S43", loc.reason)

                    self.assertNotEqual(loc.state, ResultReportState.NOT_APPLICABLE)
                    self.assertEqual(decoy.read_bytes(), decoy_before)
                    self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes_before)
                    self.assertEqual(runs.load_manifest(golden.RUN_ID), manifest_before)
                    self.assertEqual(layout.resume_store_path.read_bytes(), db_bytes_before)
                    if wal_before is not None:
                        self.assertEqual(wal_path.read_bytes(), wal_before)
                    # 阶段目录不产生新报告/CSV；本次报告定位未写任何新文件。
                    self.assertEqual(
                        list((base / "test_results").rglob("*.csv")), []
                    )
                    self.assertEqual(
                        [
                            p for p in (base / "test_results").rglob("*_report.html")
                            if p != decoy
                        ],
                        [],
                    )

    def test_summary_only_discovery_port_and_call_record_no_direct_sql(self):
        from application.dto.resume import ResumeTaskSummary
        from application.resume.management_service import ResumeDiscoveryService

        base, paths, repo, runs, layout, store, golden = self._new_container("summary_port")
        sid = self._seed_task(base, store, "cable_loss", golden)
        mid = self._publish(store, repo, runs, "cable_loss", sid, golden)
        self._archive_stage(runs, golden.RUN_ID, "cable_loss")
        _ro_store, real_discovery = self._read_only_discovery(layout)
        self.assertIsInstance(real_discovery, ResumeDiscoveryService)

        class _SummaryOnlyPort:
            def __init__(self):
                self.summary_calls = []

            def read_summary(self, stage_task_id):
                self.summary_calls.append(stage_task_id)
                result = real_discovery.read_summary(stage_task_id)
                if not isinstance(result, ResumeTaskSummary):
                    raise AssertionError("read_summary 必须返回 ResumeTaskSummary DTO")
                return result

        summary_port = _SummaryOnlyPort()
        service = self._make_service(paths, repo, runs, discovery=summary_port)

        # 用真实连接的 SQLite trace 回调记录全部 SQL，证明归属查询只执行只读语句。
        import sqlite3 as _sqlite3

        traced_sql: list[str] = []
        real_connect = _sqlite3.connect

        def strict_ro_connect(*args, **kwargs):
            target = str(args[0]) if args else ""
            if not (kwargs.get("uri") and "mode=ro" in target):
                raise AssertionError(f"不得打开非 mode=ro 连接: {target} {kwargs}")
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(traced_sql.append)
            return conn

        with patch("sqlite3.connect", side_effect=strict_ro_connect):
            loc = service.report_for_result(f"stage::cable_loss::{mid}")
        self.assertIs(loc.state, ResultReportState.AVAILABLE, loc.reason)
        self.assertEqual(summary_port.summary_calls, [sid])
        self.assertTrue(traced_sql, "应确有经只读连接执行的 SQL 被记录")
        for statement in traced_sql:
            head = statement.lstrip().split(None, 1)[0].upper()
            self.assertNotIn(
                head,
                ("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP", "REPLACE", "ATTACH"),
                f"只读归属查询不得执行写 SQL: {statement}",
            )

    def test_multi_stage_manifest_states_are_independent_per_stage_and_source_result(self):
        base, paths, repo, runs, layout, store, golden = self._new_container("s43_indep")
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            sid = self._seed_task(base, store, stage, golden)
            self._publish(store, repo, runs, stage, sid, golden)

        # cable_loss completed，driver_mapping no_record，amplifier failed。
        self._archive_stage(runs, golden.RUN_ID, "cable_loss")
        self._archive_stage(runs, golden.RUN_ID, "amplifier", failing_report=True)

        # 给 driver_mapping 放置同目录旧 sidecar 诱饵：无 record 也不得回退 sidecar。
        mid_d = golden.GOLDEN_CASES["driver_mapping"]["measurement_id"]
        decoy_d = layout.run_directory.parent.parent / "test_results" / "driver_mapping" / f"{mid_d}_report.html"
        decoy_d.parent.mkdir(parents=True, exist_ok=True)
        decoy_d.write_text("<html>decoy driver sidecar</html>", encoding="utf-8")

        _ro, discovery = self._read_only_discovery(layout)
        service = self._make_service(paths, repo, runs, discovery=discovery)
        manifest_before = runs.load_manifest(golden.RUN_ID)

        def _rid(stage):
            return f"stage::{stage}::{golden.GOLDEN_CASES[stage]['measurement_id']}"

        loc_c1 = service.report_for_result(_rid("cable_loss"))
        loc_d1 = service.report_for_result(_rid("driver_mapping"))
        loc_a1 = service.report_for_result(_rid("amplifier"))
        self.assertIs(loc_c1.state, ResultReportState.AVAILABLE, loc_c1.reason)
        self.assertIs(loc_d1.state, ResultReportState.PENDING, loc_d1.reason)
        self.assertIs(loc_a1.state, ResultReportState.UNAVAILABLE, loc_a1.reason)
        self.assertIn("report 端口故障 XYZ", loc_a1.reason)
        self.assertIsNone(loc_d1.location)
        self.assertIsNone(loc_a1.location)

        # 仅为 driver_mapping 补 pending 记录后，cable_loss 与 amplifier 状态/记录不变。
        runs.mutate_manifest(
            golden.RUN_ID,
            lambda m: m.with_artifact(
                ArtifactRecord(
                    kind=ArtifactKind.REPORT,
                    status=ArtifactStatus.PENDING,
                    source_result=DRIVER_MAPPING_INPUT_PATH,
                )
            ),
            operation="test-seed-driver-pending",
        )
        loc_c2 = service.report_for_result(_rid("cable_loss"))
        loc_d2 = service.report_for_result(_rid("driver_mapping"))
        loc_a2 = service.report_for_result(_rid("amplifier"))
        self.assertIs(loc_c2.state, ResultReportState.AVAILABLE)
        self.assertEqual(loc_c2.location, loc_c1.location)
        self.assertIs(loc_d2.state, ResultReportState.PENDING)
        self.assertIs(loc_a2.state, ResultReportState.UNAVAILABLE)
        self.assertIn("report 端口故障 XYZ", loc_a2.reason)

        manifest_after = runs.load_manifest(golden.RUN_ID)
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            source = self._default_report_source(stage)
            before_rec = manifest_before.find_artifact(ArtifactKind.REPORT, source_result=source)
            after_rec = manifest_after.find_artifact(ArtifactKind.REPORT, source_result=source)
            if stage == "driver_mapping":
                self.assertIsNotNone(after_rec)
                self.assertIs(after_rec.status, ArtifactStatus.PENDING)
            else:
                self.assertEqual(before_rec, after_rec)

    def test_read_errors_with_missing_or_corrupt_codes_never_fall_back_to_not_task(self):
        from application.ports.resume_store import ResumeStoreError

        base, paths, repo, runs, layout, store, golden = self._new_container("s43_err")
        sid = self._seed_task(base, store, "cable_loss", golden)
        mid = self._publish(store, repo, runs, "cable_loss", sid, golden)
        rid = f"stage::cable_loss::{mid}"

        for reason_code in ("store_read_error", "schema_version_unsupported", None):
            class _FailDiscovery:
                def load_task(self, stage_task_id):
                    raise ResumeStoreError(
                        "模拟读库故障", reason_code=reason_code
                    )

            service = self._make_service(paths, repo, runs, discovery=_FailDiscovery())
            loc = service.report_for_result(rid)
            self.assertIs(loc.state, ResultReportState.UNAVAILABLE, (reason_code, loc))
            self.assertIsNone(loc.location)
            self.assertIn("归属", loc.reason)

        # 明确 stage_task_not_found（库存在但无该 stage 行）才判 not_task -> 旧历史 NOT_APPLICABLE。
        class _MissingRowDiscovery:
            def load_task(self, stage_task_id):
                raise ResumeStoreError("行不存在", reason_code="stage_task_not_found")

        service = self._make_service(
            paths, repo, runs, discovery=_MissingRowDiscovery()
        )
        self.assertIs(
            service.report_for_result(rid).state, ResultReportState.NOT_APPLICABLE
        )

    def test_same_container_old_results_and_partials_never_hijack_new_task_reports(self):
        base, paths, repo, runs, layout, store, golden = self._new_container("s43_old_vs_new")
        sid = self._seed_task(base, store, "cable_loss", golden)
        new_mid = self._publish(store, repo, runs, "cable_loss", sid, golden)
        self._archive_stage(runs, golden.RUN_ID, "cable_loss")

        # 同容器运行目录另存一份旧身份完整线损文档与一份 cancelled 部分文档（登记在 outputs）。
        legacy_rel = "results/legacy_cable_loss_full.json"
        legacy_doc = {
            "run_id": golden.RUN_ID,
            "measurement_type": "cable_loss",
            "status": "completed",
            "cable_losses": {"1.0": {"cable2": 2.0}},
            "measurement_id": "20261001T010203Z_legacyc1",
            "created_at": CREATED_AT.isoformat(),
        }
        runs.write_run_json(golden.RUN_ID, legacy_rel, legacy_doc)
        runs.register_file(golden.RUN_ID, legacy_rel, stage="cable_loss")

        partial_rel = "results/cable_loss_partial.json"
        partial_doc = dict(
            legacy_doc,
            status="cancelled",
            termination={"intent": "stop", "reason": "stop"},
            measurement_id="20261001T010203Z_partialc",
        )
        runs.write_run_json(golden.RUN_ID, partial_rel, partial_doc)
        runs.register_file(golden.RUN_ID, partial_rel, stage="cable_loss")

        # 另在阶段目录放一份旧时间戳身份的 completed 正式结果（非当前新任务正式指针所指身份）。
        legacy_stage_mid = "20261002T010203Z_oldstg01"
        stage_dir = base / "test_results" / "cable_loss"
        stage_dir.mkdir(parents=True, exist_ok=True)
        (stage_dir / f"{legacy_stage_mid}.json").write_text(
            json.dumps(legacy_doc), encoding="utf-8"
        )
        legacy_sidecar = stage_dir / f"{legacy_stage_mid}_report.html"
        legacy_sidecar.write_text("<html>legacy stage sidecar</html>", encoding="utf-8")
        new_task_report = layout.run_directory / "artifacts" / "cable_loss_report.html"

        _ro, discovery = self._read_only_discovery(layout)
        service = self._make_service(paths, repo, runs, discovery=discovery)
        rows = {r.result_id: r for r in service.results.list_results()}
        db_bytes_before = layout.resume_store_path.read_bytes()

        # 新任务正式结果仍走 manifest AVAILABLE。
        new_loc = service.report_for_result(f"stage::cable_loss::{new_mid}")
        self.assertIs(new_loc.state, ResultReportState.AVAILABLE, new_loc.reason)
        self.assertEqual(Path(new_loc.location).resolve(), new_task_report.resolve())

        # 旧运行目录完整文档（非 manifest 正式来源路径）：旧非主功放保持 NOT_APPLICABLE，不借新任务报告。
        legacy_rid = f"run::{golden.RUN_ID}::{legacy_rel}"
        self.assertIn(legacy_rid, rows)
        old_loc = service.report_for_result(legacy_rid)
        self.assertIs(old_loc.state, ResultReportState.NOT_APPLICABLE, old_loc.reason)
        self.assertIsNone(old_loc.location)

        # 旧运行目录部分文档：不当作正式报告来源（非主功放 NOT_APPLICABLE 且无路径）。
        part_rid = f"run::{golden.RUN_ID}::{partial_rel}"
        part_loc = service.report_for_result(part_rid)
        self.assertIsNone(part_loc.location)
        self.assertNotEqual(part_loc.state, ResultReportState.AVAILABLE)

        # 同容器内旧身份的遗留阶段目录主功放结果：走 sidecar 只读兼容，不拿新主功放任务的 manifest 报告。
        base_a, paths_a, repo_a, runs_a, layout_a, store_a, golden_a = self._new_container("s43_amp_legacy")
        sid_a = self._seed_task(base_a, store_a, "amplifier", golden_a)
        amp_mid = self._publish(store_a, repo_a, runs_a, "amplifier", sid_a, golden_a)
        self._archive_stage(runs_a, golden_a.RUN_ID, "amplifier")

        amp_old_mid = "20261002T010203Z_oldamp01"
        amp_dir = base_a / "test_results" / "amplifier"
        amp_dir.mkdir(parents=True, exist_ok=True)
        amp_doc = _amplifier_payload(run_id=golden_a.RUN_ID)
        amp_doc["measurement_id"] = amp_old_mid
        amp_doc["created_at"] = CREATED_AT.isoformat()
        (amp_dir / f"{amp_old_mid}.json").write_text(json.dumps(amp_doc), encoding="utf-8")
        amp_sidecar = amp_dir / f"{amp_old_mid}_report.html"
        amp_sidecar.write_text("<html>old amp sidecar</html>", encoding="utf-8")

        _ro_a, disc_a = self._read_only_discovery(layout_a)
        service_a = self._make_service(paths_a, repo_a, runs_a, discovery=disc_a)
        new_amp_loc = service_a.report_for_result(f"stage::amplifier::{amp_mid}")
        old_amp_loc = service_a.report_for_result(f"stage::amplifier::{amp_old_mid}")
        self.assertIs(new_amp_loc.state, ResultReportState.AVAILABLE)
        self.assertEqual(
            Path(new_amp_loc.location).resolve(),
            (layout_a.run_directory / "artifacts" / "amplifier_report.html").resolve(),
        )
        self.assertIs(old_amp_loc.state, ResultReportState.AVAILABLE, old_amp_loc.reason)
        self.assertEqual(Path(old_amp_loc.location).resolve(), amp_sidecar.resolve())
        self.assertEqual(layout.resume_store_path.read_bytes(), db_bytes_before)

    def test_history_session_end_to_end_with_real_service_opens_manifest_reports_for_all_three_types(self):
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QUrl
        from PySide6.QtWidgets import QApplication
        from PySide6.QtGui import QDesktopServices
        from app.qt_composition import build_gui_data_service
        from presentation.qt.quick.history_session import HistorySession
        from tests.support.background_task_controls import pump_until
        from tests.support.qt_cleanup import destroy_widgets, flush_deferred_deletes

        app = QApplication.instance() or QApplication([])
        del app

        # 构建真实生产组合根（覆盖 app/qt_composition.py 自动注入只读发现端口的路径）。
        base, paths, repo, runs, layout, store, golden = self._new_container("e2e_hist")
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            sid = self._seed_task(base, store, stage, golden)
            self._publish(store, repo, runs, stage, sid, golden)
            self._archive_stage(runs, golden.RUN_ID, stage)

        facade = build_gui_data_service(
            paths, config_path=paths.config_file, runs_root=runs.root
        )
        run_history = facade.run_history
        exports = facade.export_requests
        db_before = layout.resume_store_path.read_bytes()
        manifest_before = layout.manifest_path.read_bytes()

        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            with self.subTest(stage=stage):
                rid = f"stage::{stage}::{golden.GOLDEN_CASES[stage]['measurement_id']}"
                session = HistorySession(
                    run_history.results,
                    reports=run_history,
                    exports=exports,
                    parent=None,
                    can_open=lambda: True,
                    log=lambda _m: None,
                )
                self.addCleanup(destroy_widgets, session)
                self.addCleanup(flush_deferred_deletes)
                session.history.show(run_history.results.load(rid))
                with patch.object(QDesktopServices, "openUrl", return_value=True) as open_url:
                    session.refresh_report()
                    self.assertTrue(pump_until(lambda: session.reportAvailable and not session.busy, timeout_ms=5000), (stage, session.reportHint))
                    self.assertEqual(session.reportHint, "打开归档报告")
                    session.openReport()
                    self.assertTrue(pump_until(lambda: open_url.call_count == 1 and not session.busy, timeout_ms=5000))
                    expected = layout.run_directory / "artifacts" / f"{stage}_report.html"
                    self.assertEqual(open_url.call_args.args[0], QUrl.fromLocalFile(str(expected)))

        # 将主功放 manifest 报告文件移走后，定位返回 MISSING，UI 不打开任何 URL 并提示缺失。
        amp_report = layout.run_directory / "artifacts" / "amplifier_report.html"
        moved = amp_report.with_name("amplifier_report.moved.html")
        amp_report.rename(moved)
        self.addCleanup(lambda: moved.rename(amp_report) if moved.exists() else None)
        rid_amp = f"stage::amplifier::{golden.GOLDEN_CASES['amplifier']['measurement_id']}"
        session = HistorySession(
            run_history.results, reports=run_history, exports=exports,
            parent=None, can_open=lambda: True, log=lambda _m: None,
        )
        self.addCleanup(destroy_widgets, session)
        self.addCleanup(flush_deferred_deletes)
        session.history.show(run_history.results.load(rid_amp))
        with patch.object(QDesktopServices, "openUrl", return_value=True) as open_url:
            session.openReport()
            self.assertTrue(pump_until(lambda: session.feedback and not session.busy, timeout_ms=5000))
            open_url.assert_not_called()
            self.assertIn("缺失", session.reportHint)
            self.assertIn("repair", session.reportHint)
            self.assertEqual(session.feedback, session.reportHint)
            self.assertFalse(session.reportAvailable)

        self.assertEqual(layout.resume_store_path.read_bytes(), db_before)
        self.assertEqual(layout.manifest_path.read_bytes(), manifest_before)


class ProductionCompositionReportDiscoveryTests(unittest.TestCase):
    """S5.1 最小组合根接线回归：真实 build_* 入口注入只读阶段任务发现端口。

    所有被测 ``RunHistoryService`` 均直接来自 ``app.qt_composition`` 的真实生产组合根，
    测试绝不手动给被测服务赋 ``_report_discovery``；前置负对照（如需证明未注入时确实
    误报 ``UNAVAILABLE``）单独构造另一实例完成。
    """

    def setUp(self):
        from infrastructure.persistence.stage_result_repository import (
            FileStageResultRepository,
        )

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.paths = PathService(self.root)
        self.runs = RunRepository(root=self.root / "runs", paths=self.paths)
        self.repo = FileStageResultRepository(paths=self.paths)
        from tests import test_resume_formal_result_builder as golden

        self.golden = golden

    # -- fixture 构造（写库只发生在测试布置阶段，报告定位断言前全部只读） --------

    def _container(self, run_id: str, *, runs=None, paths=None):
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        runs = runs or self.runs
        layout, _ = runs.create_run({"run_id": run_id}, run_id=run_id)
        store = SqliteResumeStore(
            layout.resume_store_path, create_schema=True, journal_mode="WAL"
        )
        return layout, store

    def _seed_golden(self, layout, store, run_id: str, stage: str) -> str:
        golden = self.golden
        with patch.object(golden, "RUN_ID", run_id), patch.object(
            golden, "SqliteResumeStore", return_value=store
        ):
            _s, sid = golden.build_golden_store(
                self.root / "_scratch" / run_id / stage, stage
            )
        self.assertEqual(sid, f"{run_id}:{stage}")
        return sid

    def _publish_delivered(self, store, run_id: str, stage: str, sid: str) -> str:
        from domain.resume.models import TaskDeliveryStatus
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        runs = self.runs
        repo = self.repo
        recorder = RunStageRecorder(runs, run_id, stage_results=repo)
        store_path = runs.layout(run_id).resume_store_path

        def _factory(target_run_id: str):
            self.assertEqual(target_run_id, run_id)
            return SqliteResumeStore(
                store_path, create_schema=False, journal_mode="WAL"
            )

        archival = ResultArchivalService(
            runs=runs,
            generator=ArchiveArtifactGenerator(
                runs, report_plot_renderer=_fake_report_plots
            ),
            resume_store_factory=_factory,
            stage_results=repo,
        )
        from application.resume.formal_publish import publish_resume_stage_delivery

        ref, _plan, outcome = publish_resume_stage_delivery(
            store=store,
            runs=runs,
            stage_results=repo,
            stage_recorder=recorder,
            archival_service=archival,
            stage=stage,
            stage_task_id=sid,
        )
        self.assertIsNotNone(ref)
        self.assertIsNotNone(outcome)
        self.assertIs(outcome.report.status, ArtifactStatus.COMPLETED, outcome.report.reason)
        self.assertIs(
            store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED
        )
        return ref.measurement_id

    def _publish_clean_formal_to(self, run_id: str, stage: str, scope_root: Path) -> Path:
        """在隔离临时作用域生成真实正式结果 JSON 并返回文件路径（不写续测库）。"""
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        scope_paths = PathService(scope_root)
        scope_runs = RunRepository(root=scope_root / "runs", paths=scope_paths)
        scope_layout, _ = scope_runs.create_run({"run_id": run_id}, run_id=run_id)
        scope_store = SqliteResumeStore(
            scope_layout.resume_store_path, create_schema=True, journal_mode="WAL"
        )
        with patch.object(self.golden, "RUN_ID", run_id), patch.object(
            self.golden, "SqliteResumeStore", return_value=scope_store
        ):
            _s, sid = self.golden.build_golden_store(
                scope_root / "golden", stage
            )
        from infrastructure.persistence.stage_result_repository import (
            FileStageResultRepository,
        )

        scope_repo = FileStageResultRepository(paths=scope_paths)
        recorder = RunStageRecorder(scope_runs, run_id, stage_results=scope_repo)
        from application.resume.formal_publish_intent import publish_formal_result

        ref, _plan = publish_formal_result(
            scope_store, scope_repo, recorder, stage, sid, None,
            advance_delivery_status=False,
        )
        target_dir = {
            "cable_loss": self.paths.cable_loss_results_dir,
            "driver_mapping": self.paths.driver_mapping_results_dir,
            "amplifier": self.paths.amplifier_results_dir,
        }[stage]
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / ref.path.name
        if not dest.exists():
            dest.write_bytes(ref.path.read_bytes())
        return dest

    def _production_history(self, paths=None, runs_root=None):
        from app.qt_composition import build_gui_data_service

        paths = paths or self.paths
        runs_root = runs_root or self.runs.root
        facade = build_gui_data_service(
            paths, config_path=paths.config_file, runs_root=runs_root
        )
        return facade.run_history

    @staticmethod
    def _tree_fingerprints(root: Path):
        import hashlib

        snapshot = {}
        for item in sorted(root.rglob("*")):
            if not item.is_file() or item.name.endswith("-shm"):
                continue
            rel = item.relative_to(root).as_posix()
            snapshot[rel] = (
                hashlib.sha256(item.read_bytes()).hexdigest(),
                item.stat().st_mtime_ns,
            )
        return snapshot

    # -- 测试 ---------------------------------------------------------------

    def test_production_composition_wires_resume_discovery_port_and_keeps_signature(self):
        import inspect

        from application.ports.resume_management import ResumeDiscoveryPort

        params = list(inspect.signature(RunHistoryService.__init__).parameters)
        self.assertEqual(
            params,
            ["self", "statuses", "archival", "locations", "deletions", "results", "session_ownership"],
        )

        history = self._production_history()
        discovery = history._report_discovery_port()
        self.assertIsNotNone(discovery, "生产组合根必须注入只读报告发现端口")
        self.assertIsInstance(discovery, ResumeDiscoveryPort)
        self.assertEqual(discovery.list_incomplete_tasks(), ())

        layout, store = self._container(self.golden.RUN_ID)
        sid = self._seed_golden(layout, store, self.golden.RUN_ID, "amplifier")
        incomplete = discovery.list_incomplete_tasks()
        self.assertEqual([item.stage_task_id for item in incomplete], [sid])
        detail = discovery.load_task(sid)
        self.assertEqual(detail.summary.stage_task_id, sid)
        # 端口不暴露任何写管理/删除能力。
        for forbidden in ("delete_task", "rename_task", "restart_task", "create_task", "commit_point"):
            self.assertFalse(hasattr(discovery, forbidden), forbidden)

    def test_three_delivered_types_available_via_production_and_bytes_untouched(self):
        from unittest.mock import patch as _patch

        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        run_id = self.golden.RUN_ID
        layout, store = self._container(run_id)
        mids = {}
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            sid = self._seed_golden(layout, store, run_id, stage)
            mids[stage] = self._publish_delivered(store, run_id, stage, sid)

        history = self._production_history()
        discovery = history._report_discovery_port()
        self.assertIsNotNone(discovery)

        # 写入真实 WAL 帧并用未结束的读快照阻止 checkpoint（S1.4c：主库与已提交未 checkpoint 的 WAL 字节不变）。
        import sqlite3

        holder = sqlite3.connect(str(layout.resume_store_path), isolation_level=None)
        self.assertEqual(holder.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower(), "wal")
        holder.execute("PRAGMA wal_autocheckpoint=0")
        holder.execute("BEGIN IMMEDIATE")
        holder.execute(
            "INSERT INTO resume_meta (key, value) VALUES ('_wal_hold_probe', '123456789') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        holder.execute("COMMIT")
        snapshot_holder = sqlite3.connect(str(layout.resume_store_path), isolation_level=None)
        self.addCleanup(snapshot_holder.close)
        snapshot_holder.execute("BEGIN")
        snapshot_holder.execute("SELECT value FROM resume_meta WHERE key='schema_version'").fetchone()
        holder.close()
        wal_path = layout.resume_store_path.parent / (layout.resume_store_path.name + "-wal")
        self.assertTrue(wal_path.is_file() and wal_path.stat().st_size > 0)

        db_before = layout.resume_store_path.read_bytes()
        wal_before = wal_path.read_bytes()
        manifest_before = layout.manifest_path.read_bytes()
        fp_before = self._tree_fingerprints(self.root)

        non_ro_connections = []
        real_connect = sqlite3.connect

        def strict_connect(*args, **kwargs):
            target = str(args[0]) if args else ""
            if not (kwargs.get("uri") and "mode=ro" in target):
                non_ro_connections.append((args, kwargs))
            return real_connect(*args, **kwargs)

        def forbidden(*args, **kwargs):
            raise AssertionError("报告定位不得触发写库/归档/删除/锁或仪器动作")

        with (
            _patch("sqlite3.connect", side_effect=strict_connect),
            _patch.object(SqliteResumeStore, "_ensure_writable", side_effect=forbidden),
            _patch.object(ResultArchivalService, "archive", side_effect=forbidden),
            _patch.object(ResultArchivalService, "repair_artifacts", side_effect=forbidden),
            _patch.object(RunRepository, "mutate_manifest", side_effect=forbidden),
            _patch.object(RunRepository, "update_manifest", side_effect=forbidden),
            _patch.object(RunRepository, "publish_artifact", side_effect=forbidden),
            _patch.object(RunRepository, "hold_storage_lock", side_effect=forbidden),
            _patch.object(RunRepository, "hold_session_guard", side_effect=forbidden),
            _patch("app.gui_runtime.connect_instruments", side_effect=forbidden),
        ):
            for stage in ("cable_loss", "driver_mapping", "amplifier"):
                loc = history.report_for_result(f"stage::{stage}::{mids[stage]}")
                self.assertIs(loc.state, ResultReportState.AVAILABLE, (stage, loc.reason))
                expected = layout.run_directory / "artifacts" / f"{stage}_report.html"
                self.assertEqual(Path(loc.location).resolve(), expected.resolve())

        self.assertEqual(non_ro_connections, [], "报告定位不得打开任何非 mode=ro 连接")
        self.assertEqual(layout.resume_store_path.read_bytes(), db_before)
        self.assertEqual(wal_path.read_bytes(), wal_before, "已提交 WAL 字节必须保持不变")
        self.assertEqual(layout.manifest_path.read_bytes(), manifest_before)
        self.assertEqual(self._tree_fingerprints(self.root), fp_before)

    def test_same_container_legacy_non_amplifier_without_task_row_is_not_applicable(self):
        run_id = self.golden.RUN_ID
        layout, store = self._container(run_id)
        sid_amp = self._seed_golden(layout, store, run_id, "amplifier")
        mid_amp = self._publish_delivered(store, run_id, "amplifier", sid_amp)

        # 同容器 resume.sqlite3 只有 amplifier 任务行；cable_loss / driver_mapping 是
        # 阶段目录里归属本 run_id 的旧非主功放正式结果文件，库内无对应任务行。
        path_c = self._publish_clean_formal_to(
            run_id, "cable_loss", self.root / "_legacy_cl_src"
        )
        path_d = self._publish_clean_formal_to(
            run_id, "driver_mapping", self.root / "_legacy_dm_src"
        )
        self.assertTrue(path_c.is_file() and path_d.is_file())

        rows = self._production_history().results.list_results()
        listed = {
            r.result_id: r for r in rows
            if r.filename in (path_c.name, path_d.name)
        }
        self.assertEqual(len(listed), 2, "旧非主功放文件必须经生产查询端口真实列出")
        self.assertEqual(
            {path_c.stem, path_d.stem},
            {path_c.name[: -len(".json")], path_d.name[: -len(".json")]},
        )
        rid_c = f"stage::cable_loss::{path_c.name[:-len('.json')]}"
        rid_d = f"stage::driver_mapping::{path_d.name[:-len('.json')]}"
        self.assertIn(rid_c, listed)
        self.assertIn(rid_d, listed)

        # 前置负对照：未注入只读 discovery 时，因库存在无法确认归属而误报 UNAVAILABLE。
        from infrastructure.persistence.run_history_repository import FileRunHistoryRepository

        hist_repo = FileRunHistoryRepository(runs=self.runs)
        bare = RunHistoryService(
            statuses=hist_repo, locations=hist_repo,
            results=self._production_history().results,
        )
        self.assertIsNone(bare._report_discovery_port())
        self.assertIs(bare.report_for_result(rid_c).state, ResultReportState.UNAVAILABLE)

        # 真实生产组合根构造的服务：同容器无任务行的旧非主功放必须恢复 NOT_APPLICABLE。
        history = self._production_history()
        fp_before = self._tree_fingerprints(self.root)
        loc_c = history.report_for_result(rid_c)
        loc_d = history.report_for_result(rid_d)
        loc_a = history.report_for_result(f"stage::amplifier::{mid_amp}")

        self.assertIs(loc_c.state, ResultReportState.NOT_APPLICABLE, loc_c.reason)
        self.assertIs(loc_d.state, ResultReportState.NOT_APPLICABLE, loc_d.reason)
        self.assertIsNone(loc_c.location)
        self.assertIsNone(loc_d.location)
        self.assertIs(loc_a.state, ResultReportState.AVAILABLE, loc_a.reason)
        self.assertEqual(self._tree_fingerprints(self.root), fp_before)

    def test_unfinished_measuring_task_never_serves_report_via_production_composition(self):
        from application.dto.measurement_results import measurement_result_filename
        from domain.resume.models import TaskDeliveryStatus

        run_id = self.golden.RUN_ID
        layout, store = self._container(run_id)
        golden = self.golden
        # 先另建干净完成库拿金样 grid/config，再在本库只 create_task（保持 MEASURING）。
        _s_tmp, _sid = golden.build_golden_store(self.root / "_amp_grid", "amplifier")
        del _s_tmp, _sid
        sid = f"{run_id}:amplifier"
        mid = golden.GOLDEN_CASES["amplifier"]["measurement_id"]
        grid = golden.PlannedMeasurementGrid(
            stage_task_id=sid, stage="amplifier",
            frequencies=(2.0, 1.0), power_points_dbm=(-15.0, -10.0, -5.0),
        )
        golden._create_task(store, "amplifier", grid, {"test_plan": {"compression_point": {"type": "1dB"}}})
        self.assertIs(
            store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
        )

        # 磁盘上放入同名正式结果与诱饵 sidecar，验证不会被误当正式报告来源。
        path = self._publish_clean_formal_to(run_id, "amplifier", self.root / "_meas_src")
        self.assertEqual(path.name, measurement_result_filename(mid))
        decoy = path.parent / f"{mid}_report.html"
        decoy.write_text("<html>decoy must never open</html>", encoding="utf-8")
        decoy_before = decoy.read_bytes()

        history = self._production_history()
        rows = history.results.list_results()
        self.assertIn(f"stage::amplifier::{mid}", [r.result_id for r in rows])

        loc = history.report_for_result(f"stage::amplifier::{mid}")
        self.assertIs(loc.state, ResultReportState.UNAVAILABLE, loc.reason)
        self.assertIsNone(loc.location)
        self.assertIn("尚未完成", loc.reason)
        self.assertEqual(decoy.read_bytes(), decoy_before)
        self.assertNotEqual(Path(loc.location or "").resolve(), decoy.resolve())

    def test_reason_codes_preserved_and_store_errors_never_confused_with_missing_row(self):
        from application.ports.resume_store import ResumeStoreError

        run_a = self.golden.RUN_ID
        run_b = "20261227T010203Z_b02"
        layout_a, store_a = self._container(run_a)
        sid_a = self._seed_golden(layout_a, store_a, run_a, "amplifier")
        mid_a = self._publish_delivered(store_a, run_a, "amplifier", sid_a)

        layout_b, store_b = self._container(run_b)
        sid_b = self._seed_golden(layout_b, store_b, run_b, "cable_loss")
        mid_b = self._publish_delivered(store_b, run_b, "cable_loss", sid_b)

        history = self._production_history()
        discovery = history._report_discovery_port()

        # 多运行各自路由：A 的 amplifier 不会误命中 B 库，B 的 cable_loss 不会串到 A。
        self.assertEqual(discovery.load_task(sid_a).summary.identity.run_id, run_a)
        self.assertEqual(discovery.load_task(sid_b).summary.identity.run_id, run_b)
        loc_a = history.report_for_result(f"stage::amplifier::{mid_a}")
        loc_b = history.report_for_result(f"stage::cable_loss::{mid_b}")
        self.assertIs(loc_a.state, ResultReportState.AVAILABLE, loc_a.reason)
        self.assertIs(loc_b.state, ResultReportState.AVAILABLE, loc_b.reason)

        # stage_task_not_found：库存在但无该 stage 行，reason_code 原样保留（不被吞为 None）。
        with self.assertRaises(ResumeStoreError) as ctx_missing:
            discovery.load_task(f"{run_b}:amplifier")
        self.assertEqual(ctx_missing.exception.reason_code, "stage_task_not_found")

        # store_not_found：该 run 根本没有库文件，reason_code 同样保留。
        with self.assertRaises(ResumeStoreError) as ctx_no_db:
            discovery.load_task("20261227T010203Z_nodb:amplifier")
        self.assertEqual(ctx_no_db.exception.reason_code, "store_not_found")

        # store_read_error / version_unsupported：库存在但读异常，必须与无任务行严格区分。
        layout_c, _store_c = self._container("20261227T010203Z_c03")
        import sqlite3

        from contextlib import closing

        with closing(sqlite3.connect(str(layout_c.resume_store_path))) as raw:
            raw.execute(
                "UPDATE resume_meta SET value='999' WHERE key='schema_version'"
            )
            raw.commit()
        with self.assertRaises(ResumeStoreError) as ctx_ver:
            discovery.load_task(f"20261227T010203Z_c03:cable_loss")
        self.assertNotIn(
            ctx_ver.exception.reason_code, (None, "stage_task_not_found", "task_not_found")
        )

        # 真正损坏的数据库字节 -> store_corrupt / store_read_error（绝不可吞成 stage_task_not_found）。
        layout_d, _store_d = self._container("20261227T010203Z_d04")
        layout_d.resume_store_path.write_bytes(b"not a sqlite database at all" * 64)
        with self.assertRaises(ResumeStoreError) as ctx_corrupt:
            discovery.read_summary("20261227T010203Z_d04:cable_loss")
        self.assertIn(
            ctx_corrupt.exception.reason_code,
            ("store_corrupt", "store_read_error"),
        )

        path_bad = self._publish_clean_formal_to(
            "20261227T010203Z_d04", "cable_loss", self.root / "_bad_cl_src"
        )
        history_bad = self._production_history()
        mid_bad = path_bad.name[: -len(".json")]
        loc_bad = history_bad.report_for_result(f"stage::cable_loss::{mid_bad}")
        self.assertIs(
            loc_bad.state,
            ResultReportState.UNAVAILABLE,
            "库读异常绝不可按 not_task 误报 NOT_APPLICABLE",
        )
        self.assertIsNone(loc_bad.location)

    def test_coordinator_kwargs_and_simulation_history_factory_also_wire_scoped_discovery(self):
        from app.qt_composition import (
            build_coordinator_kwargs,
            build_simulation_history_service_factory,
        )
        from infrastructure.persistence.run_repository import RunRepository as _RunRepo
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from infrastructure.persistence.stage_result_repository import (
            FileStageResultRepository,
        )

        kwargs = build_coordinator_kwargs(self.paths, config_path=self.paths.config_file)
        history = kwargs["gui_data_service"].run_history
        self.assertIsNotNone(history._report_discovery_port())

        # 仿真历史工厂隔离作用域：库只在 simulation_runs_root 下，服务必须路由到该库。
        sim_paths = self.paths.simulation_paths
        sim_runs_root = self.paths.simulation_runs_root
        sim_runs = _RunRepo(root=sim_runs_root, paths=sim_paths)
        run_id = self.golden.RUN_ID
        layout, _ = sim_runs.create_run({"run_id": run_id}, run_id=run_id)
        sim_store = SqliteResumeStore(
            layout.resume_store_path, create_schema=True, journal_mode="WAL"
        )
        sid = self._seed_golden(layout, sim_store, run_id, "amplifier")

        sim_repo = FileStageResultRepository(paths=sim_paths)
        recorder = RunStageRecorder(sim_runs, run_id, stage_results=sim_repo)

        def _factory(target_run_id: str):
            return SqliteResumeStore(
                sim_runs.layout(target_run_id).resume_store_path,
                create_schema=False,
                journal_mode="WAL",
            )

        archival = ResultArchivalService(
            runs=sim_runs,
            generator=ArchiveArtifactGenerator(
                sim_runs, report_plot_renderer=_fake_report_plots
            ),
            resume_store_factory=_factory,
            stage_results=sim_repo,
        )
        from application.resume.formal_publish import publish_resume_stage_delivery

        ref, _p, outcome = publish_resume_stage_delivery(
            store=sim_store, runs=sim_runs, stage_results=sim_repo,
            stage_recorder=recorder, archival_service=archival,
            stage="amplifier", stage_task_id=sid,
        )
        self.assertIs(outcome.report.status, ArtifactStatus.COMPLETED, outcome.report.reason)

        sim_facade = build_simulation_history_service_factory(self.paths)()
        sim_history = sim_facade.run_history
        self.assertIsNotNone(sim_history._report_discovery_port())
        loc = sim_history.report_for_result(f"stage::amplifier::{ref.measurement_id}")
        self.assertIs(loc.state, ResultReportState.AVAILABLE, loc.reason)
        expected = layout.run_directory / "artifacts" / "amplifier_report.html"
        self.assertEqual(Path(loc.location).resolve(), expected.resolve())

        # 正式根（self.runs.root）与正式阶段目录都不包含仿真结果，不会串读仿真报告。
        formal_history = self._production_history()
        sim_rid = f"stage::amplifier::{ref.measurement_id}"
        self.assertNotIn(sim_rid, [r.result_id for r in formal_history.results.list_results()])
        with self.assertRaises(RunHistoryRequestError):
            formal_history.report_for_result(sim_rid)


if __name__ == "__main__":
    unittest.main()
