"""步骤 6：归档结果到页面文案的映射（无 Qt、无文件访问）。"""

import unittest

from application.dto.archival import (
    ArchivalOutcome,
    ArchivalStatus,
    ArchivalTestStatus,
    ArchivedArtifact,
)
from domain.run.models import ArtifactKind
from presentation.qt.archival_status import (
    TONE_ERROR,
    TONE_INFO,
    TONE_SUCCESS,
    TONE_WARNING,
    ArchivalSummary,
    summarize_archival,
    summarize_archival_missing,
    summarize_archival_running,
    summarize_archival_saving,
    summarize_test_failure,
    summarize_test_stopped,
)
from presentation.qt.measurement_state import MeasurementKind


RUN_ID = "20260101T000000Z_deadbeef"
CSV_PATH = "artifacts/amplifier.csv"
REPORT_PATH = "artifacts/amplifier_report.html"


def _amplifier_outcome(
    *,
    csv: ArchivedArtifact | None = None,
    report: ArchivedArtifact | None = None,
    test_status: ArchivalTestStatus = ArchivalTestStatus.COMPLETED,
    formal_result_path: str | None = "results/amplifier_measurement.json",
) -> ArchivalOutcome:
    return ArchivalOutcome(
        run_id=RUN_ID,
        stage="amplifier",
        test_status=test_status,
        formal_result_path=formal_result_path,
        artifacts=(
            csv or ArchivedArtifact.completed(ArtifactKind.CSV, CSV_PATH),
            report or ArchivedArtifact.completed(ArtifactKind.REPORT, REPORT_PATH),
        ),
        archived_at="2026-01-01T00:00:00+00:00",
    )


class ArchivalSummaryTests(unittest.TestCase):
    def test_completed_amplifier_offers_location_and_report(self):
        outcome = _amplifier_outcome()

        self.assertIs(outcome.archive_status, ArchivalStatus.COMPLETED)
        summary = summarize_archival(outcome)

        self.assertIn("自动归档", summary.headline)
        self.assertEqual(summary.tone, TONE_SUCCESS)
        self.assertIn(RUN_ID, summary.detail)
        self.assertIn(CSV_PATH, summary.detail)
        self.assertIn(REPORT_PATH, summary.detail)

    def test_failed_artifact_keeps_the_run_id_and_the_report(self):
        outcome = _amplifier_outcome(
            csv=ArchivedArtifact.failed(ArtifactKind.CSV, "磁盘空间不足"),
        )

        self.assertIs(outcome.archive_status, ArchivalStatus.PARTIAL)
        summary = summarize_archival(outcome)

        self.assertIn("部分", summary.headline)
        self.assertEqual(summary.tone, TONE_WARNING)
        self.assertIn("磁盘空间不足", summary.detail)
        self.assertIn(RUN_ID, summary.detail)
        self.assertIn("补生成", summary.detail)
        self.assertTrue(summary.can_regenerate)

    def test_all_artifacts_failed_still_points_at_the_run(self):
        outcome = _amplifier_outcome(
            csv=ArchivedArtifact.failed(ArtifactKind.CSV, "写入失败"),
            report=ArchivedArtifact.failed(ArtifactKind.REPORT, "渲染失败"),
        )

        summary = summarize_archival(outcome)

        self.assertEqual(summary.tone, TONE_WARNING)
        self.assertIn("补生成", summary.detail)
        self.assertTrue(summary.can_regenerate)

    def test_completed_and_stage_only_summaries_offer_no_repair(self):
        """补生成只出现在“产物失败”上；成功与不适用都不提供按钮。"""
        completed = summarize_archival(_amplifier_outcome())
        stage_only = summarize_archival(
            ArchivalOutcome(
                run_id=RUN_ID,
                stage="cable_loss",
                test_status=ArchivalTestStatus.PARTIAL,
                formal_result_path="inputs/cable_loss.json",
                artifacts=(
                    ArchivedArtifact.not_applicable(ArtifactKind.CSV),
                    ArchivedArtifact.not_applicable(ArtifactKind.REPORT),
                ),
            )
        )

        self.assertFalse(completed.can_regenerate)
        self.assertFalse(stage_only.can_regenerate)

    def test_pending_artifacts_report_that_generation_continues(self):
        outcome = _amplifier_outcome(
            csv=ArchivedArtifact.pending(ArtifactKind.CSV),
            report=ArchivedArtifact.pending(ArtifactKind.REPORT),
        )

        self.assertIs(outcome.archive_status, ArchivalStatus.PENDING)
        summary = summarize_archival(outcome)

        self.assertEqual(summary.tone, TONE_INFO)
        self.assertIn("仍在生成", summary.headline)

    def test_stage_only_run_is_archived_without_deliverables(self):
        outcome = ArchivalOutcome(
            run_id=RUN_ID,
            stage="cable_loss",
            test_status=ArchivalTestStatus.PARTIAL,
            formal_result_path="inputs/cable_loss.json",
            artifacts=(
                ArchivedArtifact.not_applicable(ArtifactKind.CSV),
                ArchivedArtifact.not_applicable(ArtifactKind.REPORT),
            ),
        )

        summary = summarize_archival(outcome)

        self.assertEqual(summary.tone, TONE_SUCCESS)
        self.assertIn("阶段结果已自动归档", summary.headline)
        self.assertIn("inputs/cable_loss.json", summary.detail)
        self.assertIn(RUN_ID, summary.detail)

    def test_cancelled_archive_has_no_artifacts_and_no_report(self):
        outcome = ArchivalOutcome(
            run_id=RUN_ID,
            stage="amplifier",
            test_status=ArchivalTestStatus.CANCELLED,
            artifacts=(
                ArchivedArtifact.not_applicable(ArtifactKind.CSV),
                ArchivedArtifact.not_applicable(ArtifactKind.REPORT),
            ),
        )

        self.assertIs(outcome.archive_status, ArchivalStatus.NOT_APPLICABLE)
        summary = summarize_archival(outcome)

        self.assertIn("已停止", summary.headline)
        self.assertEqual(summary.tone, TONE_WARNING)

    def test_failed_archive_distinguishes_saved_and_missing_results(self):
        without_result = ArchivalOutcome(
            run_id=RUN_ID,
            stage="driver_mapping",
            test_status=ArchivalTestStatus.FAILED,
            artifacts=(
                ArchivedArtifact.not_applicable(ArtifactKind.CSV),
                ArchivedArtifact.not_applicable(ArtifactKind.REPORT),
            ),
        )
        with_result = ArchivalOutcome(
            run_id=RUN_ID,
            stage="driver_mapping",
            test_status=ArchivalTestStatus.FAILED,
            formal_result_path="inputs/driver_mapping.json",
            artifacts=(
                ArchivedArtifact.not_applicable(ArtifactKind.CSV),
                ArchivedArtifact.not_applicable(ArtifactKind.REPORT),
            ),
        )

        missing = summarize_archival(without_result)
        kept = summarize_archival(with_result)

        self.assertEqual(missing.tone, TONE_ERROR)
        self.assertIn("没有保存正式结果", missing.detail)
        self.assertEqual(kept.tone, TONE_ERROR)
        self.assertIn("inputs/driver_mapping.json", kept.detail)

    def test_non_formal_payload_is_rejected(self):
        with self.assertRaises(TypeError):
            summarize_archival({"run_id": RUN_ID})


