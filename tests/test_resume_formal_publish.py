"""S4.2 正式结果发布、唯一权威 CSV/报告归档与幂等修复组合测试。

覆盖计划 S4.2 组合与契约判据：
- 复用同一 ``application.resume.formal_result_builder`` 模块与共享 golden 常量，
  不复制序列化、不另建正文构造器；
- 三类阶段正式 JSON 只在 ``test_results/<stage>/<measurement_id>.json``，manifest
  登记引用指针文档；CSV/报告只在 ``runs/<run_id>/artifacts/<stage>.csv`` 与
  ``<stage>_report.html``（及同目录图表 PNG），经 ``ResultArchivalService`` /
  ``ArchiveArtifactGenerator`` 生成并按 ``(source_result, kind)`` 登记 manifest；
- 生成器经引用解析正文并核对 SHA-256/大小；指针篡改、正文缺失均显式失败；
- ``PARTIAL`` 运行中已完成阶段产物为 ``completed``；``MEASURING`` / 源轮次异常 /
  ``unresolved`` / 墓碑任务不进入成功发布；历史 ``not_applicable`` 不改判；
- ``repair_artifacts`` 冻结按阶段遍历语义、签名不变、``ArtifactRepairOutcome``
  顶层摘要与 ``stages[]`` 契约、无续测库旧运行不建库修复、CLI 兼容。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import fields
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import launcher
from application.archival_service import (
    ArchivalRequestError,
    ResultArchivalService,
)
from application.dto.archival import (
    ArchivalOutcome,
    ArchivalRequest,
    ArchivalStatus,
    ArchivalTestStatus,
    ArchivedArtifact,
    ArtifactRepairFailure,
    ArtifactRepairOutcome,
    StageArtifactRepairOutcome,
)
from application.dto.measurement_results import (
    measurement_result_from_document,
)
from application.dto.resume import DeliveryTransitionRequest
from application.ports.gui_data_service import RunHistoryServicePort
from application.ports.result_artifacts import (
    ArtifactGenerationError,
    ArtifactGenerationRequest,
)
from application.ports.stage_result_repository import MeasurementStage
from application.ports.resume_store import ResumeStoreError
from application.resume import formal_result_builder, formal_publish_intent
from application.resume.formal_publish import (
    StageFormalPublishService,
    plan_formal_result,
    publish_formal_stage,
    publish_resume_stage_delivery,
    repair_formal_stage,
)
from application.resume.formal_result_builder import (
    build_formal_result,
    result_path_for,
)
from application.run_history_service import RunHistoryService
from application.run_stages import RunStageRecorder, read_stage_result_reference
from domain.resume.models import (
    DeliveryFacts,
    TaskDeliveryStatus,
)
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    CABLE_LOSS_INPUT_PATH,
    DEFAULT_STAGE_NAMES,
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
from infrastructure.persistence.artifact_generator import (
    ArchiveArtifactGenerator,
    CsvArtifactGenerator,
    ReportArtifactGenerator,
)
from infrastructure.persistence.run_history_repository import FileRunHistoryRepository
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from infrastructure.persistence.stage_artifact_repository import FileStageArtifactRepository
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from tests import test_resume_formal_result_builder as golden


POINTER_PATHS = {
    STAGE_CABLE_LOSS: CABLE_LOSS_INPUT_PATH,
    STAGE_DRIVER_MAPPING: DRIVER_MAPPING_INPUT_PATH,
    STAGE_AMPLIFIER: AMPLIFIER_RESULT_PATH,
}
PRECOMPUTED_COLS = tuple(
    name
    for name in (
        "measurement_id",
        "result_path",
        "staging_path",
        "planned_sha256",
        "size_bytes",
        "source_rounds",
        "source_rounds_digest",
        "points_digest",
    )
)


def _fast_plots(_result, _out_dir):
    return {}, ()


def _toy_plots(_result, out_dir: Path):
    out_dir.mkdir(parents=True, exist_ok=True)
    png = out_dir / "toy_gain.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
    return {"gain": png}, ()


def _raw_reason(db_path: Path, sid: str):
    with closing(sqlite3.connect(str(db_path))) as raw:
        row = raw.execute(
            "SELECT delivery_reason FROM stage_tasks WHERE stage_task_id=?", (sid,)
        ).fetchone()
    return row[0] if row else None


def _make_task_failed_artifact(
    runs: RunRepository, run_id: str, source_result: str, kind: ArtifactKind, reason: str
) -> None:
    def mutate(manifest):
        rec = ArtifactRecord(
            kind=kind,
            status=ArtifactStatus.FAILED,
            source_result=source_result,
            error=reason,
        )
        return manifest.with_artifact(rec)

    runs.mutate_manifest(run_id, mutate, operation="test-inject-failed")


def _set_artifact_records(runs: RunRepository, run_id: str, records) -> None:
    def mutate(manifest):
        updated = manifest
        for rec in records:
            if updated.find_artifact(rec.kind, source_result=rec.source_result) is not None:
                updated = updated.with_artifact(rec)
            else:
                updated = updated.with_artifact(rec)
        return updated

    runs.mutate_manifest(run_id, mutate, operation="test-set-artifacts")


def _create_measuring_cable_task(
    store: SqliteResumeStore,
    run_id: str,
    *,
    stage: str = STAGE_CABLE_LOSS,
) -> str:
    """构造已提交全部网格点但仍为 ``MEASURING`` 的任务（扫描尚未闭环完成）。"""
    from application.dto.resume import (
        CreateResumeTaskRequest,
        FrozenDocument,
        FrozenDocumentKind,
    )
    from domain.resume.models import (
        CommittedPoint,
        CompletionMarkers,
        LogicalPointIdentity,
        PlannedMeasurementGrid,
        ScanRound,
        ScanRoundStatus,
        StageTaskIdentity,
    )

    sid = f"{run_id}:{stage}"
    grid = PlannedMeasurementGrid(
        stage_task_id=sid,
        stage=stage,
        frequencies=(1.0, 2.0),
        paths=("path1", "path2") if stage == STAGE_CABLE_LOSS else (),
        power_points_dbm=(-15.0, -10.0) if stage == STAGE_AMPLIFIER else (),
    )
    store.create_task(
        CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(run_id, stage),
            grid=grid,
            created_at=golden.CREATED_AT,
            frozen_documents=(
                FrozenDocument(
                    stage_task_id=sid,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version="stage-config/1.0",
                    body=(
                        b'{"run_config": {"test_plan": {"compression_point": {"type": "1dB"}}}}'
                        if stage == STAGE_AMPLIFIER
                        else b'{"run_config": {"driver_enabled": true}}'
                    ),
                ),
            ),
        )
    )
    rows = []
    if stage == STAGE_CABLE_LOSS:
        for freq in (1.0, 2.0):
            for path, loss in (("path1", 1.0 + freq), ("path2", 3.0 + freq)):
                rows.append(
                    CommittedPoint(
                        point=LogicalPointIdentity(
                            stage_task_id=sid,
                            measurement_type="cable_loss",
                            scan_round=1,
                            frequency_ghz=freq,
                            path=path,
                        ),
                        values={"loss_db": loss, "raw_dbm": -loss},
                        valid=True,
                        complete=True,
                    )
                )
    else:
        for freq in (1.0, 2.0):
            for power in (-15.0, -10.0):
                rows.append(
                    CommittedPoint(
                        point=LogicalPointIdentity(
                            stage_task_id=sid,
                            measurement_type="amplifier",
                            scan_round=1,
                            frequency_ghz=freq,
                            power_dbm=power,
                            kind="target",
                        ),
                        values={
                            "target_input_power_dbm": power,
                            "input_power_dut_dbm": power,
                            "sg_power_dbm": power,
                            "output_power_dut_dbm": power + 20.0,
                            "gain_db": 20.0,
                            "dc_power_w": 1.5,
                            "efficiency_percent": 30.0,
                            "voltages": {"V2": 5.0},
                            "currents": {"I1": 0.3},
                        },
                        valid=True,
                        complete=True,
                    )
                )
    for idx, item in enumerate(rows):
        if stage == STAGE_CABLE_LOSS:
            markers = CompletionMarkers(
                stage_task_id=sid,
                scan_round=1,
                completed_path_frequencies=tuple(
                    (p.point.path, p.point.frequency_ghz) for p in rows[: idx + 1]
                ),
            )
        else:
            markers = CompletionMarkers(
                stage_task_id=sid, scan_round=1, completed_frequencies=()
            )
        store.commit_point(
            sid,
            item,
            markers=markers,
            scan_round=ScanRound(
                stage_task_id=sid,
                scan_round=1,
                status=ScanRoundStatus.IN_PROGRESS,
                started_at=golden.CREATED_AT,
            ),
        )
    return sid


class _Container:
    """同一运行容器内多阶段任务共置 SQLite + 真实 ``RunRepository`` / 阶段仓储。"""

    def __init__(self, root: Path, *, plots=_fast_plots) -> None:
        self.root = Path(root)
        self.paths = PathService(self.root)
        self.stage_repo = FileStageResultRepository(paths=self.paths)
        self.runs = RunRepository(root=self.root / "runs")
        self.run_id = golden.RUN_ID
        self.layout, _ = self.runs.create_run(
            {"run_id": self.run_id},
            run_id=self.run_id,
            now=datetime(2026, 12, 27, 1, 2, 3, tzinfo=timezone.utc),
        )
        self.db_path = self.layout.resume_store_path
        self.store = SqliteResumeStore(
            self.db_path, create_schema=True, journal_mode="WAL"
        )
        self.recorder = RunStageRecorder(
            self.runs, self.run_id, stage_results=self.stage_repo
        )
        self.generator = ArchiveArtifactGenerator(
            self.runs, report_plot_renderer=plots
        )
        self.archival = ResultArchivalService(
            runs=self.runs,
            generator=self.generator,
            resume_store_factory=self.open_store,
        )
        self.ledger: list[dict] = []
        self.service = StageFormalPublishService(
            runs=self.runs,
            archival=self.archival,
            stage_results=self.stage_repo,
            store=self.store,
            ledger_sink=self.ledger.append,
        )

    def open_store(self, run_id: str):
        return SqliteResumeStore(
            self.runs.layout(run_id).resume_store_path,
            create_schema=False,
            journal_mode="WAL",
        )

    def build_golden(self, stage: str) -> str:
        # 把 S4.1 冻结金样任务的精确输入写入当前容器的真实 SQLite 库。
        with patch.object(golden, "SqliteResumeStore", return_value=self.store):
            _s, sid = golden.build_golden_store(self.root, stage)
        self.assert_golden_stage_row(sid)
        return sid

    def assert_golden_stage_row(self, sid: str) -> None:
        row = self.store.read_formal_publish_snapshot(sid)["task"]
        assert row["stage_task_id"] == sid

    def reopen_store(self):
        return SqliteResumeStore(
            self.db_path, create_schema=False, journal_mode="WAL"
        )

    def stage_dir_files(self, stage: str) -> list[Path]:
        directory = self.root / "test_results" / stage
        if not directory.is_dir():
            return []
        return sorted(p for p in directory.iterdir() if p.is_file())

    def artifacts_files(self) -> dict[str, bytes]:
        artifacts_dir = self.layout.run_directory / "artifacts"
        if not artifacts_dir.is_dir():
            return {}
        return {
            p.relative_to(self.layout.run_directory).as_posix(): p.read_bytes()
            for p in sorted(artifacts_dir.rglob("*"))
            if p.is_file()
        }


class GoldenCrossCheckTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.c = _Container(Path(self._tmp.name))

    def test_cross_calls_same_s41_builder_module_and_golden_bytes(self):
        self.assertIs(
            formal_result_builder,
            __import__("application.resume", fromlist=["formal_result_builder"]).formal_result_builder,
        )
        self.assertIsNotNone(formal_publish_intent.publish_formal_result)
        for stage, spec in golden.GOLDEN_CASES.items():
            with self.subTest(stage=stage):
                sid = self.c.build_golden(stage)
                with patch(
                    "application.resume.formal_result_builder.build_formal_result",
                    wraps=build_formal_result,
                ) as spy:
                    plan_a = plan_formal_result(self.c.store, sid)
                    self.assertGreaterEqual(spy.call_count, 1)
                plan_b = plan_formal_result(self.c.store, sid)
                self.assertEqual(plan_a.body, plan_b.body)
                expected_body = spec["body_text"].encode("utf-8")
                self.assertEqual(plan_a.body, expected_body)
                self.assertEqual(plan_a.measurement_id, spec["measurement_id"])
                self.assertEqual(plan_a.planned_sha256, spec["planned_sha256"])
                self.assertEqual(plan_a.size_bytes, spec["size_bytes"])
                self.assertEqual(plan_a.source_rounds, spec["source_rounds"])
                self.assertEqual(
                    plan_a.source_rounds_digest, spec["source_rounds_digest"]
                )
                self.assertEqual(plan_a.points_digest, spec["points_digest"])
                self.assertEqual(plan_a.size_bytes, len(expected_body))
                self.assertEqual(
                    hashlib.sha256(plan_a.body).hexdigest(), plan_a.planned_sha256
                )

                task = self.c.store.read_formal_publish_snapshot(sid)["task"]
                doc = plan_a.document
                self.assertEqual(doc["run_id"], golden.RUN_ID)
                self.assertEqual(doc["created_at"], task["created_at"])
                self.assertEqual(doc["status"], "completed")
                self.assertEqual(doc["measurement_type"], task["measurement_type"])
                self.assertEqual(
                    doc["schema_version"], task["formal_result_schema_version"]
                )
                self.assertEqual(doc["measurement_id"], plan_a.measurement_id)
                self.assertNotIn(str(self.c.root), plan_a.body.decode("utf-8"))
                dto = measurement_result_from_document(doc)
                self.assertEqual(dto.run_id, golden.RUN_ID)
                self.assertEqual(dto.measurement_id, plan_a.measurement_id)
                self.assertEqual(dto.created_at, golden.CREATED_AT)
                self.assertTrue(dto.report_rows())

    def test_three_stage_formal_json_pointer_and_artifacts_only_in_authoritative_dirs(self):
        sids = {
            stage: self.c.build_golden(stage) for stage in DEFAULT_STAGE_NAMES
        }
        for stage in DEFAULT_STAGE_NAMES:
            out = self.c.service.publish_and_archive(sids[stage])
            self.assertTrue(out.success, out.reason)
            self.assertEqual(out.delivery_status, TaskDeliveryStatus.DELIVERED.value)
            self.assertEqual(
                out.measurement_id, golden.GOLDEN_CASES[stage]["measurement_id"]
            )

        run_dir = self.c.layout.run_directory
        manifest = self.c.runs.load_manifest(self.c.run_id)
        self.assertFalse(
            any(rec.status.value == "repairing" for rec in manifest.artifacts)
        )
        for stage in DEFAULT_STAGE_NAMES:
            spec = golden.GOLDEN_CASES[stage]
            expected_rel = f"test_results/{stage}/{spec['measurement_id']}.json"
            expected_file = self.c.root / expected_rel
            self.assertTrue(expected_file.is_file())
            self.assertEqual(expected_file.read_bytes(), spec["body_text"].encode("utf-8"))

            # 阶段目录无 sidecar CSV/报告；list_results 与 load 都能读到唯一结果。
            files = self.c.stage_dir_files(stage)
            self.assertEqual([p.name for p in files], [f"{spec['measurement_id']}.json"])
            listed = self.c.stage_repo.list_results(stage)
            self.assertEqual([r.measurement_id for r in listed], [spec["measurement_id"]])
            loaded = self.c.stage_repo.load(stage, expected_file)
            self.assertEqual(loaded.result.measurement_id, spec["measurement_id"])
            self.assertEqual(loaded.result.run_id, golden.RUN_ID)
            self.assertEqual(loaded.raw_bytes, expected_file.read_bytes())

            # manifest 正式结果引用为指针文档，指针内 sha/size 指向阶段目录权威正文。
            pointer_rel = POINTER_PATHS[stage]
            self.assertEqual(manifest.stage(stage).result, pointer_rel)
            pointer_doc = self.c.runs.read_run_json(self.c.run_id, pointer_rel)
            ref = read_stage_result_reference(pointer_doc)
            self.assertIsNotNone(ref)
            self.assertEqual(ref.measurement_id, spec["measurement_id"])
            self.assertEqual(ref.sha256, spec["planned_sha256"])
            self.assertEqual(ref.size_bytes, spec["size_bytes"])
            self.assertEqual(Path(ref.path).resolve(), expected_file.resolve())

            # CSV/报告只落 runs/<run_id>/artifacts/ 并按 (source_result, kind) 登记。
            csv_rel = f"artifacts/{stage}.csv"
            report_rel = f"artifacts/{stage}_report.html"
            self.assertTrue((run_dir / csv_rel).is_file())
            self.assertTrue((run_dir / report_rel).is_file())
            for kind, rel in (
                (ArtifactKind.CSV, csv_rel),
                (ArtifactKind.REPORT, report_rel),
            ):
                rec = manifest.find_artifact(kind, source_result=pointer_rel)
                self.assertIsNotNone(rec)
                self.assertIs(rec.status, ArtifactStatus.COMPLETED)
                self.assertEqual(rec.path, rel)
                self.assertEqual(
                    rec.sha256, hashlib.sha256((run_dir / rel).read_bytes()).hexdigest()
                )
                self.assertEqual(rec.size_bytes, len((run_dir / rel).read_bytes()))
                self.assertIsNone(rec.error)
                self.c.runs.verify_artifact(self.c.run_id, rec)
            html = (run_dir / report_rel).read_text(encoding="utf-8")
            self.assertIn(f'href="{stage}.csv"', html)

            # 状态与 intent 只经 store 更新且每个阶段恰好 1 条 registered intent。
            self.assertEqual(
                self.c.store.read_summary(sids[stage]).delivery_status,
                TaskDeliveryStatus.DELIVERED,
            )
            intents = self.c.store.read_publish_intents(sids[stage])
            self.assertEqual(len(intents), 1)
            self.assertEqual(intents[0]["status"], "registered")
            self.assertEqual(intents[0]["planned_sha256"], spec["planned_sha256"])

        # 运行目录 artifacts/ 下只有三类 CSV/报告，无第二份正文或隐藏暂存残留。
        art_files = set(self.c.artifacts_files())
        expected_art = {
            rel
            for stage in DEFAULT_STAGE_NAMES
            for rel in (f"artifacts/{stage}.csv", f"artifacts/{stage}_report.html")
        }
        self.assertEqual(art_files, expected_art)
        for stage in DEFAULT_STAGE_NAMES:
            staging_dir = self.c.root / "test_results" / stage / ".resume_staging"
            leftovers = list(staging_dir.glob("*")) if staging_dir.is_dir() else []
            self.assertEqual(leftovers, [])

    def test_amplifier_report_links_real_plots_and_real_sibling_csv(self):
        c = _Container(Path(self._tmp.name) / "plots", plots=_toy_plots)
        sid = c.build_golden(STAGE_AMPLIFIER)
        out = c.service.publish_and_archive(sid)
        self.assertTrue(out.success, out.reason)
        artifacts = c.layout.run_directory / "artifacts"
        pngs = list(artifacts.glob("*.png"))
        self.assertTrue(pngs)
        html = (artifacts / "amplifier_report.html").read_text(encoding="utf-8")
        self.assertIn('href="amplifier.csv"', html)
        for png in pngs:
            self.assertIn(png.name, html)

    def test_generator_resolves_pointer_and_rejects_sha_or_size_mismatch(self):
        sid = self.c.build_golden(STAGE_CABLE_LOSS)
        out = self.c.service.publish_and_archive(sid)
        self.assertTrue(out.success)
        pointer_abs = self.c.layout.run_directory / CABLE_LOSS_INPUT_PATH
        original_pointer = pointer_abs.read_text(encoding="utf-8")

        # 1) 指针正文指向的 sha256 与目标正文不符 → 生成器拒绝（即使指针已登记到 manifest）。
        tampered = json.loads(original_pointer)
        tampered["sha256"] = "0" * 64
        pointer_abs.write_text(json.dumps(tampered), encoding="utf-8")
        self.c.runs.register_file(
            self.c.run_id, CABLE_LOSS_INPUT_PATH, stage=STAGE_CABLE_LOSS
        )
        for generator, kind, rel in (
            (CsvArtifactGenerator(self.c.runs), ArtifactKind.CSV, "artifacts/cable_loss.csv"),
            (
                ReportArtifactGenerator(self.c.runs, plot_renderer=_fast_plots),
                ArtifactKind.REPORT,
                "artifacts/cable_loss_report.html",
            ),
        ):
            with self.assertRaises(ArtifactGenerationError):
                generator.generate(
                    ArtifactGenerationRequest(
                        run_id=self.c.run_id,
                        stage=STAGE_CABLE_LOSS,
                        kind=kind,
                        source_result=CABLE_LOSS_INPUT_PATH,
                        target_path=rel,
                    )
                )

        # 2) size_bytes 不符同样拒绝。
        tampered["sha256"] = json.loads(original_pointer)["sha256"]
        tampered["size_bytes"] = int(tampered["size_bytes"]) + 1
        pointer_abs.write_text(json.dumps(tampered), encoding="utf-8")
        self.c.runs.register_file(
            self.c.run_id, CABLE_LOSS_INPUT_PATH, stage=STAGE_CABLE_LOSS
        )
        with self.assertRaises(ArtifactGenerationError):
            CsvArtifactGenerator(self.c.runs).generate(
                ArtifactGenerationRequest(
                    run_id=self.c.run_id,
                    stage=STAGE_CABLE_LOSS,
                    kind=ArtifactKind.CSV,
                    source_result=CABLE_LOSS_INPUT_PATH,
                    target_path="artifacts/cable_loss.csv",
                )
            )

        # 3) 直接篡改指针文件（manifest FileReference sha 失配）同样拒绝。
        pointer_abs.write_text(original_pointer + " ", encoding="utf-8")
        with self.assertRaises(ArtifactGenerationError):
            CsvArtifactGenerator(self.c.runs).generate(
                ArtifactGenerationRequest(
                    run_id=self.c.run_id,
                    stage=STAGE_CABLE_LOSS,
                    kind=ArtifactKind.CSV,
                    source_result=CABLE_LOSS_INPUT_PATH,
                    target_path="artifacts/cable_loss.csv",
                )
            )


class ApplicabilityAndSourceRoundTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_partial_run_completed_stage_delivers_and_isolates_siblings(self):
        # cable_loss 完成交付时，同运行 amplifier 在 SQLite 与 manifest 均仍为未完成（MEASURING/RUNNING）。
        c2 = _Container(self.base / "partial2")
        amp_meas_sid = _create_measuring_cable_task(
            c2.store, c2.run_id, stage=STAGE_AMPLIFIER
        )
        c2.recorder.start(STAGE_AMPLIFIER)
        cable_sid = c2.build_golden(STAGE_CABLE_LOSS)
        before_amp_files = c2.stage_dir_files(STAGE_AMPLIFIER)
        out = c2.service.publish_and_archive(cable_sid)
        self.assertTrue(out.success, out.reason)
        self.assertIsNotNone(out.archival_outcome)
        self.assertEqual(out.archival_outcome.test_status, ArchivalTestStatus.PARTIAL)
        self.assertIs(out.archival_outcome.csv.status, ArtifactStatus.COMPLETED)
        self.assertIs(out.archival_outcome.report.status, ArtifactStatus.COMPLETED)
        self.assertIs(out.archival_outcome.archive_status, ArchivalStatus.COMPLETED)

        manifest = c2.runs.load_manifest(c2.run_id)
        self.assertNotEqual(manifest.status, RunStatus.COMPLETED)
        self.assertEqual(manifest.stage(STAGE_CABLE_LOSS).status, StageStatus.COMPLETED)
        self.assertNotEqual(manifest.stage(STAGE_AMPLIFIER).status, StageStatus.COMPLETED)
        self.assertEqual(
            {r.source_result for r in manifest.artifacts},
            {CABLE_LOSS_INPUT_PATH},
        )
        self.assertEqual(c2.stage_dir_files(STAGE_AMPLIFIER), before_amp_files)
        self.assertEqual(
            c2.store.read_summary(amp_meas_sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )
        self.assertEqual(c2.store.read_publish_intents(amp_meas_sid), ())
        # 重新打开库后 delivery_states 与 stage_tasks 一致。
        reopened = c2.reopen_store()
        self.assertEqual(
            reopened.read_summary(cable_sid).delivery_status,
            TaskDeliveryStatus.DELIVERED,
        )

    def test_measuring_task_with_all_points_produces_nothing(self):
        c = _Container(self.base / "measuring")
        sid = _create_measuring_cable_task(c.store, c.run_id)
        self.assertEqual(
            c.store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
        )
        out = c.service.publish_and_archive(sid)
        self.assertFalse(out.success)
        self.assertEqual(out.delivery_status, TaskDeliveryStatus.MEASURING.value)
        self.assertEqual(out.reason_code, "stage_not_publishable")
        self.assertEqual(c.store.read_publish_intents(sid), ())
        self.assertEqual(c.stage_dir_files(STAGE_CABLE_LOSS), [])
        self.assertEqual(c.artifacts_files(), {})
        self.assertIsNone(c.runs.load_manifest(c.run_id).stage(STAGE_CABLE_LOSS).result)
        # repair 同样拒绝 MEASURING。
        rep = c.service.repair(sid)
        self.assertFalse(rep.success)
        self.assertEqual(rep.delivery_status, TaskDeliveryStatus.MEASURING.value)

    def test_source_round_missing_conflict_protected_and_post_builder_conflict(self):
        cases = ("missing", "conflict", "protected", "post_builder")
        for mode in cases:
            with self.subTest(mode=mode):
                sub = self.base / mode
                c = _Container(sub)
                sid = c.build_golden(STAGE_CABLE_LOSS)
                sibling_sid = c.build_golden(STAGE_AMPLIFIER)
                sib_before = (
                    c.store.read_summary(sibling_sid).delivery_status,
                    tuple(c.store.read_publish_intents(sibling_sid)),
                )
                precomputed_before = None
                with closing(
                    sqlite3.connect(str(c.db_path), isolation_level=None)
                ) as raw:
                    if mode == "missing":
                        raw.execute(
                            "UPDATE points SET complete = 0 WHERE stage_task_id=? AND scan_round=2 AND path='path2'",
                            (sid,),
                        )
                    elif mode == "conflict":
                        raw.execute(
                            "INSERT INTO scan_rounds (stage_task_id, scan_round, status, started_at, ended_at, protection_triggered) "
                            f"VALUES (?, 99, 'completed', '{golden.CREATED_AT}', '{golden.CREATED_AT}', 0)",
                            (sid,),
                        )
                    elif mode == "protected":
                        raw.execute(
                            "UPDATE scan_rounds SET status='protection_aborted', protection_triggered=1 WHERE stage_task_id=? AND scan_round=2",
                            (sid,),
                        )
                if mode == "post_builder":
                    plan = build_formal_result(c.store.read_formal_publish_snapshot(sid))
                    forged = {
                        "cable_losses": {
                            k: {cable: 99.0 for cable in v}
                            for k, v in dict(plan.document["cable_losses"]).items()
                        }
                    }
                    from application.resume.formal_publish_intent import prepare_publish_intent

                    pre_intent, _ = prepare_publish_intent(c.store, sid, forged)
                    self.assertEqual(pre_intent["status"], "unresolved")
                    precomputed_before = {
                        col: pre_intent[col] for col in PRECOMPUTED_COLS
                    }
                    for col, val in precomputed_before.items():
                        self.assertIsNotNone(val, col)

                before_files = c.stage_dir_files(STAGE_CABLE_LOSS)
                out = c.service.publish_and_archive(sid)
                self.assertFalse(out.success)
                self.assertEqual(
                    out.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH.value
                )
                self.assertEqual(c.stage_dir_files(STAGE_CABLE_LOSS), before_files)
                self.assertEqual(c.artifacts_files(), {})
                self.assertIsNone(
                    c.runs.load_manifest(c.run_id).stage(STAGE_CABLE_LOSS).result
                )
                self.assertTrue(c.ledger, f"{mode} 必须有主台账记录")

                intents = c.store.read_publish_intents(sid)
                unresolved = [r for r in intents if r["status"] == "unresolved"]
                self.assertTrue(unresolved)
                self.assertTrue(unresolved[0]["reason"].strip())
                if mode in ("missing", "conflict", "protected"):
                    # builder 预计算未完成：八列全 NULL，不伪造 measurement_id/摘要。
                    for col in PRECOMPUTED_COLS:
                        self.assertIsNone(unresolved[0][col], col)
                    self.assertIsNone(out.measurement_id)
                else:
                    for col in PRECOMPUTED_COLS:
                        self.assertEqual(unresolved[0][col], precomputed_before[col], col)

                # 重启（新 store 实例）后 unresolved 与 reason 保持，不回退、不二次发布成功。
                reopened = c.reopen_store()
                rows_after = reopened.read_publish_intents(sid)
                u_after = [r for r in rows_after if r["status"] == "unresolved"]
                self.assertTrue(u_after)
                self.assertEqual(u_after[0]["reason"], unresolved[0]["reason"])
                svc2 = StageFormalPublishService(
                    runs=c.runs,
                    archival=c.archival,
                    stage_results=c.stage_repo,
                    store=reopened,
                )
                again = svc2.publish_and_archive(sid)
                self.assertFalse(again.success)
                self.assertEqual(
                    reopened.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                )
                self.assertTrue(
                    all(r["status"] == "unresolved" for r in reopened.read_publish_intents(sid))
                )
                self.assertEqual(
                    (
                        reopened.read_summary(sibling_sid).delivery_status,
                        tuple(reopened.read_publish_intents(sibling_sid)),
                    ),
                    sib_before,
                )

    def test_historical_not_applicable_artifacts_never_rejudged(self):
        c = _Container(self.base / "legacy_na")
        # 旧运行：无续测库；直接写一个 line loss 正式结果进 manifest。
        c.db_path.unlink()
        rec = RunStageRecorder(c.runs, c.run_id)
        payload = {
            "measurement_type": "cable_loss",
            "status": "completed",
            "run_id": c.run_id,
            "measurement_id": "20261227T010203Z_legacy",
            "created_at": golden.CREATED_AT,
            "schema_version": "1.0",
            "cable_losses": {"1.0": {"cable1": 0.5, "cable2": 0.5, "cable3": 0.0, "cable4": 0.0}},
        }
        rec.start(STAGE_CABLE_LOSS)
        rec.complete(STAGE_CABLE_LOSS, payload, result_path=CABLE_LOSS_INPUT_PATH)
        na_csv = ArtifactRecord(
            kind=ArtifactKind.CSV,
            status=ArtifactStatus.NOT_APPLICABLE,
            source_result=CABLE_LOSS_INPUT_PATH,
            created_at="2026-01-01T00:00:00Z",
        )
        na_rep = ArtifactRecord(
            kind=ArtifactKind.REPORT,
            status=ArtifactStatus.NOT_APPLICABLE,
            source_result=CABLE_LOSS_INPUT_PATH,
            created_at="2026-01-01T00:00:00Z",
        )
        _set_artifact_records(c.runs, c.run_id, (na_csv, na_rep))
        before = [
            m for m in c.runs.load_manifest(c.run_id).artifacts
        ]
        out = c.archival.repair_artifacts(c.run_id)
        self.assertEqual(set(out.skipped), {ArtifactKind.CSV, ArtifactKind.REPORT})
        after = list(c.runs.load_manifest(c.run_id).artifacts)
        self.assertEqual(before, after)
        self.assertFalse(c.db_path.exists(), "旧运行 repair 不得创建 SQLite 库")

        # PARTIAL 历史全 NA 的 ArchivalOutcome 兼容可读；COMPLETED 全 NA 拒绝。
        legacy_outcome = ArchivalOutcome(
            run_id=c.run_id,
            stage=STAGE_CABLE_LOSS,
            test_status=ArchivalTestStatus.PARTIAL,
            formal_result_path=CABLE_LOSS_INPUT_PATH,
            artifacts=(
                ArchivedArtifact.not_applicable(ArtifactKind.CSV),
                ArchivedArtifact.not_applicable(ArtifactKind.REPORT),
            ),
        )
        self.assertIs(legacy_outcome.archive_status, ArchivalStatus.COMPLETED)
        with self.assertRaises(ValueError):
            ArchivalOutcome(
                run_id=c.run_id,
                stage=STAGE_CABLE_LOSS,
                test_status=ArchivalTestStatus.COMPLETED,
                formal_result_path=CABLE_LOSS_INPUT_PATH,
                artifacts=(
                    ArchivedArtifact.not_applicable(ArtifactKind.CSV),
                    ArchivedArtifact.not_applicable(ArtifactKind.REPORT),
                ),
            )


class IdempotencyAndRetryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.c = _Container(Path(self._tmp.name))

    def _spy_transitions(self, store):
        calls: list[tuple[str, str, str, object]] = []
        original = store.transition_delivery_status

        def wrapped(request, *args, **kwargs):
            decision = original(request, *args, **kwargs)
            if getattr(decision, "allowed", False):
                calls.append(
                    (
                        request.stage_task_id,
                        request.expected_current.value
                        if hasattr(request.expected_current, "value")
                        else str(request.expected_current),
                        request.target.value
                        if hasattr(request.target, "value")
                        else str(request.target),
                        request,
                    )
                )
            return decision

        return patch.object(store, "transition_delivery_status", side_effect=wrapped), calls

    def test_repeated_publish_and_archive_is_idempotent_and_writes_nothing(self):
        sid = self.c.build_golden(STAGE_AMPLIFIER)
        first = self.c.service.publish_and_archive(sid)
        self.assertTrue(first.success)
        run_dir = self.c.layout.run_directory
        manifest_path = self.c.layout.manifest_path
        files_before = {
            p.relative_to(self.c.root).as_posix(): (
                hashlib.sha256(p.read_bytes()).hexdigest(),
                p.stat().st_mtime_ns,
            )
            for p in self.c.root.rglob("*")
            if p.is_file() and self.c.db_path.parent not in p.parents
        }
        manifest_sha_before = hashlib.sha256(manifest_path.read_bytes()).hexdigest()

        patcher, calls = self._spy_transitions(self.c.store)
        with patcher:
            for _ in range(2):
                again = self.c.service.publish_and_archive(sid)
                self.assertTrue(again.success)
                self.assertEqual(again.delivery_status, TaskDeliveryStatus.DELIVERED.value)
            arch_again = self.c.archival.archive(ArchivalRequest(self.c.run_id, STAGE_AMPLIFIER), retry_failed=True)
        self.assertIs(arch_again.csv.status, ArtifactStatus.COMPLETED)
        self.assertIs(arch_again.report.status, ArtifactStatus.COMPLETED)
        self.assertEqual(calls, [], "DELIVERED 后重复发布/归档不得再写任何 TaskDeliveryStatus")

        manifest_sha_after = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        self.assertEqual(manifest_sha_before, manifest_sha_after)
        files_after = {
            p.relative_to(self.c.root).as_posix(): (
                hashlib.sha256(p.read_bytes()).hexdigest(),
                p.stat().st_mtime_ns,
            )
            for p in self.c.root.rglob("*")
            if p.is_file() and self.c.db_path.parent not in p.parents
        }
        del run_dir
        self.assertEqual(files_before, files_after, "重复调用不得改写或新增任何文件")

    def test_failure_retry_matrix_via_transition_spy(self):
        calls_log: list[tuple[str, str]] = []
        original_transition = self.c.store.transition_delivery_status

        def spy_transition(request, *args, **kwargs):
            decision = original_transition(request, *args, **kwargs)
            if getattr(decision, "allowed", False):
                frm = (
                    request.expected_current.value
                    if hasattr(request.expected_current, "value")
                    else str(request.expected_current)
                )
                to = (
                    request.target.value
                    if hasattr(request.target, "value")
                    else str(request.target)
                )
                if request.stage_task_id == self.sid_target:
                    calls_log.append((frm, to))
            return decision

        self.sid_target = self.c.build_golden(STAGE_AMPLIFIER)
        patcher = patch.object(
            self.c.store, "transition_delivery_status", side_effect=spy_transition
        )
        fail_csv = {"enabled": True, "calls": 0}
        original_class_transition = SqliteResumeStore.transition_delivery_status
        calls_all: list[tuple[str, str, str]] = []

        def class_spy(store_self, request, *args, **kwargs):
            decision = original_class_transition(store_self, request, *args, **kwargs)
            if getattr(decision, "allowed", False) and request.stage_task_id == self.sid_target:
                frm = request.expected_current.value
                to = request.target.value
                calls_all.append((frm, to))
            return decision

        # 用类级 spy 覆盖所有打开同一库的 store 实例，同时让 archival 共享同一个 store。
        self.c.archival._store = self.c.store
        patcher = patch.object(
            SqliteResumeStore, "transition_delivery_status", new=class_spy
        )
        fail_csv = {"enabled": True, "calls": 0}
        real_csv_generate = CsvArtifactGenerator.generate

        def flaky_csv(csv_self, request):
            if request.stage == STAGE_AMPLIFIER and fail_csv["enabled"]:
                fail_csv["calls"] += 1
                raise ArtifactGenerationError("注入 CSV 写入失败")
            return real_csv_generate(csv_self, request)

        with patcher, patch.object(
            CsvArtifactGenerator, "generate", new=flaky_csv
        ):
            # 1) 首次发布生成失败：CSV failed（无路径、有原因），REPORT completed，TaskDeliveryStatus DELIVERY_FAILED。
            calls_log.clear()
            first = self.c.service.publish_and_archive(self.sid_target)
            calls_log[:] = list(calls_all)
            self.assertFalse(first.success)
            self.assertEqual(first.delivery_status, TaskDeliveryStatus.DELIVERY_FAILED.value)
            self.assertIn(("PENDING_PUBLISH", "PENDING_DELIVERY"), calls_log)
            self.assertIn(("PENDING_DELIVERY", "DELIVERY_FAILED"), calls_log)
            self.assertNotIn(("PENDING_PUBLISH", "DELIVERED"), calls_log)
            self.assertNotIn(("PENDING_DELIVERY", "DELIVERED"), calls_log)
            manifest = self.c.runs.load_manifest(self.c.run_id)
            csv_rec = manifest.find_artifact(
                ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
            )
            self.assertIs(csv_rec.status, ArtifactStatus.FAILED)
            self.assertIsNone(csv_rec.path)
            self.assertIn("注入 CSV 写入失败", csv_rec.error or "")
            report_rec = manifest.find_artifact(
                ArtifactKind.REPORT, source_result=AMPLIFIER_RESULT_PATH
            )
            self.assertIs(report_rec.status, ArtifactStatus.COMPLETED)
            self.assertEqual(
                self.c.store.read_summary(self.sid_target).delivery_status,
                TaskDeliveryStatus.DELIVERY_FAILED,
            )
            self.assertTrue(_raw_reason(self.c.db_path, self.sid_target))

            # 2) 不 retry_failed 再次调用：保持 failed，不生成 CSV，不离开 DELIVERY_FAILED。
            calls_all.clear()
            second = self.c.service.publish_and_archive(self.sid_target, retry_failed=False)
            calls_log[:] = list(calls_all)
            self.assertFalse(second.success)
            self.assertEqual(second.delivery_status, TaskDeliveryStatus.DELIVERY_FAILED.value)
            self.assertNotIn(("DELIVERY_FAILED", "PENDING_DELIVERY"), calls_log)
            self.assertEqual(fail_csv["calls"], 1)

            # 3) 显式 retry 在离态前失败（生成端口未支持 CSV）→ DELIVERY_FAILED→DELIVERY_FAILED 自环，不离开也不转 REPAIRING。
            no_csv_gen = ResultArchivalService(
                runs=self.c.runs,
                generator=ReportArtifactGenerator(self.c.runs, plot_renderer=_fast_plots),
            )
            svc_no_csv = StageFormalPublishService(
                runs=self.c.runs,
                archival=no_csv_gen,
                stage_results=self.c.stage_repo,
                store=self.c.store,
            )
            calls_all.clear()
            third = svc_no_csv.publish_and_archive(self.sid_target, retry_failed=True)
            calls_log[:] = list(calls_all)
            self.assertFalse(third.success)
            self.assertEqual(third.delivery_status, TaskDeliveryStatus.DELIVERY_FAILED.value)
            self.assertIn(("DELIVERY_FAILED", "DELIVERY_FAILED"), calls_log)
            self.assertNotIn(("DELIVERY_FAILED", "PENDING_DELIVERY"), calls_log)
            for frm, to in calls_log:
                self.assertNotEqual(
                    (frm, to),
                    ("DELIVERY_FAILED", "REPAIRING"),
                    "严禁 DELIVERY_FAILED→REPAIRING",
                )
                self.assertNotEqual(to, TaskDeliveryStatus.REPAIRING.value)
            csv_after_precheck = self.c.runs.load_manifest(
                self.c.run_id
            ).find_artifact(ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH)
            self.assertEqual(csv_after_precheck, csv_rec, "离态前拒绝不得改写 manifest failed 记录")
            self.assertTrue(_raw_reason(self.c.db_path, self.sid_target))

            # 4) 具备能力后 retry 离态但再次生成失败：DELIVERY_FAILED→PENDING_DELIVERY→DELIVERY_FAILED，不进 REPAIRING。
            calls_all.clear()
            fourth = self.c.service.publish_and_archive(self.sid_target, retry_failed=True)
            calls_log[:] = list(calls_all)
            self.assertFalse(fourth.success)
            self.assertEqual(fourth.delivery_status, TaskDeliveryStatus.DELIVERY_FAILED.value)
            self.assertIn(("DELIVERY_FAILED", "PENDING_DELIVERY"), calls_log)
            self.assertIn(("PENDING_DELIVERY", "DELIVERY_FAILED"), calls_log)
            for frm, to in calls_log:
                self.assertNotEqual(to, TaskDeliveryStatus.REPAIRING.value)
            csv_still_failed = self.c.runs.load_manifest(self.c.run_id).find_artifact(
                ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
            )
            self.assertIs(csv_still_failed.status, ArtifactStatus.FAILED)

            # 5) 故障排除后显式 retry：同 (source_result, kind)/路径完成 failed→pending→completed，且仅一次 PENDING_DELIVERY→DELIVERED。
            fail_csv["enabled"] = False
            calls_all.clear()
            fifth = self.c.service.publish_and_archive(self.sid_target, retry_failed=True)
            calls_log[:] = list(calls_all)
            self.assertTrue(fifth.success, fifth.reason)
            self.assertEqual(fifth.delivery_status, TaskDeliveryStatus.DELIVERED.value)
            transitions_for_target = calls_log
            self.assertEqual(
                transitions_for_target.count(("DELIVERY_FAILED", "PENDING_DELIVERY")), 1
            )
            self.assertEqual(
                transitions_for_target.count(("PENDING_DELIVERY", "DELIVERED")), 1
            )
            self.assertIn(("DELIVERY_FAILED", "PENDING_DELIVERY"), transitions_for_target)
            self.assertNotIn(("PENDING_PUBLISH", "DELIVERED"), transitions_for_target)
            self.assertIsNone(_raw_reason(self.c.db_path, self.sid_target))

        manifest_final = self.c.runs.load_manifest(self.c.run_id)
        csv_final = manifest_final.find_artifact(
            ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
        )
        self.assertIs(csv_final.status, ArtifactStatus.COMPLETED)
        self.assertEqual(csv_final.path, "artifacts/amplifier.csv")
        self.assertTrue((self.c.layout.run_directory / csv_final.path).is_file())
        self.assertEqual(csv_final.source_result, AMPLIFIER_RESULT_PATH)
        for rec in manifest_final.artifacts:
            self.assertIn(
                rec.status,
                (ArtifactStatus.PENDING, ArtifactStatus.COMPLETED, ArtifactStatus.FAILED, ArtifactStatus.NOT_APPLICABLE),
            )


class RepairTraversalAndDtoTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_public_signatures_unchanged_and_no_stage_param(self):
        sig_service = inspect.signature(ResultArchivalService.repair_artifacts)
        self.assertEqual(
            list(sig_service.parameters), ["self", "run_id", "retry_failed", "now"]
        )
        self.assertNotIn("stage", sig_service.parameters)
        for owner in (RunHistoryService, RunHistoryServicePort):
            sig = inspect.signature(owner.repair_artifacts)
            self.assertEqual(list(sig.parameters), ["self", "run_id", "retry_failed"])
            self.assertNotIn("stage", sig.parameters)
        sig_cli = inspect.signature(launcher.repair_artifacts)
        self.assertNotIn("stage", sig_cli.parameters)

    def test_legacy_dto_construction_and_multi_stage_summary_rules(self):
        # 旧构造完全兼容（stages=()）。
        legacy = ArtifactRepairOutcome(
            run_id="20261227T010203Z_a1b2",
            repaired=(ArtifactKind.CSV,),
            unchanged=(ArtifactKind.REPORT,),
        )
        self.assertEqual(legacy.stages, ())
        self.assertEqual(legacy.repaired, (ArtifactKind.CSV,))
        self.assertTrue(legacy.changed)

        # ArtifactRepairFailure 字段仅 kind/reason，无 stage。
        self.assertEqual([f.name for f in fields(ArtifactRepairFailure)], ["kind", "reason"])

        s1 = StageArtifactRepairOutcome(
            run_id="20261227T010203Z_a1b2",
            stage=STAGE_CABLE_LOSS,
            failures=(
                ArtifactRepairFailure(ArtifactKind.CSV, "最早失败原因"),
            ),
            unchanged=(ArtifactKind.REPORT,),
        )
        s2 = StageArtifactRepairOutcome(
            run_id="20261227T010203Z_a1b2",
            stage=STAGE_AMPLIFIER,
            repaired=(ArtifactKind.CSV,),
            failures=(
                ArtifactRepairFailure(ArtifactKind.REPORT, "后一阶段报告失败"),
            ),
        )
        merged = ArtifactRepairOutcome.from_stages("20261227T010203Z_a1b2", (s1, s2))
        # 优先级 failure > repaired > unchanged > skipped：CSV 在 s1 失败压过 s2 repaired；REPORT 在 s2 失败压过 s1 unchanged。
        self.assertEqual(merged.failures, (ArtifactRepairFailure(ArtifactKind.CSV, "最早失败原因"), ArtifactRepairFailure(ArtifactKind.REPORT, "后一阶段报告失败")))
        self.assertEqual(merged.repaired, ())
        self.assertEqual(merged.unchanged, ())
        self.assertEqual(merged.skipped, ())

        # 另一个组合验证 repaired > unchanged > skipped 及 kind 固定序 csv→report。
        sa = StageArtifactRepairOutcome(
            run_id="20261227T010203Z_a1b2",
            stage=STAGE_CABLE_LOSS,
            skipped=(ArtifactKind.CSV, ArtifactKind.REPORT),
        )
        sb = StageArtifactRepairOutcome(
            run_id="20261227T010203Z_a1b2",
            stage=STAGE_DRIVER_MAPPING,
            unchanged=(ArtifactKind.CSV,),
        )
        sc = StageArtifactRepairOutcome(
            run_id="20261227T010203Z_a1b2",
            stage=STAGE_AMPLIFIER,
            repaired=(ArtifactKind.CSV, ArtifactKind.REPORT),
        )
        m2 = ArtifactRepairOutcome.from_stages("20261227T010203Z_a1b2", (sa, sb, sc))
        self.assertEqual(m2.repaired, (ArtifactKind.CSV, ArtifactKind.REPORT))
        self.assertEqual(m2.unchanged, ())
        self.assertEqual(m2.skipped, ())

        # 单阶段时顶层四字段与唯一阶段项完全一致；不一致直接拒绝。
        single = ArtifactRepairOutcome.from_stages("20261227T010203Z_a1b2", (s2,))
        self.assertEqual(single.repaired, s2.repaired)
        self.assertEqual(single.failures, s2.failures)
        self.assertEqual(single.skipped, s2.skipped)
        self.assertEqual(single.unchanged, s2.unchanged)
        with self.assertRaises(ValueError):
            ArtifactRepairOutcome(run_id="20261227T010203Z_a1b2", stages=(s2,))

        # 重复 stage、顺序颠倒、run_id 不一致、阶段内 kind 重复均拒绝。
        with self.assertRaises(ValueError):
            ArtifactRepairOutcome.from_stages("20261227T010203Z_a1b2", (s2, s2))
        with self.assertRaises(ValueError):
            ArtifactRepairOutcome.from_stages("20261227T010203Z_a1b2", (s2, s1))
        with self.assertRaises(ValueError):
            ArtifactRepairOutcome.from_stages("20261227T999999Z_other", (s1, s2))
        with self.assertRaises(ValueError):
            StageArtifactRepairOutcome(
                run_id="20261227T010203Z_a1b2",
                stage=STAGE_CABLE_LOSS,
                repaired=(ArtifactKind.CSV, ArtifactKind.CSV),
            )

    def test_three_stage_traversal_partial_and_one_stage_failure_not_blocking(self):
        c = _Container(self.base / "trav")
        # 只让 cable_loss 与 amplifier 完成（driver_mapping 未完成，运行整体为 PARTIAL）。
        for stage in (STAGE_CABLE_LOSS, STAGE_AMPLIFIER):
            sid = c.build_golden(stage)
            out = c.service.publish_and_archive(sid)
            self.assertTrue(out.success, out.reason)
        # 单独构造 cable_loss CSV failed 的场景：先创建只完成 cable_loss 的容器 c_fail。
        c_fail = _Container(self.base / "trav_fail")
        cable_sid = c_fail.build_golden(STAGE_CABLE_LOSS)
        real_gen0 = ArchiveArtifactGenerator.generate

        def fail_cable_csv_only(gen_self, request):
            if request.stage == STAGE_CABLE_LOSS and request.kind is ArtifactKind.CSV:
                raise ArtifactGenerationError("线损 CSV 修复模拟失败")
            return real_gen0(gen_self, request)

        with patch.object(
            ArchiveArtifactGenerator, "generate", new=fail_cable_csv_only
        ):
            fail_out = c_fail.service.publish_and_archive(cable_sid)
        self.assertFalse(fail_out.success)
        self.assertEqual(
            c_fail.store.read_summary(cable_sid).delivery_status,
            TaskDeliveryStatus.DELIVERY_FAILED,
        )
        # 在 c_fail 上再让 amplifier 完成（使用未注入故障的生成器）。
        amp_sid = c_fail.build_golden(STAGE_AMPLIFIER)
        amp_first = c_fail.service.publish_and_archive(amp_sid)
        self.assertTrue(amp_first.success, amp_first.reason)
        c = c_fail

        manifest = c.runs.load_manifest(c.run_id)
        amp_csv_rec = manifest.find_artifact(
            ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
        )
        amp_csv_before = amp_csv_rec
        # S4.1 分类器将 DELIVERED + completed 文件缺失判为 W7（拒绝修复）；
        # 本用例验证的是“部分阶段修复失败不阻断其它阶段修复”，因此 amplifier 先经 S1.1
        # 冻结表 explicit_repair 事实合法进入 REPAIRING（S4.1 W5 授权修复窗口）再删除 CSV。
        moved = c.store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=amp_sid,
                expected_current=TaskDeliveryStatus.DELIVERED,
                target=TaskDeliveryStatus.REPAIRING,
                facts=DeliveryFacts(
                    formal_result_registered=True,
                    completed_artifact_issue=True,
                    explicit_repair=True,
                ),
                delivery_reason="explicit-repair-traversal-test",
            )
        )
        self.assertTrue(moved.allowed, moved)
        amp_csv_abs = c.layout.run_directory / amp_csv_rec.path
        amp_csv_abs.unlink()
        amp_csv_bytes_sha = amp_csv_rec.sha256

        real_gen = ArchiveArtifactGenerator.generate

        def selective_failure(gen_self, request):
            if request.stage == STAGE_CABLE_LOSS and request.kind is ArtifactKind.CSV:
                raise ArtifactGenerationError("线损 CSV 修复模拟失败")
            return real_gen(gen_self, request)

        with patch.object(ArchiveArtifactGenerator, "generate", new=selective_failure):
            outcome = c.archival.repair_artifacts(c.run_id, retry_failed=True)

        self.assertEqual(
            [s.stage for s in outcome.stages],
            [STAGE_CABLE_LOSS, STAGE_AMPLIFIER],
            "按固定顺序 cable_loss→driver_mapping→amplifier 遍历所有可交付完成阶段",
        )
        st_cable, st_amp = outcome.stages
        self.assertTrue(st_cable.has_failures)
        self.assertEqual(st_cable.failures[0].kind, ArtifactKind.CSV)
        self.assertEqual(st_cable.failures[0].reason, "线损 CSV 修复模拟失败")
        self.assertIn(ArtifactKind.REPORT, st_cable.unchanged)
        # amplifier 未受 cable_loss 失败阻断，成功按 manifest 摘要修复 completed 文件。
        self.assertEqual(st_amp.repaired, (ArtifactKind.CSV,))
        self.assertIn(ArtifactKind.REPORT, st_amp.unchanged)
        self.assertTrue(amp_csv_abs.is_file())
        self.assertEqual(
            hashlib.sha256(amp_csv_abs.read_bytes()).hexdigest(), amp_csv_bytes_sha
        )

        # 顶层按 kind 去重：CSV 由 failure 胜出（reason 为最早失败阶段 cable_loss），不出现重复 CSV。
        self.assertEqual(len(outcome.failures), 1)
        self.assertEqual(outcome.failures[0].kind, ArtifactKind.CSV)
        self.assertEqual(outcome.failures[0].reason, "线损 CSV 修复模拟失败")
        self.assertEqual(outcome.repaired, ())
        self.assertNotIn(ArtifactKind.CSV, outcome.unchanged)
        self.assertNotIn(ArtifactKind.CSV, outcome.skipped)
        self.assertTrue(outcome.has_failures)

        # manifest completed 记录对 amplifier CSV 完全未改写；无 repairing 状态。
        after_amp_csv = c.runs.load_manifest(c.run_id).find_artifact(
            ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
        )
        self.assertEqual(after_amp_csv, amp_csv_before)

        # 多阶段 CLI 输出含逐阶段明细 + 顶层汇总，任一阶段失败返回非成功退出码。
        out_stream, err_stream = StringIO(), StringIO()
        with (
            patch.object(ArchiveArtifactGenerator, "generate", new=selective_failure),
            redirect_stdout(out_stream),
            redirect_stderr(err_stream),
            patch("launcher._artifact_repair_service", return_value=ResultArchivalService(
                runs=c.runs, generator=c.generator
            )),
        ):
            code = launcher.repair_artifacts(c.run_id, retry_failed=True)
        self.assertEqual(code, launcher.EXIT_RUN_INTEGRITY_ERROR)
        self.assertIn("[cable_loss]", err_stream.getvalue())
        self.assertIn("[amplifier]", out_stream.getvalue())
        self.assertIn("部分产物未修复，需人工核查", err_stream.getvalue())

        # 去掉注入故障后重试全部成功，重复调用幂等。
        outcome2 = c.archival.repair_artifacts(c.run_id, retry_failed=True)
        self.assertFalse(outcome2.has_failures)
        self.assertEqual(
            [s.stage for s in outcome2.stages],
            [STAGE_CABLE_LOSS, STAGE_AMPLIFIER],
        )
        outcome3 = c.archival.repair_artifacts(c.run_id, retry_failed=True)
        self.assertEqual(outcome3.repaired, ())
        self.assertFalse(outcome3.has_failures)

    def test_single_stage_cli_output_unchanged_and_legacy_without_db_no_sqlite_created(self):
        # 独立构造无续测库旧运行（不建 stage_task SQLite）。
        root = self.base / "legacy-no-db"
        paths = PathService(root)
        stage_repo = FileStageResultRepository(paths=paths)
        runs = RunRepository(root=root / "runs")
        run_id = "20261227T030405Z_legcy001"
        layout, _ = runs.create_run({"run_id": run_id}, run_id=run_id)
        self.assertFalse(layout.resume_store_path.exists())
        rec = RunStageRecorder(runs, run_id, stage_results=stage_repo)
        payload = {
            "measurement_type": "cable_loss",
            "status": "completed",
            "run_id": run_id,
            "measurement_id": "20261227T030405Z_legacy_cable",
            "created_at": golden.CREATED_AT,
            "schema_version": "1.0",
            "cable_losses": {"1.0": {"cable1": 0.5, "cable2": 0.5, "cable3": 0.0, "cable4": 0.0}},
        }
        rec.start(STAGE_CABLE_LOSS)
        rec.complete(STAGE_CABLE_LOSS, payload, result_path=CABLE_LOSS_INPUT_PATH)

        with patch("infrastructure.persistence.sqlite_resume_store.SqliteResumeStore.for_production", side_effect=AssertionError("旧运行不得调用 for_production 打开续测库")):
            svc = ResultArchivalService(
                runs=runs,
                generator=ArchiveArtifactGenerator(runs, report_plot_renderer=_fast_plots),
                resume_store_factory=lambda _rid: (_ for _ in ()).throw(AssertionError("不得打开续测库")),
            )
            archived = svc.archive(ArchivalRequest(run_id, STAGE_CABLE_LOSS))
            self.assertIs(archived.csv.status, ArtifactStatus.COMPLETED)
            self.assertIs(archived.report.status, ArtifactStatus.COMPLETED)
            manifest = runs.load_manifest(run_id)
            csv_rec = manifest.find_artifact(
                ArtifactKind.CSV, source_result=CABLE_LOSS_INPUT_PATH
            )
            csv_abs = layout.run_directory / csv_rec.path
            expected_bytes = csv_abs.read_bytes()
            csv_abs.unlink()

            # repair_artifacts 修复缺失 completed 文件且顶层四字段 == 唯一 stages[0]。
            out = svc.repair_artifacts(run_id)
            self.assertEqual(len(out.stages), 1)
            self.assertEqual(out.stages[0].stage, STAGE_CABLE_LOSS)
            self.assertEqual(out.repaired, out.stages[0].repaired)
            self.assertEqual(out.failures, out.stages[0].failures)
            self.assertEqual(out.skipped, out.stages[0].skipped)
            self.assertEqual(out.unchanged, out.stages[0].unchanged)
            self.assertEqual(csv_abs.read_bytes(), expected_bytes)
            self.assertFalse(layout.resume_store_path.exists())

            # RunHistoryService.repair_artifacts 同样不建 SQLite。
            history = RunHistoryService(
                statuses=FileRunHistoryRepository(runs=runs),
                archival=svc,
            )
            csv_abs.unlink()
            h_out = history.repair_artifacts(run_id)
            self.assertEqual(h_out.repaired, (ArtifactKind.CSV,))
            self.assertTrue(csv_abs.is_file())
            self.assertFalse(layout.resume_store_path.exists())

        # 单阶段 CLI 输出逐字符等于旧单阶段格式（无 [stage] 明细行）。
        out_stream, err_stream = StringIO(), StringIO()
        with (
            patch("launcher._artifact_repair_service", return_value=ResultArchivalService(runs=runs, generator=ArchiveArtifactGenerator(runs, report_plot_renderer=_fast_plots))),
            redirect_stdout(out_stream),
            redirect_stderr(err_stream),
        ):
            # 未变化 → "无需修复" 文案；再删掉 CSV 验证 "已修复产物: csv"。
            code_unchanged = launcher.repair_artifacts(run_id, retry_failed=True)
            self.assertEqual(code_unchanged, launcher.EXIT_SUCCESS)
            self.assertEqual(
                out_stream.getvalue(),
                f"运行 {run_id} 的交付产物均已完整，无需修复。\n",
            )
            self.assertEqual(err_stream.getvalue(), "")

            csv_abs.unlink()
            out_stream.seek(0)
            out_stream.truncate(0)
            code_repaired = launcher.repair_artifacts(run_id, retry_failed=True)
            self.assertEqual(code_repaired, launcher.EXIT_SUCCESS)
            self.assertEqual(
                out_stream.getvalue(),
                f"已修复产物: csv\n运行 {run_id} 的归档产物修复完成。\n",
            )
            self.assertEqual(err_stream.getvalue(), "")
        self.assertFalse(layout.resume_store_path.exists())


class CompositionAndLegacyRepositoryBoundaryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.c = _Container(Path(self._tmp.name))

    def test_composition_never_calls_stage_artifact_save_and_function_entries_work(self):
        sids = [self.c.build_golden(stage) for stage in DEFAULT_STAGE_NAMES]
        with patch.object(
            FileStageArtifactRepository,
            "save",
            side_effect=AssertionError("新阶段组合严禁调用 FileStageArtifactRepository.save"),
        ):
            for sid in sids:
                out = publish_formal_stage(
                    self.c.store,
                    self.c.runs,
                    self.c.stage_repo,
                    self.c.archival,
                    sid,
                    stage_recorder=self.c.recorder,
                )
                self.assertTrue(out.success, out.reason)
        for stage in DEFAULT_STAGE_NAMES:
            self.assertEqual(len(self.c.stage_repo.list_results(stage)), 1)
        sid0 = sids[0]
        repair_out = repair_formal_stage(
            self.c.store,
            self.c.runs,
            self.c.stage_repo,
            self.c.archival,
            sid0,
        )
        self.assertTrue(repair_out.success)
        self.assertEqual(repair_out.delivery_status, TaskDeliveryStatus.DELIVERED.value)

    def test_legacy_stage_artifact_locate_still_works_for_old_sidecars(self):
        legacy_repo = FileStageArtifactRepository(paths=self.c.paths)
        legacy_dir = self.c.paths.amplifier_results_dir
        legacy_dir.mkdir(parents=True, exist_ok=True)
        mid = "20261227T010203Z_oldsidecar"
        csv_path = legacy_dir / f"{mid}.csv"
        rep_path = legacy_dir / f"{mid}_report.html"
        csv_path.write_text("legacy,csv\n", encoding="utf-8")
        rep_path.write_text("<html>legacy</html>", encoding="utf-8")
        self.assertEqual(legacy_repo.locate(MeasurementStage.AMPLIFIER, mid, ArtifactKind.CSV), csv_path)
        self.assertEqual(legacy_repo.locate(MeasurementStage.AMPLIFIER, mid, ArtifactKind.REPORT), rep_path)
        self.assertIsNone(legacy_repo.locate(MeasurementStage.AMPLIFIER, "missing", ArtifactKind.CSV))


class PendingPublishWindowPrecheckTests(unittest.TestCase):
    """B1：PENDING_PUBLISH 首次组合发布前必须先经 S4.1 分类器核验现存事实。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _seed_pending_publish_with_artifacts(
        self, label: str, artifact_flavor: str, *, with_manifest_result: bool = False
    ):
        c = _Container(Path(self._tmp.name) / label)
        sid = c.build_golden(STAGE_AMPLIFIER)
        if with_manifest_result:
            # manifest 已登记正式结果，同时存在交付阶段产物事实：S4.1 分类为 W7。
            from application.resume.formal_publish_intent import publish_formal_result

            publish_formal_result(
                c.store,
                c.stage_repo,
                c.recorder,
                STAGE_AMPLIFIER,
                sid,
                None,
                advance_delivery_status=False,
            )

        def mutate(m):
            updated = m
            for kind in (ArtifactKind.CSV, ArtifactKind.REPORT):
                if artifact_flavor == "failed":
                    rec = ArtifactRecord(
                        kind=kind,
                        status=ArtifactStatus.FAILED,
                        source_result=AMPLIFIER_RESULT_PATH,
                        error="既有失败事实",
                    )
                else:
                    rec = ArtifactRecord(
                        kind=kind,
                        status=ArtifactStatus.PENDING,
                        source_result=AMPLIFIER_RESULT_PATH,
                    )
                updated = updated.with_artifact(rec)
            return updated

        c.runs.mutate_manifest(c.run_id, mutate, operation=f"seed-b1-{label}")
        # 文件层面不留 sidecar、无 artifacts 文件生成。
        self.assertEqual(c.artifacts_files(), {})
        return c, sid

    def test_direct_first_publish_and_archive_prechecks_w7_before_any_write(self):
        for flavor in ("pending", "failed"):
            for with_manifest_result in (False, True):
                label = f"{flavor}_{int(with_manifest_result)}"
                with self.subTest(flavor=flavor, manifest_result=with_manifest_result):
                    c, sid = self._seed_pending_publish_with_artifacts(
                        label, flavor, with_manifest_result=with_manifest_result
                    )
                    manifest_before = c.runs.load_manifest(c.run_id)
                    result_before = manifest_before.stage(STAGE_AMPLIFIER).result
                    artifacts_before = manifest_before.artifacts
                    formal_files_before = c.stage_dir_files(STAGE_AMPLIFIER)
                    artifact_files_before = c.artifacts_files()
                    transitions = []
                    orig_transition = c.store.transition_delivery_status

                    def spy_transition(request, *args, _orig=orig_transition, **kwargs):
                        transitions.append(
                            (str(request.expected_current), str(request.target))
                        )
                        return _orig(request, *args, **kwargs)

                    # 关键：不先调用 svc.reconcile，直接第一次调用 publish_and_archive。
                    with patch.object(
                        c.store, "transition_delivery_status", side_effect=spy_transition
                    ), patch.object(
                        ResultArchivalService, "archive", side_effect=AssertionError("不得调用 archive")
                    ) as mock_archive, patch.object(
                        ResultArchivalService,
                        "repair_stage_artifacts",
                        side_effect=AssertionError("不得调用 repair_stage_artifacts"),
                    ):
                        out1 = c.service.publish_and_archive(sid)
                        self.assertFalse(out1.success, out1)
                        self.assertEqual(out1.window, "W7")
                        self.assertEqual(
                            out1.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH.value
                        )
                        self.assertFalse(out1.formal_result_registered and result_before is None)
                        self.assertIsNotNone(out1.ledger_entries)
                        mock_archive.assert_not_called()

                        rows = c.store.read_publish_intents(sid)
                        self.assertTrue(rows)
                        self.assertTrue(all(r["status"] == "unresolved" for r in rows))
                        self.assertTrue(all(str(r["reason"]).strip() for r in rows))
                        self.assertEqual(transitions, [], "W7 前置阻断不得发生任何状态迁移")

                        manifest_after = c.runs.load_manifest(c.run_id)
                        self.assertEqual(
                            manifest_after.stage(STAGE_AMPLIFIER).result, result_before
                        )
                        self.assertEqual(manifest_after.artifacts, artifacts_before)
                        self.assertEqual(c.stage_dir_files(STAGE_AMPLIFIER), formal_files_before)
                        self.assertEqual(c.artifacts_files(), artifact_files_before)
                        self.assertEqual(
                            _raw_db_status(c.db_path, sid), "PENDING_PUBLISH"
                        )

                        # 重启新 store 实例后重复调用仍不成功、不推进、不写正文/产物、不改原 reason。
                        reopened = c.reopen_store()
                        reasons_before = [
                            r["reason"] for r in reopened.read_publish_intents(sid)
                        ]
                        svc2 = StageFormalPublishService(
                            runs=c.runs,
                            archival=c.archival,
                            stage_results=c.stage_repo,
                            store=reopened,
                        )
                        out2 = svc2.publish_and_archive(sid)
                        self.assertFalse(out2.success)
                        self.assertEqual(
                            reopened.read_summary(sid).delivery_status,
                            TaskDeliveryStatus.PENDING_PUBLISH,
                        )
                        rows_after = reopened.read_publish_intents(sid)
                        self.assertTrue(all(r["status"] == "unresolved" for r in rows_after))
                        self.assertEqual(
                            [r["reason"] for r in rows_after], reasons_before
                        )
                        self.assertEqual(
                            c.runs.load_manifest(c.run_id).stage(STAGE_AMPLIFIER).result,
                            result_before,
                        )
                        self.assertEqual(c.artifacts_files(), artifact_files_before)

    def test_production_entry_publish_resume_stage_delivery_refuses_w7_without_reconcile_first(self):
        c, sid = self._seed_pending_publish_with_artifacts("prod_w7", "pending")
        ptr_abs = c.layout.run_directory / AMPLIFIER_RESULT_PATH
        ptr_bytes_before = ptr_abs.read_bytes() if ptr_abs.exists() else None
        manifest_before = c.runs.load_manifest(c.run_id)

        from application.resume.formal_publish_intent import PublishIntentConflictError

        with self.assertRaises(PublishIntentConflictError) as caught:
            publish_resume_stage_delivery(
                store=c.store,
                runs=c.runs,
                stage_results=c.stage_repo,
                stage_recorder=c.recorder,
                archival_service=c.archival,
                stage=STAGE_AMPLIFIER,
                stage_task_id=sid,
            )
        self.assertTrue(str(caught.exception.reason_code).strip())
        self.assertEqual(
            c.store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
        )
        rows = c.store.read_publish_intents(sid)
        self.assertTrue(rows and all(r["status"] == "unresolved" for r in rows))
        self.assertIsNone(c.runs.load_manifest(c.run_id).stage(STAGE_AMPLIFIER).result)
        self.assertEqual(manifest_before.artifacts, c.runs.load_manifest(c.run_id).artifacts)
        self.assertEqual(
            ptr_abs.read_bytes() if ptr_abs.exists() else None, ptr_bytes_before
        )
        self.assertEqual(c.artifacts_files(), {})
        self.assertFalse(
            (c.root / "test_results" / "amplifier").exists()
            and list((c.root / "test_results" / "amplifier").glob("*.json"))
        )

        # 直接再次调用生产入口：仍抛非成功且状态/文件不推进。
        with self.assertRaises(ValueError):
            publish_resume_stage_delivery(
                store=c.store,
                runs=c.runs,
                stage_results=c.stage_repo,
                stage_recorder=c.recorder,
                archival_service=c.archival,
                stage=STAGE_AMPLIFIER,
                stage_task_id=sid,
            )
        self.assertEqual(_raw_db_status(c.db_path, sid), "PENDING_PUBLISH")
        self.assertEqual(c.artifacts_files(), {})

    def test_pending_publish_fixed_metadata_conflict_prechecked_without_writing_manifest(self):
        # PENDING_PUBLISH + active intent 固定元数据被改坏：S4.1 判 W7，不得先走 publish_formal_result。
        c = _Container(Path(self._tmp.name) / "fixed_meta_w7")
        sid = c.build_golden(STAGE_AMPLIFIER)
        from application.resume.formal_publish_intent import prepare_publish_intent

        intent, _plan = prepare_publish_intent(c.store, sid)
        self.assertEqual(intent["status"], "pending")
        with closing(sqlite3.connect(str(c.db_path), isolation_level=None)) as raw:
            raw.execute(
                "UPDATE publish_intents SET created_at='2020-01-01T00:00:00Z' WHERE stage_task_id=?",
                (sid,),
            )
        files_before = c.stage_dir_files(STAGE_AMPLIFIER)
        ptr_abs = c.layout.run_directory / AMPLIFIER_RESULT_PATH
        ptr_exists_before = ptr_abs.exists()

        out = c.service.publish_and_archive(sid)
        self.assertFalse(out.success)
        self.assertEqual(out.window, "W7")
        self.assertEqual(out.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH.value)
        self.assertFalse(ptr_abs.exists() and not ptr_exists_before)
        self.assertEqual(c.stage_dir_files(STAGE_AMPLIFIER), files_before)
        self.assertIsNone(c.runs.load_manifest(c.run_id).stage(STAGE_AMPLIFIER).result)
        self.assertEqual(c.artifacts_files(), {})
        rows = c.store.read_publish_intents(sid)
        self.assertTrue(any(r["status"] == "unresolved" for r in rows))
        self.assertTrue(any(r["reason"] for r in rows if r["status"] == "unresolved"))

    def test_clean_pending_publish_first_publish_still_succeeds_and_unresolved_blocks(self):
        # 正面对照：干净 PENDING_PUBLISH（无产物/intent）首次组合发布正常到 DELIVERED。
        c_clean = _Container(Path(self._tmp.name) / "clean")
        sid_clean = c_clean.build_golden(STAGE_AMPLIFIER)
        ok = c_clean.service.publish_and_archive(sid_clean)
        self.assertTrue(ok.success, ok.reason)
        self.assertEqual(ok.delivery_status, TaskDeliveryStatus.DELIVERED.value)

        # 已有 unresolved/protected intent（protected_round）不得被 publish 或 repair 绕过。
        c_prot = _Container(Path(self._tmp.name) / "protected")
        sid_prot = c_prot.build_golden(STAGE_AMPLIFIER)
        with closing(sqlite3.connect(str(c_prot.db_path), isolation_level=None)) as raw:
            raw.execute(
                "UPDATE scan_rounds SET status='protection_aborted', protection_triggered=1 "
                "WHERE stage_task_id=? AND scan_round=2",
                (sid_prot,),
            )
        out_prot = c_prot.service.publish_and_archive(sid_prot)
        self.assertFalse(out_prot.success)
        self.assertEqual(
            c_prot.store.read_summary(sid_prot).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        rows_before = c_prot.store.read_publish_intents(sid_prot)
        self.assertTrue(any(r["status"] == "unresolved" for r in rows_before))
        reason_before = next(r["reason"] for r in rows_before if r["status"] == "unresolved")
        files_before = c_prot.stage_dir_files(STAGE_AMPLIFIER)
        manifest_before = c_prot.runs.load_manifest(c_prot.run_id)

        # 直接 repair() 与归档入口都不得把 unresolved 洗掉或转 DELIVERED。
        rep = c_prot.service.repair(sid_prot)
        self.assertFalse(rep.success)
        self.assertEqual(
            c_prot.store.read_summary(sid_prot).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        self.assertEqual(c_prot.stage_dir_files(STAGE_AMPLIFIER), files_before)
        self.assertEqual(c_prot.runs.load_manifest(c_prot.run_id), manifest_before)
        rows_after = c_prot.store.read_publish_intents(sid_prot)
        self.assertEqual(
            next(r["reason"] for r in rows_after if r["status"] == "unresolved"),
            reason_before,
        )


class ProductionEntryArchivalNonePrecheckTests(unittest.TestCase):
    """阻断1回归：archival_service=None 直接入口先走 S4.1 分类/执行器，不返回成功三元组。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _seed_w7(self, name: str, *, with_result: bool, art_status: ArtifactStatus):
        c = _Container(Path(self._tmp.name) / name)
        sid = c.build_golden(STAGE_AMPLIFIER)
        from application.resume.formal_publish_intent import publish_formal_result

        if with_result:
            publish_formal_result(
                c.store, c.stage_repo, c.recorder, STAGE_AMPLIFIER, sid, None,
                advance_delivery_status=False,
            )
        c.runs.mutate_manifest(
            c.run_id,
            lambda m: m.with_artifact(
                ArtifactRecord(
                    kind=ArtifactKind.CSV,
                    status=art_status,
                    source_result=AMPLIFIER_RESULT_PATH,
                    error="failed-fact" if art_status is ArtifactStatus.FAILED else None,
                )
            ),
            operation="seed-none-w7",
        )
        # 预分类必须是 W7，证明输入为真实分类器命中事实
        facts = formal_publish_intent._collect_reconciliation_facts(
            c.store, c.stage_repo, c.recorder, MeasurementStage.AMPLIFIER, sid, None
        )
        self.assertEqual(
            formal_publish_intent.classify_reconciliation_window(facts).window, "W7"
        )
        return c, sid

    def test_archival_none_w7_first_and_second_call_no_write_unresolved_and_ledger(self):
        from application.resume.formal_publish_intent import PublishIntentConflictError

        cases = (
            ("pp_csv_pending_noreg", False, ArtifactStatus.PENDING),
            ("pp_csv_pending_reg", True, ArtifactStatus.PENDING),
            ("pp_csv_failed_reg", True, ArtifactStatus.FAILED),
        )
        for label, with_result, art_status in cases:
            for with_sink in (True, False):
                c, sid = self._seed_w7(f"{label}_{int(with_sink)}", with_result=with_result, art_status=art_status)
                manifest_bytes0 = c.layout.manifest_path.read_bytes()
                stage_files0 = c.stage_dir_files(STAGE_AMPLIFIER)
                artifact_files0 = c.artifacts_files()
                status0 = c.store.read_summary(sid).delivery_status
                self.assertEqual(status0, TaskDeliveryStatus.PENDING_PUBLISH)

                transitions = []
                orig_tr = c.store.transition_delivery_status

                def spy_tr(request, _orig=orig_tr, _list=transitions, **kw):
                    _list.append((request.expected_current, request.target))
                    return _orig(request, **kw)

                with patch.object(c.store, "transition_delivery_status", side_effect=spy_tr):
                    for attempt in (1, 2):
                        ledger: list = []
                        sink = ledger.append if with_sink else None
                        with self.assertRaises(PublishIntentConflictError) as caught:
                            publish_resume_stage_delivery(
                                store=c.store,
                                runs=c.runs,
                                stage_results=c.stage_repo,
                                stage_recorder=c.recorder,
                                archival_service=None,
                                stage=STAGE_AMPLIFIER,
                                stage_task_id=sid,
                                ledger_sink=sink,
                            )
                        exc = caught.exception
                        self.assertTrue(str(exc.reason_code or "").strip(), (label, attempt))
                        self.assertEqual(exc.reason_code, "delivery_state_conflict", label)
                        # S4.1 ledger contract：异常结构化台账与外部 ledger_sink 均可读
                        entries = getattr(exc, "ledger_entries", ())
                        self.assertTrue(entries, (label, attempt, "异常 ledger_entries 非空"))
                        for item in entries:
                            self.assertTrue(item.get("reason"))
                            self.assertTrue(item.get("detection_entry"))
                            self.assertTrue(item.get("handling_step"))
                            self.assertEqual(item.get("ledger_required"), True)
                        if with_sink:
                            self.assertTrue(ledger)
                            self.assertEqual([dict(e) for e in ledger], [dict(e) for e in entries])
                        self.assertEqual(
                            c.store.read_summary(sid).delivery_status,
                            TaskDeliveryStatus.PENDING_PUBLISH,
                            (label, attempt),
                        )
                        self.assertEqual(c.layout.manifest_path.read_bytes(), manifest_bytes0)
                        self.assertEqual(c.stage_dir_files(STAGE_AMPLIFIER), stage_files0)
                        self.assertEqual(c.artifacts_files(), artifact_files0)
                        rows = c.store.read_publish_intents(sid)
                        self.assertTrue(any(r["status"] == "unresolved" for r in rows), label)
                        self.assertFalse(
                            any(r["status"] == "registered" for r in rows),
                            f"{label} 不允许残留 registered intent",
                        )
                        for r in rows:
                            if r["status"] == "unresolved":
                                self.assertTrue(r["reason"] and r["reason"].strip())
                        if attempt == 1:
                            first_reasons = sorted(
                                r["reason"] for r in rows if r["status"] == "unresolved"
                            )
                        else:
                            self.assertEqual(
                                sorted(r["reason"] for r in rows if r["status"] == "unresolved"),
                                first_reasons,
                            )
                self.assertEqual(transitions, [], f"{label} 禁止任何 delivery_status 转换")
                # 重开全新 store 后第三次调用：保持拒绝、不推进、不覆盖现场
                store_re = SqliteResumeStore(c.db_path, create_schema=False, journal_mode="WAL")
                with self.assertRaises(PublishIntentConflictError):
                    publish_resume_stage_delivery(
                        store=store_re,
                        runs=c.runs,
                        stage_results=c.stage_repo,
                        stage_recorder=c.recorder,
                        archival_service=None,
                        stage=STAGE_AMPLIFIER,
                        stage_task_id=sid,
                    )
                self.assertEqual(c.layout.manifest_path.read_bytes(), manifest_bytes0)
                self.assertEqual(c.stage_dir_files(STAGE_AMPLIFIER), stage_files0)
                self.assertEqual(_raw_db_status(c.db_path, sid), "PENDING_PUBLISH")

    def test_archival_none_clean_compatibility_path_unchanged(self):
        # 干净 PENDING_PUBLISH 首次发布：保持原兼容语义（写正文、登记 manifest、intent registered、停 PENDING_PUBLISH）
        c = _Container(Path(self._tmp.name) / "clean_compat")
        sid = c.build_golden(STAGE_AMPLIFIER)
        ref, plan, arch_out = publish_resume_stage_delivery(
            store=c.store,
            runs=c.runs,
            stage_results=c.stage_repo,
            stage_recorder=c.recorder,
            archival_service=None,
            stage=STAGE_AMPLIFIER,
            stage_task_id=sid,
        )
        self.assertIsNone(arch_out)
        self.assertIsNotNone(plan)
        self.assertIsNotNone(ref)
        self.assertEqual(c.store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        intents = c.store.read_publish_intents(sid)
        self.assertTrue(any(r["status"] == "registered" for r in intents))
        self.assertFalse(any(r["status"] == "unresolved" for r in intents))
        self.assertTrue((c.layout.run_directory / AMPLIFIER_RESULT_PATH).is_file())


class C2PublishPersistenceFailureRecoveryTests(unittest.TestCase):
    """C2：待发布窗口持久化异常后重启恢复仍只产生唯一正式结果与交付。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def test_pending_delivery_transition_failure_then_restart_recovers_without_duplicate(self):
        c = _Container(Path(self._tmp.name))
        sid = c.build_golden(STAGE_DRIVER_MAPPING)
        original_transition = c.store.transition_delivery_status
        state = {"fail_once": True}

        def flaky_transition(request, *args, **kwargs):
            if (
                state["fail_once"]
                and request.target is TaskDeliveryStatus.PENDING_DELIVERY
                and request.expected_current is TaskDeliveryStatus.PENDING_PUBLISH
            ):
                state["fail_once"] = False
                raise ResumeStoreError(
                    "injected transient persistence failure",
                    stage_task_id=request.stage_task_id,
                    operation="transition_delivery_status",
                )
            return original_transition(request, *args, **kwargs)

        with patch.object(
            c.store, "transition_delivery_status", side_effect=flaky_transition
        ):
            first = c.service.publish_and_archive(sid)
        self.assertFalse(first.success)
        self.assertEqual(
            first.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH.value
        )
        self.assertEqual(_raw_db_status(c.db_path, sid), "PENDING_PUBLISH")
        files_after_failure = c.stage_dir_files(STAGE_DRIVER_MAPPING)
        self.assertEqual(len(files_after_failure), 1)
        result_bytes = files_after_failure[0].read_bytes()
        intents_first = c.store.read_publish_intents(sid)
        self.assertEqual(len(intents_first), 1)
        self.assertIn(intents_first[0]["status"], ("pending", "registered"))
        self.assertFalse(
            any(row["status"] == "unresolved" for row in intents_first)
        )

        reopened = c.reopen_store()
        service2 = StageFormalPublishService(
            runs=c.runs,
            archival=c.archival,
            stage_results=c.stage_repo,
            store=reopened,
        )
        second = service2.publish_and_archive(sid)
        self.assertTrue(second.success, second)
        self.assertEqual(
            second.delivery_status, TaskDeliveryStatus.DELIVERED.value
        )
        files_after = c.stage_dir_files(STAGE_DRIVER_MAPPING)
        self.assertEqual(len(files_after), 1)
        self.assertEqual(files_after[0].read_bytes(), result_bytes)
        intents_after = reopened.read_publish_intents(sid)
        self.assertEqual(len(intents_after), 1)
        self.assertEqual(intents_after[0]["status"], "registered")
        self.assertFalse(
            any(row["status"] == "unresolved" for row in intents_after)
        )
        manifest = c.runs.load_manifest(c.run_id)
        self.assertIsNotNone(manifest.stage(STAGE_DRIVER_MAPPING).result)
        completed_artifacts = [
            item
            for item in manifest.artifacts
            if item.source_result is not None
            and item.status is ArtifactStatus.COMPLETED
        ]
        self.assertEqual(
            {item.kind for item in completed_artifacts},
            {ArtifactKind.CSV, ArtifactKind.REPORT},
        )
        # 已交付后再次调用（含新实例）幂等，不再产生第二份正文或改写原文件。
        service3 = StageFormalPublishService(
            runs=c.runs,
            archival=c.archival,
            stage_results=c.stage_repo,
            store=c.reopen_store(),
        )
        third = service3.publish_and_archive(sid)
        self.assertTrue(third.success, third)
        self.assertEqual(c.stage_dir_files(STAGE_DRIVER_MAPPING), files_after)
        self.assertEqual(
            len(c.store.read_publish_intents(sid)), 1
        )
        self.assertEqual(
            c.store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.DELIVERED,
        )


def _raw_db_status(db_path: Path, sid: str) -> str | None:
    with closing(sqlite3.connect(str(db_path))) as raw:
        row = raw.execute(
            "SELECT delivery_status FROM stage_tasks WHERE stage_task_id=?", (sid,)
        ).fetchone()
    return row[0] if row else None


if __name__ == "__main__":
    unittest.main()