class ArchivalFallbackSummaryTests(unittest.TestCase):
    def test_running_summary_explains_automatic_archival(self):
        summary = summarize_archival_running(MeasurementKind.AMPLIFIER)

        self.assertEqual(summary.tone, TONE_INFO)
        self.assertIn("自动归档", summary.headline)
        self.assertIn("独立结果目录", summary.detail)
        self.assertIn("无需再手动导出", summary.detail)

    def test_saving_summary_says_the_result_is_still_being_written(self):
        summary = summarize_archival_saving(MeasurementKind.CABLE_LOSS)

        self.assertEqual(summary.tone, TONE_INFO)
        self.assertIn("正在保存结果", summary.headline)
        self.assertIn("正式结果保存", summary.detail)
        self.assertIn("自动更新", summary.detail)

    def test_missing_outcome_keeps_the_run_identifiable(self):
        summary = summarize_archival_missing(MeasurementKind.CABLE_LOSS, RUN_ID)

        self.assertEqual(summary.tone, TONE_WARNING)
        self.assertIn("未收到归档结果", summary.headline)
        self.assertIn(RUN_ID, summary.detail)

    def test_missing_outcome_without_run_id_says_status_unknown(self):
        summary = summarize_archival_missing(MeasurementKind.CABLE_LOSS, None)

        self.assertIn("状态未知", summary.detail)

    def test_failure_summary_carries_the_reason(self):
        summary = summarize_test_failure(MeasurementKind.AMPLIFIER, "仪器无响应")

        self.assertEqual(summary.tone, TONE_ERROR)
        self.assertIn("本次未归档结果", summary.headline)
        self.assertIn("仪器无响应", summary.detail)

    def test_failure_summary_never_shows_an_empty_reason(self):
        summary = summarize_test_failure(MeasurementKind.AMPLIFIER, "   ")

        self.assertIn("未提供失败原因", summary.detail)

    def test_stopped_summary_carries_the_stop_reason(self):
        summary = summarize_test_stopped(MeasurementKind.DRIVER_MAPPING, "用户停止")

        self.assertEqual(summary.tone, TONE_WARNING)
        self.assertIn("用户停止", summary.detail)

    def test_stopped_summary_reports_a_saved_partial_result(self):
        summary = summarize_test_stopped(
            MeasurementKind.DRIVER_MAPPING,
            "用户停止",
            "C:/runs/run/results/driver_mapping_partial.json",
        )

        self.assertIn("已保存部分结果", summary.headline)
        self.assertIn("driver_mapping_partial.json", summary.detail)

    def test_unknown_measurement_kind_is_rejected(self):
        with self.assertRaises(ValueError):
            summarize_archival_running("unknown")

    def test_summary_requires_text_and_a_known_tone(self):
        with self.assertRaises(ValueError):
            ArchivalSummary(headline=" ", detail="说明")
        with self.assertRaises(ValueError):
            ArchivalSummary(headline="标题", detail="说明", tone="purple")
        with self.assertRaises(ValueError):
            ArchivalSummary(headline="标题", detail="说明", run_id="  ")
        with self.assertRaises(ValueError):
            ArchivalSummary(
                headline="标题", detail="说明", can_regenerate=True
            )




class S42PartialActualStatusDisplayTests(unittest.TestCase):
    def _build_outcome(self, stage, formal_path, csv, report):
        return ArchivalOutcome(
            run_id=RUN_ID,
            stage=stage,
            test_status=ArchivalTestStatus.PARTIAL,
            formal_result_path=formal_path,
            artifacts=(csv, report),
        )

    def test_partial_completed_cable_loss_and_driver_mapping_show_completed_deliverables(self):
        for stage, formal, csv_path, rep_path in (
            ("cable_loss", "inputs/cable_loss.json", "artifacts/cable_loss.csv", "artifacts/cable_loss_report.html"),
            ("driver_mapping", "inputs/driver_mapping.json", "artifacts/driver_mapping.csv", "artifacts/driver_mapping_report.html"),
        ):
            with self.subTest(stage=stage):
                summary = summarize_archival(self._build_outcome(
                    stage, formal,
                    ArchivedArtifact.completed(ArtifactKind.CSV, csv_path),
                    ArchivedArtifact.completed(ArtifactKind.REPORT, rep_path),
                ))
                self.assertEqual(summary.tone, TONE_SUCCESS)
                self.assertFalse(summary.can_regenerate)
                self.assertIn("已生成", summary.detail)
                self.assertIn(csv_path, summary.detail)
                self.assertIn(rep_path, summary.detail)
                self.assertNotIn("不适用", summary.detail)
                self.assertNotIn("不适用于本阶段", summary.headline)

    def test_partial_shows_pending_and_failed_actual_states_not_na(self):
        for stage, formal in (
            ("cable_loss", "inputs/cable_loss.json"),
            ("driver_mapping", "inputs/driver_mapping.json"),
            ("amplifier", "results/amplifier_measurement.json"),
        ):
            with self.subTest(stage=stage, kind="pending"):
                pending_summary = summarize_archival(self._build_outcome(
                    stage, formal,
                    ArchivedArtifact.completed(ArtifactKind.CSV, f"artifacts/{stage}.csv"),
                    ArchivedArtifact.pending(ArtifactKind.REPORT),
                ))
                self.assertEqual(pending_summary.tone, TONE_INFO)
                self.assertFalse(pending_summary.can_regenerate)
                self.assertIn("CSV 数据已生成", pending_summary.detail)
                self.assertIn("测试报告正在生成", pending_summary.detail)
                self.assertNotIn("不适用", pending_summary.detail)

            with self.subTest(stage=stage, kind="failed"):
                failed_summary = summarize_archival(self._build_outcome(
                    stage, formal,
                    ArchivedArtifact.failed(ArtifactKind.CSV, "磁盘已满"),
                    ArchivedArtifact.completed(ArtifactKind.REPORT, f"artifacts/{stage}_report.html"),
                ))
                self.assertEqual(failed_summary.tone, TONE_WARNING)
                self.assertTrue(failed_summary.can_regenerate)
                self.assertIn("生成失败", failed_summary.detail)
                self.assertIn("磁盘已满", failed_summary.detail)
                self.assertIn("测试报告已生成", failed_summary.detail)
                self.assertNotIn("不适用于本阶段", failed_summary.detail)

    def test_historical_partial_not_applicable_still_displays_not_applicable(self):
        summary = summarize_archival(self._build_outcome(
            "driver_mapping", "inputs/driver_mapping.json",
            ArchivedArtifact.not_applicable(ArtifactKind.CSV),
            ArchivedArtifact.not_applicable(ArtifactKind.REPORT),
        ))
        self.assertEqual(summary.tone, TONE_SUCCESS)
        self.assertIn("CSV 数据不适用", summary.detail)
        self.assertIn("测试报告不适用", summary.detail)


if __name__ == "__main__":
    unittest.main()
