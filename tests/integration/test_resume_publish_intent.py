"""S4.1 发布意图、R1–R5 与 W1–W7 跨进程/跨存储集成与崩溃恢复测试。

全部场景使用真实 ``SqliteResumeStore`` + ``FileStageResultRepository`` +
``RunRepository`` + ``RunStageRecorder`` 在同一运行容器根下协作，覆盖：
- ``PENDING_PUBLISH`` 首次准入与 ``MEASURING``/保护/后状态拒绝、源轮次失败与 builder
  后冲突 unresolved 持久化及跨重启保留；
- 子进程 ``os._exit(7)``（``tests/support/process_crash.py``）在 intent 后正文前、
  staging 写后未转正、正文写后 manifest 前、manifest 后状态前终止，重启后补齐且不
  产生第二结果/重复 manifest 登记；
- R1–R5 与 W1–W7 唯一分类表执行、W6 仅叠加 W1–W5、W7 严格互斥、兄弟阶段隔离；
- 墓碑/已删身份防护、残留归属清理与非本 intent 残留保留台账。
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import dataclasses
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from application.dto.resume import (
    CreateResumeTaskRequest,
    DeliveryFacts,
    DeliveryTransitionRequest,
    FrozenDocument,
    FrozenDocumentKind,
)
from application.ports.resume_store import ResumeStoreCorruptionError
from application.ports.stage_result_repository import coerce_measurement_stage
from application.resume.formal_eligibility import check_formal_eligibility
from application.resume.formal_publish_intent import (
    FormalPublishError,
    PublishIntentConflictError,
    ReconciliationFacts,
    classify_reconciliation_window,
    classify_recovery_branch,
    prepare_publish_intent,
    publish_formal_result,
    reconcile_publish_windows,
    recover_publish_intent,
)
from application.run_stages import RunStageRecorder, StageResultNotRecorded
from domain.resume.models import (
    CommittedPoint,
    CompletionMarkers,
    DeliveryFacts,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    TASK_SCOPED_TABLES,
    TaskDeliveryStatus,
)
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    ArtifactKind,
    ArtifactRecord,
    ArtifactStatus,
    StageStatus,
)
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from tests.support.process_crash import assert_crashes


RUN_ID = "20261227T010203Z_s41pub"
CREATED_AT = "2026-12-27T01:02:03Z"
ROUND_ENDED = "2026-12-27T01:05:00Z"
PRECOMPUTED_COLS = (
    "measurement_id", "result_path", "staging_path", "planned_sha256",
    "size_bytes", "source_rounds", "source_rounds_digest", "points_digest",
)


# ---------------------------------------------------------------------------
# 环境/持久化夹具
# ---------------------------------------------------------------------------


def _paths(root: Path):
    return PathService(root)


def _make_repos(root: Path, run_id: str = RUN_ID):
    paths = _paths(root)
    repo = FileStageResultRepository(paths=paths)
    runs_repo = RunRepository(root=root / "runs")
    return paths, repo, runs_repo


def _ensure_run(root: Path, run_id: str = RUN_ID):
    paths, repo, runs_repo = _make_repos(root, run_id)
    manifest_path = runs_repo.layout(run_id).manifest_path
    if not manifest_path.exists():
        layout, manifest = runs_repo.create_run(
            {"schema_version": 1, "run_id": run_id}, run_id=run_id
        )
    else:
        layout = runs_repo.layout(run_id)
        manifest = runs_repo.load_manifest(run_id)
    db_path = layout.resume_store_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = SqliteResumeStore(db_path, create_schema=True, journal_mode="WAL")
    recorder = RunStageRecorder(runs_repo, run_id, stage_results=repo)
    return store, repo, runs_repo, recorder, layout


def _reopen_env(root: Path, run_id: str = RUN_ID):
    paths, repo, runs_repo = _make_repos(root, run_id)
    layout = runs_repo.layout(run_id)
    store = SqliteResumeStore(layout.resume_store_path, create_schema=False, journal_mode="WAL")
    recorder = RunStageRecorder(runs_repo, run_id, stage_results=repo)
    return store, repo, runs_repo, recorder, layout


def _config_doc(sid: str, stage: str, config: dict | None = None) -> FrozenDocument:
    body = dict(config or {})
    if stage == "amplifier":
        body = {"test_plan": {"compression_point": {"type": "1dB"}}, **body}
    return FrozenDocument(
        stage_task_id=sid,
        kind=FrozenDocumentKind.CONFIG,
        schema_version="stage-config/1.0",
        body=json.dumps({"run_config": body}, sort_keys=True).encode("utf-8"),
    )


def _create_task(store: SqliteResumeStore, run_id: str, stage: str, *, frequencies, paths=(), targets=(), powers=(), grid_round_start: int = 1) -> str:
    sid = f"{run_id}:{stage}"
    grid = PlannedMeasurementGrid(
        stage_task_id=sid,
        stage=stage,
        frequencies=tuple(frequencies),
        paths=tuple(paths) if stage == "cable_loss" else (),
        target_inputs_dbm=tuple(targets) if stage == "driver_mapping" else (),
        power_points_dbm=tuple(powers) if stage == "amplifier" else (),
    )
    store.create_task(
        CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(run_id, stage),
            grid=grid,
            created_at=CREATED_AT,
            frozen_documents=(_config_doc(sid, stage),),
        )
    )
    return sid


def _commit_round(store, sid, stage, rnd, points, final_markers):
    for idx, item in enumerate(points):
        last = idx == len(points) - 1
        if last:
            markers = final_markers
        elif stage == "cable_loss":
            pairs = tuple(sorted({(p.point.path, p.point.frequency_ghz) for p in points[: idx + 1]}))
            markers = CompletionMarkers(stage_task_id=sid, scan_round=rnd, completed_path_frequencies=pairs)
        elif stage == "driver_mapping":
            done_targets = tuple(sorted({
                (p.point.frequency_ghz, p.point.target_input_dbm)
                for p in points[: idx + 1] if p.point.kind == POINT_KIND_TARGET
            }))
            final_targets = final_markers.completed_target_points
            freqs_covered = tuple(
                f for f in final_markers.completed_frequencies
                if all((f, ft) in done_targets for (ff, ft) in final_targets if ff == f)
            )
            markers = CompletionMarkers(
                stage_task_id=sid, scan_round=rnd,
                completed_frequencies=freqs_covered, completed_target_points=done_targets,
            )
        else:
            # 主功放：达到 compression 或末点闭合频点；仅在末点给 completed_frequencies 保证确定性
            markers = CompletionMarkers(stage_task_id=sid, scan_round=rnd, completed_frequencies=())
        store.commit_point(
            sid,
            item,
            markers=markers,
            scan_round=ScanRound(
                stage_task_id=sid, scan_round=rnd,
                status=ScanRoundStatus.COMPLETED if (last and final_markers is not None) else ScanRoundStatus.IN_PROGRESS,
                started_at=CREATED_AT,
                ended_at=ROUND_ENDED if last else None,
            ),
        )


def _to_pending_publish(store, sid):
    decision = store.transition_delivery_status(
        DeliveryTransitionRequest(
            stage_task_id=sid,
            expected_current=TaskDeliveryStatus.MEASURING,
            target=TaskDeliveryStatus.PENDING_PUBLISH,
            facts=DeliveryFacts(
                valid_points_complete=True, grid_complete=True,
                complete_valid_round_exists=True, protection_cleared=True,
            ),
        )
    )
    if not decision.allowed:
        raise AssertionError(f"transition to PENDING_PUBLISH rejected: {decision.reason_code}")


def make_cable_task(store, run_id: str = RUN_ID, *, frequencies=(1.0, 2.0), to_pending=True) -> str:
    sid = _create_task(
        store, run_id, "cable_loss",
        frequencies=frequencies, paths=("path1", "path2"),
    )
    # 旧未完成轮（验证正式结果只来自选定完成轮）
    r1_pairs = []
    pts1 = []
    for path, freq, loss in (("path1", frequencies[0], 9.0),):
        pts1.append(CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid, measurement_type="cable_loss",
                scan_round=1, frequency_ghz=freq, path=path,
            ),
            values={"loss_db": loss, "raw_dbm": -loss}, valid=True, complete=True,
        ))
        r1_pairs.append((path, freq))
    for idx, item in enumerate(pts1):
        store.commit_point(
            sid, item,
            markers=CompletionMarkers(stage_task_id=sid, scan_round=1, completed_path_frequencies=tuple(r1_pairs[: idx + 1])),
            scan_round=ScanRound(stage_task_id=sid, scan_round=1, status=ScanRoundStatus.IN_PROGRESS, started_at=CREATED_AT),
        )
    # 完成轮 round 2
    rows = []
    for freq in sorted(frequencies):
        rows.append(CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid, measurement_type="cable_loss",
                scan_round=2, frequency_ghz=freq, path="path2",
            ),
            values={"loss_db": 3.0 + freq, "raw_dbm": -(3.0 + freq)}, valid=True, complete=True,
        ))
        rows.append(CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid, measurement_type="cable_loss",
                scan_round=2, frequency_ghz=freq, path="path1",
            ),
            values={"loss_db": 1.0 + freq, "raw_dbm": -(1.0 + freq)}, valid=True, complete=True,
        ))
    full_pairs = tuple((p, f) for f in sorted(frequencies) for p in ("path1", "path2"))
    for idx, item in enumerate(rows):
        pairs = full_pairs if idx == len(rows) - 1 else tuple(
            (p.point.path, p.point.frequency_ghz) for p in rows[: idx + 1]
        )
        store.commit_point(
            sid, item,
            markers=CompletionMarkers(stage_task_id=sid, scan_round=2, completed_path_frequencies=pairs),
            scan_round=ScanRound(
                stage_task_id=sid, scan_round=2,
                status=ScanRoundStatus.COMPLETED if idx == len(rows) - 1 else ScanRoundStatus.IN_PROGRESS,
                started_at=CREATED_AT,
                ended_at=ROUND_ENDED if idx == len(rows) - 1 else None,
            ),
        )
    if to_pending:
        _to_pending_publish(store, sid)
    return sid


def make_driver_task(store, run_id: str = RUN_ID, *, to_pending=True) -> str:
    freqs = (1.0, 2.0)
    targets = (-10.0, -5.0)
    sid = _create_task(store, run_id, "driver_mapping", frequencies=freqs, targets=targets)
    specs = (
        (1, 1.0, (-20.0, -30.0, -15.0, -25.0), 20.0, (-10.0, -5.0)),
        (2, 2.0, (-29.0, -24.0, -19.0, -14.0), 19.0, (-10.0, -5.0)),
    )
    for rnd, freq, raw_sources, gain, t_list in specs:
        points = [
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid, measurement_type="driver_power_mapping",
                    scan_round=rnd, frequency_ghz=freq, kind=POINT_KIND_DRIVER_RAW, source_power_dbm=s,
                ),
                values={
                    "source_power_dbm": s, "driver_output_power_dbm": s + gain,
                    "gain_db": gain, "analyzer_raw_dbm": s + gain - 0.2,
                },
                valid=True, complete=True,
            )
            for s in raw_sources
        ] + [
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid, measurement_type="driver_power_mapping",
                    scan_round=rnd, frequency_ghz=freq, target_input_dbm=t, kind=POINT_KIND_TARGET,
                ),
                values={
                    "target_input_power_dbm": t, "source_power_dbm": t - gain,
                    "driver_output_power_dbm": t, "gain_db": gain,
                },
                valid=True, complete=True,
            )
            for t in t_list
        ]
        _commit_round(
            store, sid, "driver_mapping", rnd, points,
            CompletionMarkers(
                stage_task_id=sid, scan_round=rnd,
                completed_frequencies=(freq,), completed_target_points=tuple((freq, t) for t in t_list),
            ),
        )
    if to_pending:
        _to_pending_publish(store, sid)
    return sid


def make_amp_task(store, run_id: str = RUN_ID, *, to_pending=True) -> str:
    freqs = (1.0, 2.0)
    powers = (-15.0, -10.0, -5.0)
    sid = _create_task(store, run_id, "amplifier", frequencies=freqs, powers=powers)
    for rnd, freq in ((1, 2.0), (2, 1.0)):
        gains = {-15.0: 20.0, -10.0: 19.8, -5.0: 19.2} if rnd == 1 else {-15.0: 21.0, -10.0: 20.8, -5.0: 20.2}
        points = [
            CommittedPoint(
                point=LogicalPointIdentity(
                    stage_task_id=sid, measurement_type="amplifier",
                    scan_round=rnd, frequency_ghz=freq, power_dbm=p, kind=POINT_KIND_TARGET,
                ),
                values={
                    "target_input_power_dbm": p, "input_power_dut_dbm": p,
                    "sg_power_dbm": p, "output_power_dut_dbm": p + gains[p],
                    "gain_db": gains[p], "dc_power_w": 1.5, "efficiency_percent": 30.0,
                    "voltages": {"V2": 5.0, "V1": 28.0}, "currents": {"I1": 0.3, "I2": 0.05},
                    "compression_db": 1.0, "compression_reached": p == -5.0,
                },
                valid=True, complete=True,
            )
            for p in powers
        ]
        _commit_round(
            store, sid, "amplifier", rnd, points,
            CompletionMarkers(stage_task_id=sid, scan_round=rnd, completed_frequencies=(freq,)),
        )
    if to_pending:
        _to_pending_publish(store, sid)
    return sid


# ---------------------------------------------------------------------------
# 子进程崩溃/执行替身（必须位于模块顶层以便 multiprocessing spawn 导入）
# ---------------------------------------------------------------------------


def _child_crash_at_phase(root_str: str, phase: str) -> None:
    root = Path(root_str)
    store, repo, _runs_repo, recorder, _layout = _reopen_env(root)
    sid = f"{RUN_ID}:cable_loss"

    def hook(current_phase, _context):
        if current_phase == phase:
            os._exit(7)

    publish_formal_result(
        store, repo, recorder, "cable_loss", sid, None, hook=hook
    )
    os._exit(99)


def _child_recover_to_exit7(root_str: str, label: str, stage_task_id: str, stage: str, result_path: str | None) -> None:
    root = Path(root_str)
    store, repo, _runs_repo, recorder, _layout = _reopen_env(root)
    ledger_items = []
    outcome = recover_publish_intent(
        store, repo, recorder, stage, stage_task_id,
        result_path=result_path,
        ledger_sink=lambda entry: ledger_items.append(dict(entry)),
    )
    summary = {
        "success": outcome.success,
        "rule": outcome.rule,
        "reason": outcome.reason,
        "manifest_registered_now": outcome.manifest_registered_now,
        "removed_staging": list(outcome.removed_staging),
        "retained_staging": list(outcome.retained_staging),
        "ledger_reasons": [e["reason"] for e in ledger_items],
        "measurement_id": outcome.reference.measurement_id if outcome.reference else None,
        "sha256": outcome.reference.sha256 if outcome.reference else None,
        "delivery_status": store.read_summary(stage_task_id).delivery_status.value,
        "intent_status": None,
    }
    intents = store.read_publish_intents(stage_task_id)
    if intents:
        summary["intent_status"] = intents[0]["status"]
        summary["intent_reason"] = intents[0].get("reason")
    (root / f"child-outcome-{label}.json").write_text(
        json.dumps(summary, ensure_ascii=False), encoding="utf-8"
    )
    os._exit(7)


class _CountingRecorder:
    """包装真实 RunStageRecorder 记录 complete_with_stage_result 调用次数。"""

    def __init__(self, inner):
        self._inner = inner
        self.repository = inner.repository
        self.calls = []

    def manifest(self):
        return self._inner.manifest()

    def complete_with_stage_result(self, stage, reference, **kwargs):
        self.calls.append((stage, str(reference.path), reference.sha256))
        return self._inner.complete_with_stage_result(stage, reference, **kwargs)


def _formal_files(root: Path) -> dict[str, bytes]:
    test_results = root / "test_results"
    if not test_results.exists():
        return {}
    return {
        str(p.relative_to(test_results)).replace("\\", "/"): p.read_bytes()
        for p in sorted(test_results.rglob("*"))
        if p.is_file() and ".resume_staging" not in p.parts
    }


def _write_real_artifacts(runs_repo: RunRepository, run_id: str, source_result: str, stage: str):
    records = []
    for kind, filename in (
        (ArtifactKind.CSV, f"{stage}.csv"),
        (ArtifactKind.REPORT, f"{stage}_report.html"),
    ):
        rel = f"artifacts/{filename}"
        abs_path = runs_repo.layout(run_id).run_directory / rel
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        payload = f"artifact:{stage}:{kind.value}".encode("utf-8")
        abs_path.write_bytes(payload)
        records.append(
            ArtifactRecord(
                kind=kind,
                status=ArtifactStatus.COMPLETED,
                path=rel,
                source_result=source_result,
                sha256=hashlib.sha256(payload).hexdigest(),
                size_bytes=len(payload),
            )
        )
    return records


def _set_artifacts(runs_repo: RunRepository, run_id: str, records) -> None:
    def mutate(manifest):
        updated = manifest
        for rec in records:
            # 若已存在同键记录且状态不同，先经 retry/transition 规则处理：测试中保证只在合法路径转换
            existing = updated.find_artifact(rec.kind, source_result=rec.source_result)
            if existing is not None and existing != rec:
                if existing.status is ArtifactStatus.COMPLETED and rec.status is not ArtifactStatus.COMPLETED:
                    raise AssertionError("测试夹具不能把 completed 产物改成其它状态")
            updated = updated.with_artifact(rec)
        return updated

    runs_repo.mutate_manifest(run_id, mutate, operation="test_set_artifacts")


# ---------------------------------------------------------------------------
# 1. 首次准入、资格与源轮次失败 / builder 冲突 unresolved
# ---------------------------------------------------------------------------


class FormalFirstPublishTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store, self.repo, self.runs_repo, self.recorder, self.layout = _ensure_run(self.root)

    def test_three_stages_first_publish_metadata_and_single_result_per_stage(self):
        cable_sid = make_cable_task(self.store)
        driver_sid = make_driver_task(self.store)
        amp_sid = make_amp_task(self.store)
        counting = _CountingRecorder(self.recorder)

        c_ref, c_plan = publish_formal_result(
            self.store, self.repo, counting, "cable_loss", cable_sid, None
        )
        d_ref, d_plan = publish_formal_result(
            self.store, self.repo, counting, "driver_mapping", driver_sid, None
        )
        a_ref, a_plan = publish_formal_result(
            self.store, self.repo, counting, "amplifier", amp_sid, None
        )

        self.assertEqual(len(counting.calls), 3)
        for stage, ref, plan in (
            ("cable_loss", c_ref, c_plan),
            ("driver_mapping", d_ref, d_plan),
            ("amplifier", a_ref, a_plan),
        ):
            with self.subTest(stage=stage):
                self.assertEqual(ref.path.read_bytes(), plan.body)
                self.assertEqual(ref.path.name, f"{plan.measurement_id}.json")
                self.assertEqual(ref.sha256, plan.planned_sha256)
                self.assertEqual(ref.size_bytes, plan.size_bytes)
                self.assertEqual(len(self.repo.list_results(stage)), 1)
                self.assertEqual(self.repo.list_results(stage)[0].measurement_id, plan.measurement_id)
                self.assertEqual(self.store.read_summary(f"{RUN_ID}:{stage}").delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)
                intents = self.store.read_publish_intents(f"{RUN_ID}:{stage}")
                self.assertEqual(len(intents), 1)
                intent = intents[0]
                self.assertEqual(intent["status"], "registered")
                self.assertEqual(intent["measurement_id"], plan.measurement_id)
                self.assertEqual(intent["result_path"], f"test_results/{stage}/{plan.measurement_id}.json")
                self.assertEqual(
                    intent["staging_path"],
                    f"test_results/{stage}/.resume_staging/{plan.measurement_id}.{intent['operation_id']}.tmp.json",
                )
                self.assertEqual(json.loads(intent["source_rounds"]), dict(plan.source_rounds))
                self.assertEqual(intent["source_rounds_digest"], plan.source_rounds_digest)
                self.assertEqual(intent["points_digest"], plan.points_digest)
                manifest = self.runs_repo.load_manifest(RUN_ID)
                self.assertEqual(manifest.stage(stage).status, StageStatus.COMPLETED)
                self.assertIsNotNone(manifest.stage(stage).result)
                self.assertFalse(manifest.artifacts, "S4.1 首次发布不生成 not_applicable 或 CSV/报告产物")

        # 三类独立 measurement_type / schema_version / intent 行
        c_int, d_int, a_int = (
            self.store.read_publish_intents(sid)[0] for sid in (cable_sid, driver_sid, amp_sid)
        )
        self.assertEqual((c_int["measurement_type"], c_int["schema_version"]), ("cable_loss", "1.0"))
        self.assertEqual((d_int["measurement_type"], d_int["schema_version"]), ("driver_power_mapping", "2.0"))
        self.assertEqual((a_int["measurement_type"], a_int["schema_version"]), ("amplifier", "1.0"))

        # 重复调用幂等：不产生第二份文件、不重复登记 manifest、不改 DELIVERED
        ref2, plan2 = publish_formal_result(
            self.store, self.repo, counting, "cable_loss", cable_sid, None
        )
        self.assertEqual(ref2.path, c_ref.path)
        self.assertEqual(plan2.measurement_id, c_plan.measurement_id)
        self.assertEqual(len(counting.calls), 3, "manifest 已登记时幂等重试不得再次调用登记")
        self.assertEqual(len(list((self.root / "test_results" / "cable_loss").glob("*.json"))), 1)

    def test_manifest_has_only_pointer_and_result_file_in_stage_directory(self):
        sid = make_cable_task(self.store)
        ref, plan = publish_formal_result(
            self.store, self.repo, self.recorder, "cable_loss", sid, None
        )
        manifest = self.runs_repo.load_manifest(RUN_ID)
        record = manifest.stage("cable_loss")
        self.assertEqual(record.result, "inputs/cable_loss.json")
        pointer = self.runs_repo.read_run_json(RUN_ID, record.result)
        self.assertEqual(pointer["measurement_id"], plan.measurement_id)
        self.assertEqual(pointer["sha256"], plan.planned_sha256)
        self.assertEqual(pointer["size_bytes"], plan.size_bytes)
        self.assertNotIn("cable_losses", pointer)
        # 阶段目录只有一份正式文件，.resume_staging 无残留且不被 list_results 列出
        stage_dir = self.root / "test_results" / "cable_loss"
        self.assertEqual([p.name for p in stage_dir.iterdir() if p.is_file()], [f"{plan.measurement_id}.json"])
        self.assertEqual(list((stage_dir / ".resume_staging").iterdir()), [] if (stage_dir / ".resume_staging").exists() else [])
        self.assertEqual(self.repo.list_staging_residuals("cable_loss"), ())

    def test_measuring_even_with_all_points_rejected_without_intent_or_files(self):
        sid = make_cable_task(self.store, to_pending=False)
        before_files = _formal_files(self.root)
        before_intents = self.store.read_publish_intents(sid)
        self.assertEqual(self.store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
        for call in (
            lambda: publish_formal_result(self.store, self.repo, self.recorder, "cable_loss", sid, None),
            lambda: prepare_publish_intent(self.store, sid, None),
        ):
            with self.assertRaises(FormalPublishError) as caught:
                call()
            self.assertEqual(caught.exception.reason_code, "stage_not_publishable")
        self.assertEqual(self.store.read_publish_intents(sid), before_intents)
        self.assertEqual(_formal_files(self.root), before_files)
        self.assertEqual(self.runs_repo.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.PENDING)
        self.assertEqual(self.store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)

    def test_post_publish_statuses_only_reconcile_never_regenerate_second_result(self):
        sid = make_cable_task(self.store)
        ref, _ = publish_formal_result(self.store, self.repo, self.recorder, "cable_loss", sid, None)
        # 已 PENDING_DELIVERY（有 registered intent）
        ref_again, _ = publish_formal_result(self.store, self.repo, self.recorder, "cable_loss", sid, None)
        self.assertEqual(ref_again.path, ref.path)
        self.assertEqual(len(list((self.root / "test_results" / "cable_loss").glob("*.json"))), 1)

        # 后状态且无 intent：只走 W 对账，拒绝重新首次发布
        fresh_db_root = self.root / "no-intent-case"
        fresh_root = fresh_db_root
        store2, repo2, runs_repo2, recorder2, _ = _ensure_run(fresh_root, run_id="20261227T010203Z_noint0001")
        sid2 = make_cable_task(store2, run_id="20261227T010203Z_noint0001")
        # 手工把 manifest 登记并把状态推进到 PENDING_DELIVERY（无 intent 行）
        from application.resume.formal_result_builder import build_formal_result

        plan = build_formal_result(store2.read_formal_publish_snapshot(sid2))
        saved = repo2.save_canonical_bytes("cable_loss", plan.measurement_id, plan.body, operation_id="manual")
        recorder2.complete_with_stage_result("cable_loss", saved)
        self.store2_dec = store2.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid2,
            expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
            target=TaskDeliveryStatus.PENDING_DELIVERY,
            facts=DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
        ))
        self.assertTrue(self.store2_dec.allowed)
        with self.assertRaises(FormalPublishError) as caught:
            publish_formal_result(store2, repo2, recorder2, "cable_loss", sid2, None)
        self.assertEqual(caught.exception.reason_code, "stage_not_publishable")
        self.assertEqual(store2.read_publish_intents(sid2), (), "后状态无 intent 时不得生成新 intent/第二结果")
        self.assertEqual(len(repo2.list_results("cable_loss")), 1)

    def test_source_round_failures_persist_unresolved_all_null_and_survive_restart(self):
        for mode, expected_reason in (
            ("conflict", "source_round_conflict"),
            ("incomplete_point", "missing_source_round"),
        ):
            with self.subTest(mode=mode):
                sub_root = self.root / mode
                store, repo, runs_repo, recorder, _ = _ensure_run(sub_root, run_id=RUN_ID)
                sid = make_cable_task(store, run_id=RUN_ID)
                raw = sqlite3.connect(str(store._path), isolation_level=None)
                try:
                    if mode == "conflict":
                        # 外部并发破坏：注入第二个 completed 非保护有效轮，使线损唯一完成轮冲突
                        raw.execute(
                            "INSERT INTO scan_rounds (stage_task_id, scan_round, status, started_at, ended_at, protection_triggered) "
                            "VALUES (?, 99, 'completed', ?, ?, 0)",
                            (sid, CREATED_AT, ROUND_ENDED),
                        )
                    else:
                        # 标记某一必需点 complete=0 → 有效点不完整
                        raw.execute(
                            "UPDATE points SET complete = 0 WHERE stage_task_id = ? AND scan_round = 2 AND path = 'path2'",
                            (sid,),
                        )
                finally:
                    raw.close()

                snap = store.read_formal_publish_snapshot(sid)
                self.assertIsNone(snap["source_rounds"])
                before_files = _formal_files(sub_root)
                with self.assertRaises(PublishIntentConflictError) as caught:
                    publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                self.assertEqual(caught.exception.reason_code, expected_reason)

                intents = store.read_publish_intents(sid)
                self.assertEqual(len(intents), 1)
                intent = intents[0]
                self.assertEqual(intent["status"], "unresolved")
                self.assertTrue(intent["reason"])
                for col in PRECOMPUTED_COLS:
                    self.assertIsNone(intent[col], f"{col} 应为 NULL（不得伪造 measurement_id/路径/摘要）")
                self.assertEqual(_formal_files(sub_root), before_files)
                self.assertFalse((sub_root / "test_results").exists() and list((sub_root / "test_results").rglob("*.json")))
                self.assertEqual(runs_repo.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.PENDING)
                self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)

                # 重启（重新打开 store 实例）后 unresolved 与 reason 保留且不回退
                reopened, repo_r, _, recorder_r, _ = _reopen_env(sub_root)
                rows = reopened.read_publish_intents(sid)
                self.assertEqual(rows[0]["status"], "unresolved")
                self.assertEqual(rows[0]["reason"], intent["reason"])
                with self.assertRaises(PublishIntentConflictError):
                    publish_formal_result(reopened, repo_r, recorder_r, "cable_loss", sid, None)
                self.assertEqual(reopened.read_publish_intents(sid)[0]["reason"], intent["reason"])
                self.assertEqual(_formal_files(sub_root), before_files)

    def test_builder_post_precompute_digest_conflict_keeps_real_precomputed_columns(self):
        sid = make_cable_task(self.store)
        snapshot = self.store.read_formal_publish_snapshot(sid)
        from application.resume.formal_result_builder import build_formal_result

        true_plan = build_formal_result(snapshot)
        # 传入与持久点不一致的 document → 预计算已产出真实 builder 列，随后因摘要不符 unresolved
        forged_doc = {
            "cable_losses": {
                "1.0": {"cable1": 99.0, "cable2": 99.0, "cable3": 99.0, "cable4": 99.0, "total_path1": 198.0, "total_path2": 198.0},
                "2.0": {"cable1": 99.0, "cable2": 99.0, "cable3": 99.0, "cable4": 99.0, "total_path1": 198.0, "total_path2": 198.0},
            }
        }
        before_files = _formal_files(self.root)
        intent, returned_plan = prepare_publish_intent(self.store, sid, forged_doc)
        self.assertEqual(intent["status"], "unresolved")
        self.assertEqual(intent["reason"], "publish_digest_conflict")
        self.assertIsNotNone(returned_plan)
        expected_values = {
            "measurement_id": true_plan.measurement_id,
            "result_path": f"test_results/cable_loss/{true_plan.measurement_id}.json",
            "staging_path": f"test_results/cable_loss/.resume_staging/{true_plan.measurement_id}.{intent['operation_id']}.tmp.json",
            "planned_sha256": true_plan.planned_sha256,
            "size_bytes": true_plan.size_bytes,
            "source_rounds": true_plan and intent["source_rounds"],
            "source_rounds_digest": true_plan.source_rounds_digest,
            "points_digest": true_plan.points_digest,
        }
        for col, val in expected_values.items():
            self.assertIsNotNone(intent[col], col)
            self.assertEqual(intent[col], val, col)
        self.assertEqual(intent["planned_sha256"], true_plan.planned_sha256)
        self.assertEqual(intent["measurement_id"], true_plan.measurement_id)
        # 八列跨重启不改写
        reopened, _, _, _, _ = _reopen_env(self.root)
        after = reopened.read_publish_intents(sid)[0]
        for col in PRECOMPUTED_COLS:
            self.assertEqual(after[col], intent[col])
        self.assertEqual(_formal_files(self.root), before_files)


# ---------------------------------------------------------------------------
# 2. 子进程 os._exit(7) 崩溃恢复矩阵
# ---------------------------------------------------------------------------


class SubprocessCrashRecoveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store, self.repo, self.runs_repo, self.recorder, self.layout = _ensure_run(self.root)

    def test_crash_after_intent_before_any_body_file(self):
        sid = make_cable_task(self.store)
        assert_crashes(self, _child_crash_at_phase, str(self.root), "r_branch_classified")

        # intent 已提交且元数据完整；阶段目录无正式结果、无 staging、manifest 未登记
        reopened, repo, _, recorder, _ = _reopen_env(self.root)
        intents = reopened.read_publish_intents(sid)
        self.assertEqual(len(intents), 1)
        intent = intents[0]
        self.assertEqual(intent["status"], "pending")
        for col in PRECOMPUTED_COLS:
            self.assertIsNotNone(intent[col], col)
        self.assertEqual(_formal_files(self.root), {})
        self.assertEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertNotEqual(
            self.runs_repo.load_manifest(RUN_ID).stage("cable_loss").status,
            StageStatus.COMPLETED,
        )

        # 重启取得新 store 实例后恢复：R3 重建、转正、登记、状态推进且只一份结果
        counting = _CountingRecorder(recorder)
        outcome = recover_publish_intent(reopened, repo, counting, "cable_loss", sid)
        self.assertTrue(outcome.success, outcome.reason)
        self.assertEqual(outcome.rule, "R3")
        self.assertEqual(outcome.reference.sha256, intent["planned_sha256"])
        self.assertEqual(outcome.reference.measurement_id, intent["measurement_id"])
        self.assertEqual(outcome.intent["status"], "registered")
        self.assertEqual(len(repo.list_results("cable_loss")), 1)
        self.assertEqual(counting.calls.__len__(), 1)
        self.assertEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)

    def test_crash_after_staging_written_recovers_via_r2_promoting_exact_bytes(self):
        sid = make_cable_task(self.store)
        assert_crashes(self, _child_crash_at_phase, str(self.root), "after_staging_written")

        reopened, repo, _, recorder, _ = _reopen_env(self.root)
        intent = reopened.read_publish_intents(sid)[0]
        staging_abs = repo.resolve_intent_staging_path("cable_loss", intent["staging_path"])
        self.assertTrue(staging_abs.is_file(), "暂存文件应已落盘")
        staging_bytes = staging_abs.read_bytes()
        self.assertEqual(hashlib.sha256(staging_bytes).hexdigest(), intent["planned_sha256"])
        self.assertEqual(_formal_files(self.root), {}, "暂存未转正前阶段目录不得有正式结果")
        self.assertEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)

        outcome = recover_publish_intent(reopened, repo, recorder, "cable_loss", sid)
        self.assertTrue(outcome.success, outcome.reason)
        self.assertEqual(outcome.rule, "R2")
        self.assertEqual(outcome.reference.path.read_bytes(), staging_bytes)
        self.assertFalse(staging_abs.exists(), "转正后暂存路径不应残留")
        self.assertEqual(outcome.intent["status"], "registered")
        self.assertEqual(outcome.reference.sha256, intent["planned_sha256"])
        self.assertEqual(outcome.reference.measurement_id, intent["measurement_id"])
        self.assertEqual(len(repo.list_results("cable_loss")), 1)
        self.assertEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)

    def test_crash_after_body_written_before_manifest_recovers_r1_without_rewrite(self):
        sid = make_cable_task(self.store)
        assert_crashes(self, _child_crash_at_phase, str(self.root), "after_result_file_written")

        reopened, repo, _, recorder, _ = _reopen_env(self.root)
        intent = reopened.read_publish_intents(sid)[0]
        target_abs = repo.resolve_intent_result_path("cable_loss", intent["result_path"])
        self.assertTrue(target_abs.is_file())
        before_bytes = target_abs.read_bytes()
        before_stat = target_abs.stat()
        self.assertNotEqual(
            self.runs_repo.load_manifest(RUN_ID).stage("cable_loss").status,
            StageStatus.COMPLETED,
        )
        self.assertEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)

        outcome = recover_publish_intent(reopened, repo, recorder, "cable_loss", sid)
        self.assertTrue(outcome.success, outcome.reason)
        self.assertEqual(outcome.rule, "R1")
        self.assertTrue(outcome.manifest_registered_now)
        after_stat = target_abs.stat()
        self.assertEqual(target_abs.read_bytes(), before_bytes)
        self.assertEqual(after_stat.st_mtime_ns, before_stat.st_mtime_ns, "R1 不得重写正文文件")
        self.assertEqual(after_stat.st_ino, before_stat.st_ino)
        self.assertEqual(outcome.intent["status"], "registered")
        self.assertEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)
        manifest = self.runs_repo.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.COMPLETED)
        pointer = self.runs_repo.read_run_json(RUN_ID, manifest.stage("cable_loss").result)
        self.assertEqual(pointer["sha256"], intent["planned_sha256"])

    def test_crash_after_manifest_before_status_recovers_via_w1_w6_or_r1(self):
        # 子 A：recover_publish_intent 恢复 → R1 幂等不重复写 manifest、补 PENDING_PUBLISH→PENDING_DELIVERY
        sid = make_cable_task(self.store)
        assert_crashes(self, _child_crash_at_phase, str(self.root), "after_manifest_registered")
        reopened, repo, runs_repo, recorder, _ = _reopen_env(self.root)
        manifest = runs_repo.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.COMPLETED)
        self.assertEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        manifest_bytes_before = runs_repo.layout(RUN_ID).manifest_path.read_bytes()
        mtime_before = runs_repo.layout(RUN_ID).manifest_path.stat().st_mtime_ns

        counting = _CountingRecorder(recorder)
        outcome = recover_publish_intent(reopened, repo, counting, "cable_loss", sid)
        self.assertTrue(outcome.success, outcome.reason)
        self.assertEqual(outcome.rule, "R1")
        self.assertFalse(outcome.manifest_registered_now)
        self.assertEqual(counting.calls, [], "manifest result 已登记时不重复登记")
        self.assertEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)
        self.assertNotEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)
        self.assertEqual(outcome.intent["status"], "registered")
        self.assertEqual(runs_repo.layout(RUN_ID).manifest_path.read_bytes(), manifest_bytes_before)
        self.assertEqual(runs_repo.layout(RUN_ID).manifest_path.stat().st_mtime_ns, mtime_before)

        # 子 B：另一独立容器，同样崩溃点后走 reconcile_publish_windows → W1 + W6
        root_b = self.root / "case-b"
        store_b, repo_b, runs_repo_b, recorder_b, _ = _ensure_run(root_b)
        sid_b = make_cable_task(store_b)
        assert_crashes(self, _child_crash_at_phase, str(root_b), "after_manifest_registered")
        reopened_b, repo_b, runs_repo_b, recorder_b, _ = _reopen_env(root_b)
        manifest_b_bytes = runs_repo_b.layout(RUN_ID).manifest_path.read_bytes()
        result_bytes_b = repo_b.resolve_intent_result_path("cable_loss", reopened_b.read_publish_intents(sid_b)[0]["result_path"]).read_bytes()

        outcome_b = reconcile_publish_windows(reopened_b, repo_b, recorder_b, "cable_loss", sid_b)
        self.assertTrue(outcome_b.success, outcome_b.reason)
        self.assertEqual(outcome_b.window, "W1")
        self.assertEqual(outcome_b.windows, ("W1", "W6"))
        self.assertNotIn("W7", outcome_b.windows)
        self.assertEqual(outcome_b.delivery_status, "PENDING_DELIVERY")
        self.assertEqual(outcome_b.intent["status"], "registered")
        self.assertEqual(runs_repo_b.layout(RUN_ID).manifest_path.read_bytes(), manifest_b_bytes)
        result_path_b = reopened_b.read_publish_intents(sid_b)[0]["result_path"]
        self.assertEqual(repo_b.resolve_intent_result_path("cable_loss", result_path_b).read_bytes(), result_bytes_b)


# ---------------------------------------------------------------------------
# 3. R1–R5 全分支（含子进程钩子、残留隔离、R5 非成功）
# ---------------------------------------------------------------------------


class RecoveryBranchesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_pure_classifier_r1_to_r5(self):
        sid = f"{RUN_ID}:cable_loss"
        mid = "cable_loss_" + "1" * 32
        body = b'{"status":"completed"}'
        sha = hashlib.sha256(body).hexdigest()
        import hashlib as hl

        sr_digest = hl.sha256(b'{"path1":{"1.0":1},"path2":{"1.0":1}}').hexdigest()
        from application.resume.formal_result_builder import compute_measurement_id

        real_mid = compute_measurement_id(sid, "cable_loss", sr_digest, "2" * 64)
        body = json.dumps({
            "cable_losses": {"1.0": {"cable1": 0.5, "cable2": 0.5, "cable3": 0.5, "cable4": 0.5, "total_path1": 1.0, "total_path2": 1.0}},
            "created_at": CREATED_AT, "measurement_id": real_mid, "measurement_type": "cable_loss",
            "run_id": RUN_ID, "schema_version": "1.0", "status": "completed",
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")
        plan_sha = hashlib.sha256(body).hexdigest()
        sr_text = '{"path1":{"1.0":1},"path2":{"1.0":1}}'
        intent = {
            "stage_task_id": sid, "run_id": RUN_ID, "measurement_type": "cable_loss",
            "stage": "cable_loss", "created_at": CREATED_AT, "schema_version": "1.0",
            "formal_status": "completed", "operation_id": "op-1", "status": "pending",
            "updated_at": CREATED_AT, "measurement_id": real_mid,
            "result_path": f"test_results/cable_loss/{real_mid}.json",
            "staging_path": f"test_results/cable_loss/.resume_staging/{real_mid}.op-1.tmp.json",
            "planned_sha256": plan_sha, "size_bytes": len(body), "source_rounds": sr_text,
            "source_rounds_digest": sr_digest, "points_digest": "2" * 64, "reason": None,
        }
        task = {
            "stage_task_id": sid, "run_id": RUN_ID, "stage": "cable_loss",
            "measurement_type": "cable_loss", "created_at": CREATED_AT,
            "formal_result_schema_version": "1.0", "formal_result_status": "completed",
        }
        base = dict(intent=intent, task=task, presence_exists=True, presence_retired=False)

        self.assertEqual(classify_recovery_branch(**base, result_bytes=body, staging_bytes=None).rule, "R1")
        self.assertEqual(classify_recovery_branch(**base, result_bytes=None, staging_bytes=body).rule, "R2")
        self.assertEqual(classify_recovery_branch(**base, result_bytes=None, staging_bytes=None).rule, "R3")
        self.assertEqual(classify_recovery_branch(**base, result_bytes=None, staging_bytes=b"partial").rule, "R4")
        # R5: 目标存在不同摘要 / 归属不明暂存 / 墓碑 / 已删 / 固定元数据冲突
        self.assertEqual(classify_recovery_branch(**base, result_bytes=b"other", staging_bytes=None).rule, "R5")
        self.assertEqual(classify_recovery_branch(**base, result_bytes=None, staging_bytes=b"other", staging_ownership_known=False).rule, "R5")
        self.assertEqual(classify_recovery_branch(**{**base, "presence_retired": True}, result_bytes=None, staging_bytes=None).rule, "R5")
        self.assertEqual(classify_recovery_branch(**{**base, "presence_exists": False}, result_bytes=None, staging_bytes=None).rule, "R5")
        bad_task = dict(task, created_at="2026-12-28T00:00:00Z")
        self.assertEqual(classify_recovery_branch(**{**base, "task": bad_task}, result_bytes=None, staging_bytes=None).rule, "R5")

    def test_r4_cleans_only_owned_staging_retains_orphans_and_registers_ledger(self):
        store, repo, runs_repo, recorder, _ = _ensure_run(self.root)
        sid = make_cable_task(store)
        intent, plan = prepare_publish_intent(store, sid, None)
        self.assertEqual(intent["status"], "pending")

        # 本 intent 损坏暂存
        staging_abs = repo.resolve_intent_staging_path("cable_loss", intent["staging_path"])
        staging_abs.parent.mkdir(parents=True, exist_ok=True)
        staging_abs.write_bytes(b"corrupted-partial-bytes")

        # 其它 intent 残留与未知孤立残留
        other_intent_residual = staging_abs.parent / f"{intent['measurement_id']}.foreign-op.tmp.json"
        other_intent_residual.write_bytes(b"other-op-data")
        unknown_residual = staging_abs.parent / "unknown-orphan.tmp.json"
        unknown_residual.write_bytes(b"unknown-data")

        ledger = []
        outcome = recover_publish_intent(
            store, repo, recorder, "cable_loss", sid,
            ledger_sink=lambda entry: ledger.append(dict(entry)),
        )
        self.assertTrue(outcome.success, outcome.reason)
        self.assertEqual(outcome.rule, "R4")
        self.assertEqual(outcome.reference.path.read_bytes(), plan.body)
        self.assertFalse(staging_abs.exists(), "本 intent 损坏暂存必须被清理")
        self.assertTrue(other_intent_residual.is_file(), "其它 operation_id 残留绝不能删除")
        self.assertTrue(unknown_residual.is_file(), "未知孤立残留绝不能删除")
        self.assertEqual(len(outcome.removed_staging), 1)
        self.assertEqual(set(outcome.retained_staging), {
            f"test_results/cable_loss/.resume_staging/{other_intent_residual.name}",
            "test_results/cable_loss/.resume_staging/unknown-orphan.tmp.json",
        })
        self.assertEqual(len(ledger), 2)
        self.assertTrue(all(e["reason"] == "orphan_staging_residual" and e["ledger_required"] for e in ledger))
        self.assertTrue(all(e["responsible"] and e["detection_entry"] and e["handling_step"] for e in ledger))

        # 正式列举不含 .resume_staging 残留
        self.assertEqual(len(repo.list_results("cable_loss")), 1)

    def test_r5_scenarios_preserve_unresolved_keep_status_no_overwrite_and_sibling_intact(self):
        for scenario in ("target_conflict", "foreign_staging_digest_mismatch_known_rebuild", "db_unrebuildable"):
            with self.subTest(scenario=scenario):
                sub_root = self.root / scenario
                store, repo, runs_repo, recorder, _ = _ensure_run(sub_root)
                sid = make_cable_task(store)
                driver_sid = make_driver_task(store, to_pending=False)
                # 兄弟有独立 intent 与任务行（MEASURING 无 intent）
                sibling_before = store.read_summary(driver_sid)
                sibling_rows_before = self._table_rows(sub_root, store._path, driver_sid)

                if scenario == "target_conflict":
                    # 先持久 pending intent
                    intent, plan = prepare_publish_intent(store, sid, None)
                    target = repo.resolve_intent_result_path("cable_loss", intent["result_path"])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(b"FOREIGN-EXISTING-CONTENT")
                    orphan = repo.resolve_intent_staging_path(
                        "cable_loss", f"test_results/cable_loss/.resume_staging/{intent['measurement_id']}.other-op.tmp.json"
                    )
                    orphan.parent.mkdir(parents=True, exist_ok=True)
                    orphan.write_bytes(b"FOREIGN-STAGING")
                elif scenario == "foreign_staging_digest_mismatch_known_rebuild":
                    # R4 归属明确但 builder 已不能重建（篡改持久点值使 builder 报 non_finite_number）
                    intent, plan = prepare_publish_intent(store, sid, None)
                    raw = sqlite3.connect(str(store._path), isolation_level=None)
                    try:
                        raw.execute(
                            "UPDATE points SET values_json = json_set(values_json, '$.loss_db', 1e999) WHERE stage_task_id = ? AND path = 'path1' AND scan_round = 2",
                            (sid,),
                        )
                        # SQLite json 不支持 Inf：直接改为字符串使 float 转换失败
                        raw.execute(
                            "UPDATE points SET values_json = replace(values_json, '\"loss_db\": ', '\"loss_db\": \"NaN\"') WHERE stage_task_id = ?",
                            (sid,),
                        )
                    finally:
                        raw.close()
                else:
                    intent, plan = prepare_publish_intent(store, sid, None)
                    raw = sqlite3.connect(str(store._path), isolation_level=None)
                    try:
                        raw.execute(
                            "DELETE FROM points WHERE stage_task_id = ? AND scan_round = 2 AND path = 'path2'",
                            (sid,),
                        )
                    finally:
                        raw.close()

                before_files = _formal_files(sub_root)
                ledger = []
                outcome = recover_publish_intent(
                    store, repo, recorder, "cable_loss", sid,
                    ledger_sink=lambda entry: ledger.append(dict(entry)),
                )
                self.assertFalse(outcome.success)
                self.assertEqual(outcome.rule, "R5")
                self.assertTrue(outcome.reason)
                self.assertTrue(ledger)
                stored_intents = store.read_publish_intents(sid)
                unresolved = [r for r in stored_intents if r["status"] == "unresolved"]
                self.assertTrue(unresolved, f"intent 必须持久为 unresolved，实际: {stored_intents}")
                self.assertTrue(unresolved[0]["reason"])

                # 目标交付状态保持 PENDING_PUBLISH（非 DELIVERED、未写成功）
                self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
                self.assertNotEqual(runs_repo.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.COMPLETED)
                if scenario == "target_conflict":
                    # 冲突目标不被覆盖、外部残留不被删除；非目标文件不变
                    after_files = _formal_files(sub_root)
                    self.assertEqual(after_files, before_files)
                    self.assertTrue(orphan.is_file())
                # 兄弟阶段状态、行、intent、正式目录全部不变
                self.assertEqual(store.read_summary(driver_sid).delivery_status, sibling_before.delivery_status)
                self.assertEqual(self._table_rows(sub_root, store._path, driver_sid), sibling_rows_before)
                self.assertEqual(store.read_publish_intents(driver_sid), ())
                self.assertFalse(list((sub_root / "test_results" / "driver_mapping").glob("*")) if (sub_root / "test_results" / "driver_mapping").exists() else [])

                # unresolved 跨重启不回退
                reopened, _, _, _, _ = _reopen_env(sub_root)
                r_un = [r for r in reopened.read_publish_intents(sid) if r["status"] == "unresolved"]
                self.assertTrue(r_un)
                self.assertEqual(r_un[0]["reason"], unresolved[0]["reason"])

    @staticmethod
    def _table_rows(root: Path, db_path: Path, sid: str):
        with closing(sqlite3.connect(str(db_path))) as raw:
            return tuple(
                raw.execute(f"SELECT * FROM {table} WHERE stage_task_id=? ORDER BY 1", (sid,)).fetchall()
                for table in TASK_SCOPED_TABLES if table != "publish_intents"
            )

    def test_r5_keeps_repairing_status_when_already_repairing(self):
        # 真实 pending intent 建好后目标文件被替换为不同摘要内容，同时任务已进入 REPAIRING → R5 保持 REPAIRING
        sub_root = self.root / "repair-r5"
        s2, r2, rr2, rec2, _ = _ensure_run(sub_root)
        sid2 = make_cable_task(s2)
        intent2, _ = prepare_publish_intent(s2, sid2, None)
        rec_out = recover_publish_intent(s2, r2, rec2, "cable_loss", sid2)
        self.assertTrue(rec_out.success)
        # 现在已 PENDING_DELIVERY，转为 REPAIRING
        dec = s2.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid2, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
            target=TaskDeliveryStatus.REPAIRING,
            facts=DeliveryFacts(formal_result_registered=True, completed_artifact_issue=True, explicit_repair=True),
            delivery_reason="repair-artifact",
        ))
        self.assertTrue(dec.allowed)
        # 把 intent 改回 pending 不可从 registered 直接改？mark_publish_intent 允许 pending? 改为直接用另一个未注册新 intent 场景：
        # 把目标文件破坏（覆盖不同内容需先 unlink）以触发 R5：
        res_path = r2.resolve_intent_result_path("cable_loss", intent2["result_path"])
        res_path.unlink()
        res_path.write_bytes(b"CORRUPTED-BODY")
        # intent2 已是 registered：recover_publish_intent 对目标冲突仍判 R5
        outcome = recover_publish_intent(s2, r2, rec2, "cable_loss", sid2)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.rule, "R5")
        self.assertEqual(s2.read_summary(sid2).delivery_status, TaskDeliveryStatus.REPAIRING)
        self.assertEqual(res_path.read_bytes(), b"CORRUPTED-BODY")

    def test_stage_result_not_recorded_is_only_shortcut_not_required_for_recovery(self):
        # 进程内 StageResultNotRecorded 未抛出（跨进程恢复）也能完整补齐登记
        store, repo, runs_repo, recorder, _ = _ensure_run(self.root)
        sid = make_cable_task(store)
        intent, plan = prepare_publish_intent(store, sid, None)
        # 直接写 staging 模拟进程外已落盘 staging
        repo.write_intent_staging("cable_loss", intent["staging_path"], plan.body)
        reopened, repo2, _, recorder2, _ = _reopen_env(self.root)
        outcome = recover_publish_intent(reopened, repo2, recorder2, "cable_loss", sid)
        self.assertTrue(outcome.success)
        self.assertEqual(outcome.rule, "R2")

    def test_child_subprocess_hook_covers_r1_r2_r3_r4_r5(self):
        # 为 5 个分支分别准备独立子容器并交给子进程执行 recover_publish_intent
        setups = {}
        for rule in ("R1", "R2", "R3", "R4", "R5"):
            sub_root = self.root / f"sub-{rule}"
            store, repo, runs_repo, recorder, _ = _ensure_run(sub_root)
            sid = make_cable_task(store)
            intent, plan = prepare_publish_intent(store, sid, None)
            if rule == "R1":
                target = repo.resolve_intent_result_path("cable_loss", intent["result_path"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(plan.body)
            elif rule == "R2":
                repo.write_intent_staging("cable_loss", intent["staging_path"], plan.body)
            elif rule == "R3":
                pass  # 无文件
            elif rule == "R4":
                repo.write_intent_staging("cable_loss", intent["staging_path"], b"partial-owned")
            elif rule == "R5":
                target = repo.resolve_intent_result_path("cable_loss", intent["result_path"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"CONFLICT-BYTES")
            setups[rule] = sub_root

        for rule, sub_root in setups.items():
            with self.subTest(rule=rule):
                sid = f"{RUN_ID}:cable_loss"
                assert_crashes(self, _child_recover_to_exit7, str(sub_root), rule, sid, "cable_loss", None)
                summary = json.loads((sub_root / f"child-outcome-{rule}.json").read_text(encoding="utf-8"))
                self.assertEqual(summary["rule"], rule, summary)
                if rule in ("R1", "R2", "R3", "R4"):
                    self.assertTrue(summary["success"], summary)
                    self.assertEqual(summary["intent_status"], "registered")
                    self.assertEqual(summary["delivery_status"], "PENDING_DELIVERY")
                    store, repo, _, _, _ = _reopen_env(sub_root)
                    self.assertEqual(len(repo.list_results("cable_loss")), 1)
                    self.assertEqual(summary["sha256"], store.read_publish_intents(sid)[0]["planned_sha256"])
                    self.assertEqual(summary["measurement_id"], store.read_publish_intents(sid)[0]["measurement_id"])
                else:
                    self.assertFalse(summary["success"], summary)
                    self.assertEqual(summary["intent_status"], "unresolved")
                    self.assertTrue(summary["intent_reason"])
                    self.assertEqual(summary["delivery_status"], "PENDING_PUBLISH")


# ---------------------------------------------------------------------------
# 4. W1–W7 跨存储对账（互斥矩阵、状态转换、幂等与兄弟隔离）
# ---------------------------------------------------------------------------


class ReconciliationWindowsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store, self.repo, self.runs_repo, self.recorder, self.layout = _ensure_run(self.root)

    def _published_task(self, stage="amplifier"):
        if stage == "amplifier":
            sid = make_amp_task(self.store)
        elif stage == "driver_mapping":
            sid = make_driver_task(self.store)
        else:
            sid = make_cable_task(self.store)
        counting = _CountingRecorder(self.recorder)
        ref, plan = publish_formal_result(
            self.store, self.repo, counting, stage, sid, None
        )
        return sid, ref, plan

    def _sibling_snapshot(self, sibling_sid: str):
        db = self.store._path
        with closing(sqlite3.connect(str(db))) as raw:
            task_rows = tuple(raw.execute(
                "SELECT * FROM stage_tasks WHERE stage_task_id=?", (sibling_sid,)
            ).fetchall())
            delivery_rows = tuple(raw.execute(
                "SELECT * FROM delivery_states WHERE stage_task_id=?", (sibling_sid,)
            ).fetchall())
        return (
            task_rows,
            delivery_rows,
            tuple(self.store.read_publish_intents(sibling_sid)),
            _formal_files(self.root),
        )

    def test_w1_manifest_registered_pending_publish_transitions_once_and_w6_marks_intent(self):
        # 构造 manifest result 已登记 + 任务仍 PENDING_PUBLISH + intent 仍 pending 的场景
        sub_root = self.root / "w1"
        store, repo, runs_repo, recorder, _ = _ensure_run(sub_root)
        sid = make_cable_task(store)
        from application.resume.formal_result_builder import build_formal_result

        plan = build_formal_result(store.read_formal_publish_snapshot(sid))
        saved = repo.save_canonical_bytes("cable_loss", plan.measurement_id, plan.body, operation_id="w1-op")
        recorder.complete_with_stage_result("cable_loss", saved)
        intent_row = dict({
            "stage_task_id": sid, "run_id": RUN_ID, "measurement_type": "cable_loss",
            "stage": "cable_loss", "created_at": CREATED_AT, "schema_version": "1.0",
            "formal_status": "completed", "operation_id": "w1-intent", "status": "pending",
            "updated_at": CREATED_AT, "measurement_id": plan.measurement_id,
            "result_path": f"test_results/cable_loss/{plan.measurement_id}.json",
            "staging_path": f"test_results/cable_loss/.resume_staging/{plan.measurement_id}.w1-intent.tmp.json",
            "planned_sha256": plan.planned_sha256, "size_bytes": plan.size_bytes,
            "source_rounds": json.dumps(plan.source_rounds, sort_keys=True, separators=(",", ":")),
            "source_rounds_digest": plan.source_rounds_digest, "points_digest": plan.points_digest,
            "reason": None,
        })
        # intent source_rounds 必须 canonical JSON
        from application.resume.formal_result_builder import canonical_json_bytes

        intent_row["source_rounds"] = canonical_json_bytes(plan.source_rounds).decode("utf-8")
        store.create_publish_intent(intent_row)
        # 兄弟线损无关、驱放兄弟作隔离观测
        driver_sid = make_driver_task(store, to_pending=False)
        sib_before = self._sibling_snapshot(driver_sid)

        counting = _CountingRecorder(recorder)
        outcome = reconcile_publish_windows(store, repo, counting, "cable_loss", sid)
        self.assertTrue(outcome.success, outcome)
        self.assertEqual(outcome.window, "W1")
        self.assertEqual(outcome.windows, ("W1", "W6"))
        self.assertEqual(outcome.delivery_status, "PENDING_DELIVERY")
        self.assertEqual(outcome.intent["status"], "registered")
        self.assertEqual(counting.calls, [], "W1 不得重复写 manifest result 登记")
        self.assertEqual(self._sibling_snapshot(driver_sid), sib_before)

        # 幂等再跑：进入 CONSISTENT 或 W4? 此时 PENDING_DELIVERY 无 artifacts → W4（正常推进），不重复写结果
        ref_before = {p: p.read_bytes() for p in (sub_root / "test_results" / "cable_loss").glob("*.json")}
        outcome2 = reconcile_publish_windows(store, repo, counting, "cable_loss", sid)
        self.assertIn(outcome2.window, ("W2", "W4"))
        self.assertNotEqual(outcome2.window, "W7")
        self.assertEqual({p: p.read_bytes() for p in (sub_root / "test_results" / "cable_loss").glob("*.json")}, ref_before)

    def test_w2_pending_delivery_with_failed_artifact_goes_delivery_failed_not_w7_and_retry_rules(self):
        sid, ref, _ = self._published_task("amplifier")
        manifest = self.runs_repo.load_manifest(RUN_ID)
        source_result = manifest.stage("amplifier").result
        # CSV failed，REPORT pending → W2 转 DELIVERY_FAILED
        _set_artifacts(self.runs_repo, RUN_ID, (
            ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.FAILED, source_result=source_result, error="csv write failed"),
            ArtifactRecord(kind=ArtifactKind.REPORT, status=ArtifactStatus.PENDING, source_result=source_result),
        ))
        outcome = reconcile_publish_windows(self.store, self.repo, self.recorder, "amplifier", sid)
        self.assertEqual(outcome.window, "W2")
        self.assertNotIn("W7", outcome.windows)
        self.assertEqual(outcome.delivery_status, "DELIVERY_FAILED")
        self.assertNotEqual(outcome.delivery_status, "REPAIRING")
        self.assertNotEqual(outcome.intent["status"], "unresolved", "W2 不得写 intent unresolved")
        with closing(sqlite3.connect(str(self.store._path))) as raw:
            reason = raw.execute("SELECT delivery_reason FROM stage_tasks WHERE stage_task_id=?", (sid,)).fetchone()[0]
            self.assertTrue(reason)

        # DELIVERY_FAILED 且确有 failed 事实 → 再次对账保持 DELIVERY_FAILED，不落 W7，不转 REPAIRING
        again = reconcile_publish_windows(self.store, self.repo, self.recorder, "amplifier", sid)
        self.assertEqual(again.window, "W2")
        self.assertNotIn("W7", again.windows)
        self.assertEqual(again.delivery_status, "DELIVERY_FAILED")

        # 显式 retry_failed：DELIVERY_FAILED→PENDING_DELIVERY（facts 必须 explicit_retry_failed=True），失败回 DELIVERY_FAILED 不转 REPAIRING
        dec = self.store.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid, expected_current=TaskDeliveryStatus.DELIVERY_FAILED,
            target=TaskDeliveryStatus.PENDING_DELIVERY,
            facts=DeliveryFacts(explicit_retry_failed=True),
        ))
        self.assertTrue(dec.allowed)
        # retry 失败：DELIVERY_FAILED→DELIVERY_FAILED（需 explicit_retry_failed + retry_failed_before_leaving + reason）
        self.store.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
            target=TaskDeliveryStatus.DELIVERY_FAILED,
            facts=DeliveryFacts(manifest_failed_artifact=True, delivery_failure=True),
        ))
        # 回到 DELIVERY_FAILED 后再验证 PENDING_DELIVERY + failed 不会被误判 W7
        self.store.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid, expected_current=TaskDeliveryStatus.DELIVERY_FAILED,
            target=TaskDeliveryStatus.PENDING_DELIVERY,
            facts=DeliveryFacts(explicit_retry_failed=True),
        ))
        self.assertEqual(self.store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)
        outcome_p = reconcile_publish_windows(self.store, self.repo, self.recorder, "amplifier", sid)
        self.assertEqual(outcome_p.window, "W2")
        self.assertEqual(outcome_p.delivery_status, "DELIVERY_FAILED")

        # PENDING_DELIVERY + 仅 pending/已核对 completed 产物 → W2 保持 PENDING_DELIVERY
        sub2 = self.root / "w2-keep"
        store2, repo2, runs2, rec2, _ = _ensure_run(sub2, run_id="20261227T020203Z_w2keep001")
        sid_k = make_amp_task(store2, run_id="20261227T020203Z_w2keep001")
        publish_formal_result(store2, repo2, rec2, "amplifier", sid_k, None)
        m2 = runs2.load_manifest("20261227T020203Z_w2keep001")
        sr2 = m2.stage("amplifier").result
        comp = _write_real_artifacts(runs2, "20261227T020203Z_w2keep001", sr2, "amplifier")
        _set_artifacts(runs2, "20261227T020203Z_w2keep001", (
            comp[0],
            ArtifactRecord(kind=ArtifactKind.REPORT, status=ArtifactStatus.PENDING, source_result=sr2),
        ))
        ok2 = reconcile_publish_windows(store2, repo2, rec2, "amplifier", sid_k)
        self.assertEqual(ok2.window, "W2")
        self.assertEqual(ok2.delivery_status, "PENDING_DELIVERY")
        self.assertTrue(ok2.success)

    def test_w3_both_completed_verified_delivered_and_missing_file_repairing(self):
        sid, ref, _ = self._published_task("amplifier")
        manifest = self.runs_repo.load_manifest(RUN_ID)
        sr = manifest.stage("amplifier").result
        completed = _write_real_artifacts(self.runs_repo, RUN_ID, sr, "amplifier")
        _set_artifacts(self.runs_repo, RUN_ID, completed)

        outcome = reconcile_publish_windows(self.store, self.repo, self.recorder, "amplifier", sid)
        self.assertEqual(outcome.window, "W3")
        self.assertNotIn("W7", outcome.windows)
        self.assertTrue(outcome.success)
        self.assertEqual(outcome.delivery_status, "DELIVERED")

        # completed 记录但产物文件缺失 → W3 走 PENDING_PUBLISH? 不，PENDING_DELIVERY→REPAIRING + reason
        sub2 = self.root / "w3-missing"
        store2, repo2, runs2, rec2, _ = _ensure_run(sub2, run_id="20261227T020203Z_w3miss001")
        sid2 = make_amp_task(store2, run_id="20261227T020203Z_w3miss001")
        publish_formal_result(store2, repo2, rec2, "amplifier", sid2, None)
        m2 = runs2.load_manifest("20261227T020203Z_w3miss001")
        sr2 = m2.stage("amplifier").result
        completed2 = _write_real_artifacts(runs2, "20261227T020203Z_w3miss001", sr2, "amplifier")
        # 删除其中一个文件，另一个保留
        (runs2.layout("20261227T020203Z_w3miss001").run_directory / completed2[1].path).unlink()
        _set_artifacts(runs2, "20261227T020203Z_w3miss001", completed2)

        outcome2 = reconcile_publish_windows(store2, repo2, rec2, "amplifier", sid2)
        self.assertEqual(outcome2.window, "W3")
        self.assertNotIn("W7", outcome2.windows)
        self.assertEqual(outcome2.delivery_status, "REPAIRING")
        with closing(sqlite3.connect(str(store2._path))) as raw:
            reason = raw.execute("SELECT delivery_reason FROM stage_tasks WHERE stage_task_id=?", (sid2,)).fetchone()[0]
            self.assertTrue(reason)

    def test_w4_initializes_missing_pending_records_in_fixed_order_without_overwriting(self):
        sid, ref, _ = self._published_task("amplifier")
        self.assertEqual(self.runs_repo.load_manifest(RUN_ID).artifacts, ())
        outcome = reconcile_publish_windows(self.store, self.repo, self.recorder, "amplifier", sid)
        self.assertEqual(outcome.window, "W4")
        self.assertNotIn("W7", outcome.windows)
        self.assertTrue(outcome.manifest_initialized)
        self.assertEqual(outcome.delivery_status, "PENDING_DELIVERY")
        manifest = self.runs_repo.load_manifest(RUN_ID)
        self.assertEqual([r.kind for r in manifest.artifacts], [ArtifactKind.CSV, ArtifactKind.REPORT])
        self.assertTrue(all(r.status is ArtifactStatus.PENDING for r in manifest.artifacts))
        # 再次对账：已有记录不归 W4（归 W2 保持 PENDING_DELIVERY）
        again = reconcile_publish_windows(self.store, self.repo, self.recorder, "amplifier", sid)
        self.assertNotEqual(again.window, "W4")
        self.assertNotEqual(again.window, "W7")
        self.assertEqual(again.window, "W2")
        self.assertEqual(len(self.runs_repo.load_manifest(RUN_ID).artifacts), 2)

    def test_w5_repairing_completed_verified_delivered_and_digest_mismatch_stays_w5(self):
        # 构造 REPAIRING + 两 artifact completed 且文件核对通过 → DELIVERED
        sid, ref, _ = self._published_task("amplifier")
        manifest = self.runs_repo.load_manifest(RUN_ID)
        sr = manifest.stage("amplifier").result
        completed = _write_real_artifacts(self.runs_repo, RUN_ID, sr, "amplifier")
        # 先写错 sha 的 completed 记录再触发 W3 进 REPAIRING？写真实文件并登记正确记录，然后手动经合法转换进 REPAIRING：
        _set_artifacts(self.runs_repo, RUN_ID, completed)
        dec = self.store.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
            target=TaskDeliveryStatus.REPAIRING,
            facts=DeliveryFacts(formal_result_registered=True, completed_artifact_issue=True, explicit_repair=True),
            delivery_reason="manual-repair",
        ))
        self.assertTrue(dec.allowed)
        ok = reconcile_publish_windows(self.store, self.repo, self.recorder, "amplifier", sid)
        self.assertEqual(ok.window, "W5")
        self.assertNotIn("W7", ok.windows)
        self.assertTrue(ok.success)
        self.assertEqual(ok.delivery_status, "DELIVERED")

        # 摘要失败（篡改磁盘产物文件）→ REPAIRING→REPAIRING + reason，仍归 W5 不落 W7
        sub2 = self.root / "w5-bad"
        store2, repo2, runs2, rec2, _ = _ensure_run(sub2, run_id="20261227T020203Z_w5bad0001")
        sid2 = make_amp_task(store2, run_id="20261227T020203Z_w5bad0001")
        publish_formal_result(store2, repo2, rec2, "amplifier", sid2, None)
        m2 = runs2.load_manifest("20261227T020203Z_w5bad0001")
        sr2 = m2.stage("amplifier").result
        comp2 = _write_real_artifacts(runs2, "20261227T020203Z_w5bad0001", sr2, "amplifier")
        _set_artifacts(runs2, "20261227T020203Z_w5bad0001", comp2)
        dec2 = store2.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid2, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
            target=TaskDeliveryStatus.REPAIRING,
            facts=DeliveryFacts(formal_result_registered=True, completed_artifact_issue=True, explicit_repair=True),
            delivery_reason="repair-start",
        ))
        self.assertTrue(dec2.allowed)
        (runs2.layout("20261227T020203Z_w5bad0001").run_directory / comp2[0].path).write_bytes(b"corrupted artifact content")
        bad = reconcile_publish_windows(store2, repo2, rec2, "amplifier", sid2)
        self.assertEqual(bad.window, "W5")
        self.assertNotIn("W7", bad.windows)
        self.assertFalse(bad.success)
        self.assertEqual(bad.delivery_status, "REPAIRING")
        self.assertEqual(bad.reason, "repair_artifact_digest_mismatch")
        with closing(sqlite3.connect(str(store2._path))) as raw:
            reason = raw.execute("SELECT delivery_reason FROM stage_tasks WHERE stage_task_id=?", (sid2,)).fetchone()[0]
            self.assertEqual(reason, "repair_artifact_digest_mismatch")
        # 重启后仍为本次失败 reason（非旧值 "repair-start"）
        store2_re, repo2_re, runs2_re, rec2_re, _ = _reopen_env(
            sub2, run_id="20261227T020203Z_w5bad0001"
        )
        with closing(sqlite3.connect(str(store2_re._path))) as raw:
            reason_re = raw.execute(
                "SELECT delivery_reason FROM stage_tasks WHERE stage_task_id=?", (sid2,)
            ).fetchone()[0]
        self.assertEqual(reason_re, "repair_artifact_digest_mismatch")

    def test_w6_only_overlays_w1_w5_and_never_w7(self):
        # W7 事实（DELIVERY_FAILED 无 failed artifact）+ manifest registered + intent pending → 仍 W7、不回写 intent registered
        sid, ref, _ = self._published_task("amplifier")
        # 用 store 转 DELIVERY_FAILED（合法要求 facts 而非真实 manifest failed artifact，模拟事实与 manifest 矛盾）
        dec = self.store.transition_delivery_status(DeliveryTransitionRequest(
            stage_task_id=sid, expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
            target=TaskDeliveryStatus.DELIVERY_FAILED,
            facts=DeliveryFacts(manifest_failed_artifact=True, delivery_failure=True),
        ))
        self.assertTrue(dec.allowed)
        # manifest 当前没有任何 failed 产物 → W7
        status_before = self.store.read_summary(sid).delivery_status
        outcome = reconcile_publish_windows(self.store, self.repo, self.recorder, "amplifier", sid)
        self.assertEqual(outcome.window, "W7")
        self.assertEqual(outcome.windows, ("W7",))
        self.assertFalse(outcome.decision.w6_applied)
        self.assertFalse(outcome.success)
        self.assertEqual(outcome.delivery_status, "DELIVERY_FAILED")
        self.assertEqual(self.store.read_summary(sid).delivery_status, status_before)
        self.assertEqual(outcome.intent["status"], "unresolved")
        self.assertTrue(outcome.intent["reason"])
        # 登记检测入口与责任处理步骤
        self.assertTrue(outcome.ledger_entries)
        entry = outcome.ledger_entries[0]
        self.assertEqual(entry["detection_entry"], "application.resume.formal_publish_intent")
        self.assertEqual(entry["handling_step"], "S4.2")
        self.assertTrue(entry["responsible"])

        # CONTINUE_R：PENDING_PUBLISH 且 manifest result 未登记 + pending intent → CONTINUE_R 续发
        sub2 = self.root / "cont-r"
        store2, repo2, runs2, rec2, _ = _ensure_run(sub2, run_id="20261227T020203Z_contr00001")
        sid2 = make_cable_task(store2, run_id="20261227T020203Z_contr00001")
        prepare_publish_intent(store2, sid2, None)
        out_c = reconcile_publish_windows(store2, repo2, rec2, "cable_loss", sid2)
        self.assertEqual(out_c.window, "CONTINUE_R")
        self.assertTrue(out_c.success)
        self.assertEqual(out_c.delivery_status, "PENDING_DELIVERY")
        self.assertNotIn("W6", out_c.windows)
        self.assertEqual(len(repo2.list_results("cable_loss")), 1)

    def test_w7_conflict_facts_preserve_status_intent_unresolved_no_files_and_sibling_intact(self):
        cases = (
            ("delivered_with_pending_artifacts", TaskDeliveryStatus.DELIVERED, "artifacts_pending"),
            ("pending_delivery_no_result", TaskDeliveryStatus.PENDING_DELIVERY, "no_result"),
            ("delivery_failed_no_result", TaskDeliveryStatus.DELIVERY_FAILED, "no_result"),
            ("repairing_no_result", TaskDeliveryStatus.REPAIRING, "no_result"),
            ("pending_publish_with_artifacts", TaskDeliveryStatus.PENDING_PUBLISH, "artifacts_on_pp"),
        )
        for label, target_status, flavor in cases:
            with self.subTest(case=label):
                sub_root = self.root / label
                store, repo, runs_repo, recorder, _ = _ensure_run(sub_root)
                # 用 amplifier 以便写 CSV/REPORT 产物
                sid = make_amp_task(store)
                sibling_sid = make_cable_task(store)
                if target_status is TaskDeliveryStatus.PENDING_PUBLISH:
                    # 保持 PENDING_PUBLISH，只挂交付产物事实 → W7（归 W1 但已有产物事实落 W7）
                    manifest = runs_repo.load_manifest(RUN_ID)
                    sr = "results/amplifier_measurement.json"
                    # 手动插入 pending 产物记录（不动 manifest result）
                    _set_artifacts(runs_repo, RUN_ID, (
                        ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.PENDING, source_result=sr),
                    ))
                else:
                    raw = sqlite3.connect(str(store._path), isolation_level=None)
                    try:
                        raw.execute("UPDATE stage_tasks SET delivery_status=? WHERE stage_task_id=?", (target_status.value, sid))
                    finally:
                        raw.close()
                    if flavor == "artifacts_pending":
                        from application.resume.formal_result_builder import build_formal_result

                        plan = build_formal_result(store.read_formal_publish_snapshot(sid))
                        saved = repo.save_canonical_bytes("amplifier", plan.measurement_id, plan.body, operation_id="w7-del")
                        recorder.complete_with_stage_result("amplifier", saved, result_path=AMPLIFIER_RESULT_PATH)
                        sr = runs_repo.load_manifest(RUN_ID).stage("amplifier").result
                        _set_artifacts(runs_repo, RUN_ID, (
                            ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.PENDING, source_result=sr),
                            ArtifactRecord(kind=ArtifactKind.REPORT, status=ArtifactStatus.PENDING, source_result=sr),
                        ))

                sib_before = (
                    store.read_summary(sibling_sid).delivery_status,
                    tuple(store.read_publish_intents(sibling_sid)),
                    self._rows_of(sub_root, store._path, sibling_sid),
                )
                before_formal = _formal_files(sub_root)
                ledger = []
                outcome = reconcile_publish_windows(
                    store, repo, recorder, "amplifier", sid,
                    ledger_sink=lambda e: ledger.append(dict(e)),
                )
                self.assertFalse(outcome.success)
                self.assertEqual(outcome.window, "W7")
                self.assertEqual(outcome.windows, ("W7",))
                self.assertEqual(outcome.delivery_status, target_status.value)
                self.assertNotEqual(outcome.delivery_status, "DELIVERED" if target_status is not TaskDeliveryStatus.DELIVERED else "X")
                self.assertIsNotNone(outcome.intent)
                self.assertEqual(outcome.intent["status"], "unresolved")
                self.assertTrue(outcome.intent["reason"])
                self.assertTrue(ledger)
                self.assertEqual(_formal_files(sub_root), before_formal)
                # 兄弟阶段逐项不变
                self.assertEqual(store.read_summary(sibling_sid).delivery_status, sib_before[0])
                self.assertEqual(tuple(store.read_publish_intents(sibling_sid)), sib_before[1])
                self.assertEqual(self._rows_of(sub_root, store._path, sibling_sid), sib_before[2])
                # 兄弟正式结果未被破坏（仍在）
                self.assertEqual(len(repo.list_results("cable_loss")), len([k for k in before_formal if k.startswith("cable_loss/")]))

                # 重启后 unresolved 保留、再 reconcile 不回退为 registered
                reopened, repo_r, _, rec_r, _ = _reopen_env(sub_root)
                before_reason = [r["reason"] for r in reopened.read_publish_intents(sid) if r["status"] == "unresolved"][0]
                out2 = reconcile_publish_windows(reopened, repo_r, rec_r, "amplifier", sid)
                self.assertEqual(out2.window, "W7")
                self.assertEqual(out2.delivery_status, target_status.value)
                unresolved_rows = [r for r in reopened.read_publish_intents(sid) if r["status"] == "unresolved"]
                self.assertTrue(unresolved_rows)
                self.assertEqual(unresolved_rows[0]["reason"], before_reason)

    @staticmethod
    def _rows_of(root: Path, db_path: Path, sid: str):
        with closing(sqlite3.connect(str(db_path))) as raw:
            return tuple(
                tuple(raw.execute(f"SELECT * FROM {table} WHERE stage_task_id=?", (sid,)).fetchall())
                for table in TASK_SCOPED_TABLES if table != "publish_intents"
            )

    def test_pure_window_matrix_w7_mutual_exclusion_and_unknown_states(self):
        base = dict(
            stage_task_id=f"{RUN_ID}:amplifier", delivery_status="PENDING_DELIVERY",
            intent_present=True, intent_status="pending",
            manifest_has_result=True, manifest_registered=True,
        )
        # PENDING_DELIVERY + manifest failed → W2 而非 W7
        d = classify_reconciliation_window(ReconciliationFacts(**{**base, "csv_status": "failed", "report_status": "pending"}))
        self.assertEqual(d.window, "W2")
        self.assertNotIn("W7", d.windows)
        # DELIVERY_FAILED + 无 failed → W7
        d2 = classify_reconciliation_window(ReconciliationFacts(**{**base, "delivery_status": "DELIVERY_FAILED", "csv_status": "pending", "report_status": "pending"}))
        self.assertEqual(d2.window, "W7")
        # 未知状态、未知产物状态、固定元数据不一致 → W7 且 w6_applied=False
        for override in (
            {"delivery_status": "BOGUS_STATUS"},
            {"csv_status": "weird_status", "report_status": "pending"},
            {"fixed_metadata_valid": False, "csv_status": "completed", "report_status": "completed", "completed_files_verified": True},
            {"intent_metadata_valid": False},
        ):
            dec = classify_reconciliation_window(ReconciliationFacts(**{**base, **override}))
            self.assertEqual(dec.window, "W7", override)
            self.assertFalse(dec.w6_applied)
            self.assertEqual(dec.windows, ("W7",))

    def test_retired_and_deleted_identity_refuses_publish_recovery_and_reconcile(self):
        # 1) 真实未完成 MEASURING 任务退役后产生墓碑（不能存在未意图/不能已满足测量完成）
        sid_meas = _create_task(self.store, RUN_ID, "driver_mapping", frequencies=(1.0,), targets=(-10.0,))
        self.store.retire_unfinished_task(sid_meas)
        tomb_before = self._tombstone_row(sid_meas)
        ledger = []
        for action in (
            lambda: publish_formal_result(self.store, self.repo, self.recorder, "driver_mapping", sid_meas, None),
        ):
            with self.assertRaises(FormalPublishError) as caught:
                action()
            self.assertEqual(caught.exception.reason_code, "stage_task_retired")
        rec = recover_publish_intent(self.store, self.repo, self.recorder, "driver_mapping", sid_meas, ledger_sink=lambda e: ledger.append(e))
        self.assertFalse(rec.success)
        self.assertEqual(rec.reason, "stage_task_retired")
        w = reconcile_publish_windows(self.store, self.repo, self.recorder, "driver_mapping", sid_meas)
        self.assertFalse(w.success)
        self.assertEqual(w.window, "W7")
        self.assertEqual(w.reason, "stage_task_retired")
        self.assertFalse(self.store.read_publish_intents(sid_meas), "已墓碑/已删任务不得写入新 intent 行")
        self.assertFalse((self.root / "test_results").exists() and list((self.root / "test_results" / "driver_mapping").glob("*.json")))
        self.assertEqual(self._tombstone_row(sid_meas), tomb_before, "墓碑行不得被修改")
        self.assertEqual(self.runs_repo.load_manifest(RUN_ID).stage("driver_mapping").status, StageStatus.PENDING)

        # 2) 已有 pending intent 后外部删除行（模拟管理员直接删行）→ recover 判 R5 且不写 registered
        sub_root = self.root / "deleted-with-intent"
        store2, repo2, runs_repo2, rec2, _ = _ensure_run(sub_root)
        sid2 = make_amp_task(store2)
        prepare_publish_intent(store2, sid2, None)
        with closing(sqlite3.connect(str(store2._path), isolation_level=None)) as raw:
            raw.execute("PRAGMA foreign_keys = ON")
            for table in reversed(TASK_SCOPED_TABLES):
                raw.execute(f"DELETE FROM {table} WHERE stage_task_id=?", (sid2,))
        outcome2 = recover_publish_intent(store2, repo2, rec2, "amplifier", sid2)
        self.assertFalse(outcome2.success)
        self.assertEqual(outcome2.rule, "R5")
        self.assertFalse(store2.read_stage_task_presence(sid2)["exists"])
        self.assertEqual(repo2.list_results("amplifier"), ())
        self.assertNotEqual(runs_repo2.load_manifest(RUN_ID).stage("amplifier").status, StageStatus.COMPLETED)

    def _tombstone_row(self, sid: str):
        with closing(sqlite3.connect(str(self.store._path))) as raw:
            return raw.execute("SELECT * FROM retired_stage_task_ids WHERE stage_task_id=?", (sid,)).fetchone()


# ---------------------------------------------------------------------------
# 5. L3 审查 B1–B6 阻断项真实持久回归
# ---------------------------------------------------------------------------


def _raw_task_status_and_reason(db_path: Path, sid: str):
    with closing(sqlite3.connect(str(db_path))) as raw:
        return raw.execute(
            "SELECT delivery_status, delivery_reason FROM stage_tasks WHERE stage_task_id=?",
            (sid,),
        ).fetchone()


def _db_files_snapshot(db_path: Path) -> dict[str, tuple[bool, str | None]]:
    snap: dict[str, tuple[bool, str | None]] = {}
    for path in (
        db_path,
        db_path.with_name(db_path.name + "-wal"),
        db_path.with_name(db_path.name + "-shm"),
    ):
        snap[path.name] = (
            path.exists(),
            hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None,
        )
    return snap


def _complete_cable_task(store: SqliteResumeStore, run_id: str, freqs=(1.0, 2.0)) -> str:
    """创建双路径完整闭合线损任务并转入 ``PENDING_PUBLISH``（复用模块夹具）。"""
    return make_cable_task(store, run_id=run_id, frequencies=freqs, to_pending=True)


class S41L3ReworkBlockerRegressionTests(unittest.TestCase):
    """B1–B6 独立审查阻断解除条件的真实 SQLite/manifest/文件/重启回归。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _pending_cable_env(self, subname: str, run_id: str):
        root = self.root / subname
        store, repo, runs_repo, recorder, _ = _ensure_run(root, run_id=run_id)
        sid = _complete_cable_task(store, run_id)
        intent, plan = prepare_publish_intent(store, sid, None)
        self.assertEqual(intent["status"], "pending", intent)
        self.assertIsNotNone(plan)
        return root, store, repo, runs_repo, recorder, sid, intent, plan

    # -- B1：W7 固定元数据/公式冲突不再自我击败 ------------------------------

    def test_b1_w7_metadata_and_formula_conflicts_persist_unresolved_across_restart(self):
        for idx, field in enumerate(
            ("created_at", "result_path", "measurement_id", "source_rounds_digest")
        ):
            with self.subTest(db_field=field):
                run_id = f"20261227T051000Z_b1db{idx:03d}"
                root, store, repo, runs_repo, recorder, sid, intent, _ = self._pending_cable_env(
                    f"b1-db-{field}", run_id
                )
                # 通过真实 SQL 篡改库内已有 pending 行的固定元数据或公式字段（仍满足 DDL CHECK），
                # 确保测试库内持久行本身冲突。
                tamper_sql = {
                    "created_at": "UPDATE publish_intents SET created_at='2026-12-27T09:59:59Z' WHERE stage_task_id=?",
                    "result_path": "UPDATE publish_intents SET result_path='test_results/cable_loss/wrong-id.json' WHERE stage_task_id=?",
                    "measurement_id": "UPDATE publish_intents SET measurement_id='cable_loss_' || substr(lower(hex(randomblob(16))),1,32) WHERE stage_task_id=?",
                    "source_rounds_digest": "UPDATE publish_intents SET source_rounds_digest=? WHERE stage_task_id=?",
                }[field]
                with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
                    raw.execute("PRAGMA foreign_keys = ON")
                    if field == "source_rounds_digest":
                        raw.execute(tamper_sql, ("f" * 64, sid))
                    else:
                        raw.execute(tamper_sql, (sid,))

                db_before = tuple(
                    row for row in store.read_publish_intents(sid)
                )[0]
                status_before = store.read_summary(sid).delivery_status
                files_before = _formal_files(root)
                manifest_before = Path(runs_repo.layout(run_id).manifest_path).read_bytes()
                ledger: list = []

                outcome = reconcile_publish_windows(
                    store, repo, recorder, "cable_loss", sid,
                    ledger_sink=lambda e: ledger.append(dict(e)),
                )
                self.assertFalse(outcome.success, outcome)
                self.assertEqual(outcome.window, "W7")
                self.assertEqual(outcome.windows, ("W7",))
                self.assertFalse(outcome.decision.w6_applied)
                self.assertEqual(outcome.delivery_status, status_before.value)
                self.assertTrue(outcome.ledger_entries)
                self.assertEqual(len(ledger), len(outcome.ledger_entries))
                self.assertTrue(outcome.intent["reason"])
                self.assertEqual(outcome.intent["status"], "unresolved")
                # 保留库内八列真实原值不变（不回填猜测值、不改写冲突值）。
                for col in PRECOMPUTED_COLS:
                    self.assertEqual(outcome.intent[col], db_before[col], col)
                self.assertEqual(store.read_summary(sid).delivery_status, status_before)
                self.assertEqual(_formal_files(root), files_before)
                self.assertEqual(
                    Path(runs_repo.layout(run_id).manifest_path).read_bytes(), manifest_before
                )

                # 重启后仍为 unresolved、八列原值保持、再次对账不回退。
                reopened, repo_r, _, rec_r, _ = _reopen_env(root, run_id=run_id)
                rows_after = reopened.read_publish_intents(sid)
                self.assertEqual(len(rows_after), 1)
                self.assertEqual(rows_after[0]["status"], "unresolved")
                self.assertTrue(rows_after[0]["reason"])
                for col in PRECOMPUTED_COLS:
                    self.assertEqual(rows_after[0][col], db_before[col], col)
                again = reconcile_publish_windows(reopened, repo_r, rec_r, "cable_loss", sid)
                self.assertFalse(again.success)
                self.assertEqual(again.window, "W7")
                self.assertEqual(reopened.read_publish_intents(sid)[0]["status"], "unresolved")

        # 第四类：调用方显式传入与库内固定元数据/公式不符的候选 intent（库内 pending 行本身合法）
        for idx, field in enumerate(("created_at", "result_path", "measurement_id")):
            with self.subTest(caller_intent_field=field):
                run_id = f"20261227T051100Z_b1caller{idx:03d}"
                root, store, repo, runs_repo, recorder, sid, intent, _ = self._pending_cable_env(
                    f"b1-caller-{field}", run_id
                )
                caller_intent = dict(intent)
                if field == "created_at":
                    caller_intent["created_at"] = "2026-12-27T11:11:11Z"
                elif field == "result_path":
                    caller_intent["result_path"] = "test_results/cable_loss/not-ours.json"
                else:
                    caller_intent["measurement_id"] = "cable_loss_" + "0" * 32
                db_before = store.read_publish_intents(sid)[0]
                files_before = _formal_files(root)
                ledger = []
                outcome = reconcile_publish_windows(
                    store, repo, recorder, "cable_loss", sid, intent=caller_intent,
                    ledger_sink=lambda e: ledger.append(dict(e)),
                )
                self.assertFalse(outcome.success)
                self.assertEqual(outcome.window, "W7")
                self.assertEqual(outcome.delivery_status, "PENDING_PUBLISH")
                self.assertEqual(outcome.intent["status"], "unresolved")
                self.assertTrue(outcome.intent["reason"])
                self.assertTrue(ledger)
                for col in PRECOMPUTED_COLS:
                    self.assertEqual(outcome.intent[col], db_before[col], col)
                self.assertEqual(_formal_files(root), files_before)
                self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)

                reopened, _, _, _, _ = _reopen_env(root, run_id=run_id)
                persisted = reopened.read_publish_intents(sid)[0]
                self.assertEqual(persisted["status"], "unresolved")
                self.assertTrue(persisted["reason"])
                for col in PRECOMPUTED_COLS:
                    self.assertEqual(persisted[col], db_before[col], col)

    # -- B2：W5 completed 摘要失败真正经 store 持久本次 REPAIRING->REPAIRING reason --

    def test_b2_w5_digest_failure_persists_reason_for_null_and_stale_prior_reason(self):
        from application.dto.resume import DeliveryTransitionRequest as _DTR

        for label, prior_reason in (
            ("null-prior", None),
            ("stale-prior", "old-enter-repairing-reason"),
        ):
            with self.subTest(prior_reason=label):
                run_id = f"20261227T051200Z_b2{len(label):04d}"
                root = self.root / f"b2-{label}"
                store, repo, runs_repo, recorder, _ = _ensure_run(root, run_id=run_id)
                sid = make_amp_task(store, run_id=run_id)
                publish_formal_result(store, repo, recorder, "amplifier", sid, None)
                sr = runs_repo.load_manifest(run_id).stage("amplifier").result
                comp = _write_real_artifacts(runs_repo, run_id, sr, "amplifier")
                _set_artifacts(runs_repo, run_id, comp)

                dec = store.transition_delivery_status(_DTR(
                    stage_task_id=sid,
                    expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                    target=TaskDeliveryStatus.REPAIRING,
                    facts=DeliveryFacts(
                        formal_result_registered=True,
                        completed_artifact_issue=True,
                        explicit_repair=True,
                    ),
                    delivery_reason=prior_reason,
                ))
                self.assertTrue(dec.allowed)
                row_before = _raw_task_status_and_reason(store._path, sid)
                self.assertEqual(row_before[0], "REPAIRING")
                self.assertEqual(row_before[1], prior_reason)

                # 篡改一个已 completed 产物使 verify_artifact 摘要失败
                layout_run = runs_repo.layout(run_id).run_directory
                (layout_run / comp[0].path).write_bytes(b"corrupted-csv-bytes")
                transition_calls = []
                orig_transition = store.transition_delivery_status

                def spy_transition(req):
                    transition_calls.append(req)
                    return orig_transition(req)

                store.transition_delivery_status = spy_transition  # type: ignore[method-assign]
                try:
                    outcome = reconcile_publish_windows(
                        store, repo, recorder, "amplifier", sid
                    )
                finally:
                    store.transition_delivery_status = orig_transition  # type: ignore[method-assign]

                self.assertEqual(outcome.window, "W5")
                self.assertNotIn("W7", outcome.windows)
                self.assertFalse(outcome.success)
                self.assertEqual(outcome.delivery_status, "REPAIRING")
                self.assertEqual(outcome.reason, "repair_artifact_digest_mismatch")
                self.assertEqual(len(transition_calls), 1, "必须真实调用一次 store.transition_delivery_status")
                call_req = transition_calls[0]
                self.assertIs(call_req.expected_current, TaskDeliveryStatus.REPAIRING)
                self.assertIs(call_req.target, TaskDeliveryStatus.REPAIRING)
                self.assertTrue(call_req.facts.repair_failed)
                self.assertEqual(call_req.delivery_reason, "repair_artifact_digest_mismatch")

                persisted = _raw_task_status_and_reason(store._path, sid)
                self.assertEqual(persisted[0], "REPAIRING")
                self.assertEqual(persisted[1], "repair_artifact_digest_mismatch")
                self.assertNotEqual(persisted[1], prior_reason if prior_reason else None)
                # intent 不被错误标 registered（W5 摘要失败 w6 不应覆盖冲突）
                intents_now = store.read_publish_intents(sid)
                self.assertTrue(all(r["status"] != "unresolved" for r in intents_now))

                # 重启后 delivery_reason 仍为本次失败原因；修复文件后 repair_verified 可合法恢复
                reopened, repo_r, runs_r, rec_r, _ = _reopen_env(root, run_id=run_id)
                persisted_reopen = _raw_task_status_and_reason(reopened._path, sid)
                self.assertEqual(
                    persisted_reopen,
                    ("REPAIRING", "repair_artifact_digest_mismatch"),
                )
                # 恢复真实产物文件字节（与 manifest completed 记录一致）
                orig_csv = f"artifact:amplifier:{ArtifactKind.CSV.value}".encode("utf-8")
                (layout_run / comp[0].path).write_bytes(orig_csv)
                # 若 intent 仍为 pending/registered（非冲突 unresolved），W5 合法恢复 DELIVERED
                recovered = reconcile_publish_windows(
                    reopened, repo_r, rec_r, "amplifier", sid
                )
                self.assertEqual(recovered.window, "W5")
                self.assertNotIn("W7", recovered.windows)
                self.assertTrue(recovered.success, recovered)
                self.assertEqual(recovered.delivery_status, "DELIVERED")
                reopened2, _, _, _, _ = _reopen_env(root, run_id=run_id)
                self.assertEqual(reopened2.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)

    # -- B3：库内点 JSON 损坏、冻结 JSON 损坏、冻结 SHA/byte_size 不符走 R5 ----

    def test_b3_unrebuildable_store_corruption_r5_for_recover_and_publish_resume(self):
        corruptions = ("point_json", "frozen_json", "frozen_sha", "frozen_size")
        entry_names = ("recover", "publish_resume", "reconcile_continue_r")
        for idx, kind in enumerate(corruptions):
            for entry_idx, entry in enumerate(entry_names):
                with self.subTest(corruption=kind, entry=entry):
                    run_id = f"20261227T0513{idx}{entry_idx}0Z_b3{kind[:4]}{entry_idx}"
                    root, store, repo, runs_repo, recorder, sid, intent, _ = self._pending_cable_env(
                        f"b3-{kind}-{entry}", run_id
                    )
                    status_before = store.read_summary(sid).delivery_status
                    files_before = _formal_files(root)
                    precomputed_before = tuple(
                        intent[c] for c in PRECOMPUTED_COLS
                    )

                    with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
                        raw.execute("PRAGMA foreign_keys = ON")
                        if kind == "point_json":
                            raw.execute(
                                "UPDATE points SET values_json='{broken' WHERE stage_task_id=?",
                                (sid,),
                            )
                        elif kind == "frozen_json":
                            # 同步改 sha256/byte_size 绕过物理字节校验，专门测试 JSON 解析失败路径
                            bad_body = b"{not-valid-json"
                            raw.execute(
                                "UPDATE frozen_documents SET body=?, sha256=?, byte_size=? "
                                "WHERE stage_task_id=? AND kind='config'",
                                (bad_body, hashlib.sha256(bad_body).hexdigest(), len(bad_body), sid),
                            )
                        elif kind == "frozen_sha":
                            raw.execute(
                                "UPDATE frozen_documents SET sha256=? WHERE stage_task_id=? AND kind='config'",
                                ("0" * 64, sid),
                            )
                        else:
                            # 冻结正文 byte_size 变更且 body 同步变更以满足 DDL CHECK(byte_size=length(body))，
                            # 保留原冻结 sha256，精确触发「冻结 byte_size/sha256 与正文不符」。
                            old_body = bytes(raw.execute(
                                "SELECT body FROM frozen_documents WHERE stage_task_id=? AND kind='config'",
                                (sid,),
                            ).fetchone()[0])
                            new_body = old_body + b" "
                            raw.execute(
                                "UPDATE frozen_documents SET body=?, byte_size=? "
                                "WHERE stage_task_id=? AND kind='config'",
                                (new_body, len(new_body), sid),
                            )

                    ledger = []
                    if entry == "recover":
                        # 目标与暂存均不存在 → 本应为 R3 重建，因库不可重建落 R5
                        outcome = recover_publish_intent(
                            store, repo, recorder, "cable_loss", sid,
                            ledger_sink=lambda e: ledger.append(dict(e)),
                        )
                        self.assertFalse(outcome.success, outcome)
                        self.assertEqual(outcome.rule, "R5")
                        self.assertTrue(outcome.reason and outcome.reason.strip())
                        self.assertTrue(outcome.ledger_entries)
                        self.assertEqual(len(ledger), 1)
                        persisted = store.read_publish_intents(sid)
                        self.assertEqual(len(persisted), 1)
                        self.assertEqual(persisted[0]["status"], "unresolved")
                        self.assertTrue(persisted[0]["reason"])
                        for col, val in zip(PRECOMPUTED_COLS, precomputed_before):
                            self.assertEqual(persisted[0][col], val, col)
                    else:
                        if entry == "reconcile_continue_r":
                            # reconcile 入口直接执行（manifest 无 result + PENDING_PUBLISH）
                            out_w = reconcile_publish_windows(
                                store, repo, recorder, "cable_loss", sid,
                                ledger_sink=lambda e: ledger.append(dict(e)),
                            )
                            self.assertFalse(out_w.success, out_w)
                            self.assertTrue(out_w.ledger_entries)
                        else:
                            # publish_formal_result 续发路径：捕获非成功异常但已持久 unresolved+台账
                            with self.assertRaises(PublishIntentConflictError) as caught:
                                publish_formal_result(
                                    store, repo, recorder, "cable_loss", sid, None,
                                    ledger_sink=lambda e: ledger.append(dict(e)),
                                )
                            self.assertTrue(caught.exception.reason_code)
                            self.assertTrue(ledger)
                        persisted = store.read_publish_intents(sid)
                        self.assertEqual(len(persisted), 1)
                        self.assertEqual(persisted[0]["status"], "unresolved")
                        self.assertTrue(persisted[0]["reason"])
                        for col, val in zip(PRECOMPUTED_COLS, precomputed_before):
                            self.assertEqual(persisted[0][col], val, col)

                    # 交付状态保持、无任何可见正式文件、manifest 未登记、墓碑/任务行不丢
                    self.assertEqual(store.read_summary(sid).delivery_status, status_before)
                    self.assertEqual(_formal_files(root), files_before)
                    self.assertNotEqual(
                        runs_repo.load_manifest(run_id).stage("cable_loss").status,
                        StageStatus.COMPLETED,
                    )
                    self.assertTrue(store.read_stage_task_presence(sid)["exists"])
                    self.assertFalse(store.read_stage_task_presence(sid)["retired"])

                    # 重启后仍为 unresolved 且不被覆盖
                    reopened, repo_r2, _, rec_r2, _ = _reopen_env(root, run_id=run_id)
                    after = reopened.read_publish_intents(sid)
                    self.assertEqual(after[0]["status"], "unresolved")
                    self.assertTrue(after[0]["reason"])
                    for col, val in zip(PRECOMPUTED_COLS, precomputed_before):
                        self.assertEqual(after[0][col], val, col)
                    rec_after = recover_publish_intent(
                        reopened, repo_r2, rec_r2, "cable_loss", sid,
                    )
                    self.assertFalse(rec_after.success)
                    self.assertEqual(
                        reopened.read_publish_intents(sid)[0]["reason"],
                        after[0]["reason"],
                    )

    def test_b3_frozen_documents_select_includes_kind_and_raises_store_corruption(self):
        root, store, repo, runs_repo, recorder, sid, _, _ = self._pending_cable_env(
            "b3-kind-select", "20261227T051400Z_b3kind01"
        )
        from application.ports.resume_store import ResumeStoreCorruptionError

        # 1) JSON 语法损坏（同步 sha/byte_size 满足物理 CHECK）：消息不丢 kind、抛带 reason_code 存储异常
        with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
            bad_body = b'{"run_config": broken'
            raw.execute(
                "UPDATE frozen_documents SET body=?, byte_size=?, sha256=? "
                "WHERE stage_task_id=? AND kind='config'",
                (bad_body, len(bad_body), hashlib.sha256(bad_body).hexdigest(), sid),
            )
        with self.assertRaises(ResumeStoreCorruptionError) as caught:
            store.read_formal_publish_snapshot(sid)
        self.assertEqual(caught.exception.reason_code, "frozen_document_corrupt")
        self.assertIn("config", str(caught.exception))
        self.assertNotIsInstance(caught.exception, IndexError)

        # 2) sha256 改错（独审原始探针场景）：_ensure_frozen_documents 消息带 kind='config'，不抛裸 IndexError
        _, store2, _, _, _, sid2, _, _ = self._pending_cable_env(
            "b3-kind-sha", "20261227T051410Z_b3kind02"
        )
        with closing(sqlite3.connect(str(store2._path), isolation_level=None)) as raw:
            raw.execute(
                "UPDATE frozen_documents SET sha256=? WHERE stage_task_id=? AND kind='config'",
                ("0" * 64, sid2),
            )
        with self.assertRaises(ResumeStoreCorruptionError) as caught2:
            store2.read_formal_publish_snapshot(sid2)
        self.assertEqual(caught2.exception.reason_code, "frozen_document_corrupt")
        self.assertIn("config", str(caught2.exception))

    # -- B4：W1 非引用指针文档必须真实核权威正文/身份/SHA/size -----------------

    def test_b4_w1_nonpointer_requires_real_body_digest_identity_and_status(self):
        for scenario in ("missing_body", "sha_mismatch"):
            with self.subTest(scenario=scenario):
                run_id = f"20261227T0515{len(scenario):02d}00Z_b4{scenario[:4]}"
                root, store, repo, runs_repo, recorder, sid, intent, plan = self._pending_cable_env(
                    f"b4-{scenario}", run_id
                )
                if scenario == "sha_mismatch":
                    # 放置合法 DTO（同 measurement_id/身份）但实测值被改、SHA 与 planned 不同
                    doc = dict(plan.document)
                    doc["cable_losses"] = {"1.0": {k: 99.9 for k in doc["cable_losses"]["1.0"]}}
                    fake_body = json.dumps(
                        doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    ).encode("utf-8")
                    self.assertNotEqual(hashlib.sha256(fake_body).hexdigest(), intent["planned_sha256"])
                    stage_dir = root / "test_results" / "cable_loss"
                    stage_dir.mkdir(parents=True, exist_ok=True)
                    (stage_dir / f"{intent['measurement_id']}.json").write_bytes(fake_body)

                # 在 manifest 写非引用指针文档（无 schema="stage_result_reference"），
                # measurement_id/status/run_id 与 intent 相同且经 RunRepository 登记校验值。
                nonpointer = {
                    "run_id": run_id,
                    "measurement_type": "cable_loss",
                    "status": "completed",
                    "measurement_id": intent["measurement_id"],
                    "note": "legacy non-pointer document",
                }
                recorder.complete("cable_loss", nonpointer)
                files_before = _formal_files(root)
                ledger = []
                counting = _CountingRecorder(recorder)
                outcome = reconcile_publish_windows(
                    store, repo, counting, "cable_loss", sid,
                    ledger_sink=lambda e: ledger.append(dict(e)),
                )
                self.assertFalse(outcome.success, outcome)
                self.assertNotEqual(outcome.window, "W1")
                self.assertNotIn("W1", outcome.windows)
                self.assertNotIn("W6", outcome.windows)
                self.assertNotEqual(outcome.delivery_status, "PENDING_DELIVERY")
                self.assertEqual(outcome.delivery_status, "PENDING_PUBLISH")
                self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
                persisted = store.read_publish_intents(sid)[0]
                self.assertNotEqual(persisted["status"], "registered")
                self.assertEqual(counting.calls, [], "非指针核对失败不得重复写 manifest result")
                self.assertEqual(_formal_files(root), files_before, "不得重写/修复被篡改的正文")

                reopened, _, _, rec_r, _ = _reopen_env(root, run_id=run_id)
                out_after = reconcile_publish_windows(reopened, repo, rec_r, "cable_loss", sid)
                self.assertFalse(out_after.success)
                self.assertEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
                self.assertNotEqual(reopened.read_publish_intents(sid)[0]["status"], "registered")

    # -- B5：W2 必须记录齐全且 completed 文件核对通过；三类 reviewer 反例 ----

    def test_b5_w2_requires_complete_records_and_verified_completed_files(self):
        # 反例 1：PENDING_DELIVERY + 只有 csv=failed（report ArtifactRecord 不存在）→ W7，不转 DELIVERY_FAILED
        # 反例 2：DELIVERY_FAILED + 只有 csv=failed 无 report 记录 → W7/unresolved，不叠加 W6 registered
        # 反例 3：PENDING_DELIVERY + csv=completed（磁盘篡改）+ report=failed → 不借 W2 转 DELIVERY_FAILED，按合法修复分流
        for idx, case in enumerate(("partial_failed_pd", "partial_failed_df", "corrupt_completed_with_failed")):
            with self.subTest(case=case):
                run_id = f"20261227T0516{idx:02d}00Z_b5case{idx}"
                root = self.root / f"b5-{case}"
                store, repo, runs_repo, recorder, _ = _ensure_run(root, run_id=run_id)
                sibling_sid = _create_task(
                    store, run_id, "driver_mapping",
                    frequencies=(1.0,), targets=(-10.0,),
                )
                sid = make_amp_task(store, run_id=run_id)
                # 让 manifest 已登记正式结果，但 intent 仍为 pending（尚未 W6 回写 registered）。
                publish_formal_result(
                    store, repo, recorder, "amplifier", sid, None,
                    advance_delivery_status=False,
                )
                # 回置为 pending：模拟 manifest result 已登记但 intent 尚未 W6 回写 registered 的崩溃窗口。
                with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
                    raw.execute(
                        "UPDATE publish_intents SET status='pending' WHERE stage_task_id=?",
                        (sid,),
                    )
                self.assertEqual(store.read_publish_intents(sid)[0]["status"], "pending")
                sr = runs_repo.load_manifest(run_id).stage("amplifier").result
                comp = _write_real_artifacts(runs_repo, run_id, sr, "amplifier")

                target_delivery = (
                    "DELIVERY_FAILED" if case == "partial_failed_df" else "PENDING_DELIVERY"
                )
                with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
                    raw.execute(
                        "UPDATE stage_tasks SET delivery_status=? WHERE stage_task_id=?",
                        (target_delivery, sid),
                    )

                if case == "corrupt_completed_with_failed":
                    layout_run = runs_repo.layout(run_id).run_directory
                    (layout_run / comp[0].path).write_bytes(b"tampered-completed-csv")
                    recs = (
                        comp[0],  # csv=completed，但磁盘文件已篡改
                        ArtifactRecord(
                            kind=ArtifactKind.REPORT, status=ArtifactStatus.FAILED,
                            source_result=sr, error="report failed",
                        ),
                    )
                else:
                    recs = (
                        ArtifactRecord(
                            kind=ArtifactKind.CSV, status=ArtifactStatus.FAILED,
                            source_result=sr, error="csv failed",
                        ),
                    )

                def set_arts(manifest, records):
                    kept = [
                        a for a in manifest.artifacts
                        if getattr(a, "source_result", None) != sr
                    ]
                    return dataclasses.replace(
                        manifest, artifacts=tuple(kept) + tuple(records)
                    )

                runs_repo.mutate_manifest(
                    run_id, lambda m, r=recs: set_arts(m, r), operation="s41-b5-setup"
                )

                sib_status_before = store.read_summary(sibling_sid).delivery_status
                sib_rows_before = ReconciliationWindowsTests._rows_of(root, store._path, sibling_sid)
                ledger = []
                outcome = reconcile_publish_windows(
                    store, repo, recorder, "amplifier", sid,
                    ledger_sink=lambda e: ledger.append(dict(e)),
                )
                self.assertNotEqual(outcome.window, "W2")
                self.assertNotIn("W2", outcome.windows)
                self.assertNotIn("W6", outcome.windows)
                self.assertFalse(outcome.decision.w6_applied)
                self.assertFalse(outcome.success)

                if case in ("partial_failed_pd", "partial_failed_df"):
                    self.assertEqual(outcome.window, "W7")
                    self.assertEqual(outcome.windows, ("W7",))
                    self.assertEqual(outcome.delivery_status, target_delivery)
                    self.assertEqual(store.read_summary(sid).delivery_status.value, target_delivery)
                    intent_now = store.read_publish_intents(sid)[0]
                    self.assertEqual(intent_now["status"], "unresolved")
                    self.assertTrue(intent_now["reason"])
                    self.assertTrue(outcome.ledger_entries)
                    self.assertTrue(ledger)
                else:
                    # 损坏 completed 文件按计划 PENDING_DELIVERY→REPAIRING+reason 修复分流，不叠 W6
                    self.assertEqual(outcome.window, "W3")
                    self.assertEqual(outcome.delivery_status, "REPAIRING")
                    status_row = _raw_task_status_and_reason(store._path, sid)
                    self.assertEqual(status_row[0], "REPAIRING")
                    self.assertTrue(status_row[1] and status_row[1].strip())
                    self.assertNotEqual(outcome.delivery_status, "DELIVERY_FAILED")
                    intent_now = store.read_publish_intents(sid)[0]
                    self.assertEqual(intent_now["status"], "pending")
                    self.assertTrue(outcome.ledger_entries or outcome.reason)

                # 兄弟阶段完全不变
                self.assertEqual(store.read_summary(sibling_sid).delivery_status, sib_status_before)
                self.assertEqual(
                    ReconciliationWindowsTests._rows_of(root, store._path, sibling_sid),
                    sib_rows_before,
                )

                # 重启核对状态/intent 不回退
                status_persisted = _raw_task_status_and_reason(store._path, sid)
                intent_status_persisted = store.read_publish_intents(sid)[0]["status"]
                intent_reason_persisted = store.read_publish_intents(sid)[0]["reason"]
                reopened, repo_r, _, rec_r, _ = _reopen_env(root, run_id=run_id)
                self.assertEqual(_raw_task_status_and_reason(reopened._path, sid), status_persisted)
                r_after = reopened.read_publish_intents(sid)[0]
                self.assertEqual(r_after["status"], intent_status_persisted)
                self.assertEqual(r_after["reason"], intent_reason_persisted)
                self.assertNotEqual(reopened.read_summary(sid).delivery_status.value, "DELIVERED")
                if case in ("partial_failed_pd", "partial_failed_df"):
                    again = reconcile_publish_windows(reopened, repo_r, rec_r, "amplifier", sid)
                    self.assertNotIn("W2", again.windows)
                    self.assertNotIn("W6", again.windows)
                    self.assertFalse(again.success)
                    self.assertEqual(again.window, "W7")
                    self.assertEqual(
                        reopened.read_publish_intents(sid)[0]["status"], intent_status_persisted
                    )
                    self.assertEqual(
                        _raw_task_status_and_reason(reopened._path, sid), status_persisted
                    )

    # -- B6：优先只读保护（非法 delivery_status / quick_check 失败时 store 零写） --

    def test_b6_unknown_delivery_status_readonly_protection_zero_store_writes(self):
        run_id = "20261227T051700Z_b6ro0001"
        root, store, repo, runs_repo, recorder, sid, intent, _ = self._pending_cable_env(
            "b6-readonly", run_id
        )
        # 第二个兄弟任务必须在破坏库物理 CHECK 之前创建（store 写接口会先跑全库 quick_check）。
        sid2 = _create_task(
            store, run_id, "driver_mapping", frequencies=(1.0,), targets=(-10.0,)
        )
        # 在 WAL 模式下写入非法 delivery_status（触发 DDL CHECK 与 quick_check 失败），
        # 并保持活跃读事务持有锁以防 WAL/SHM 文件被最后连接关闭时 checkpoint 重建。
        keeper = sqlite3.connect(str(store._path), isolation_level=None)
        try:
            keeper.execute("PRAGMA journal_mode=WAL")
            keeper.execute("PRAGMA wal_autocheckpoint=0")
            keeper.execute("PRAGMA ignore_check_constraints = ON")
            keeper.execute("BEGIN IMMEDIATE")
            keeper.execute(
                "UPDATE stage_tasks SET delivery_status='BOGUS_STATUS' WHERE stage_task_id=?",
                (sid,),
            )
            keeper.execute("COMMIT")
            keeper.execute("PRAGMA ignore_check_constraints = OFF")
            # 校验 quick_check 确实失败（DDL CHECK 违例已被写入物理页）
            qc = keeper.execute("PRAGMA quick_check").fetchall()
            self.assertNotEqual([r[0] for r in qc], ["ok"])
            # 活跃读事务保持 WAL/SHM 存在（供前两次零写断言使用）
            keeper.execute("BEGIN")
            keeper.execute("SELECT count(*) FROM resume_meta").fetchone()
            before_files = _db_files_snapshot(store._path)
            before_intents = tuple(dict(r) for r in store.read_publish_intents(sid))

            ledger = []
            # 1) 原本已有 pending intent 行：返回非成功、intent/status 原样不改写、DB/WAL/SHM 字节不变
            outcome = reconcile_publish_windows(
                store, repo, recorder, "cable_loss", sid,
                ledger_sink=lambda e: ledger.append(dict(e)),
            )
            self.assertFalse(outcome.success, outcome)
            self.assertEqual(outcome.delivery_status, "BOGUS_STATUS")
            self.assertTrue(outcome.reason and outcome.reason.strip())
            self.assertTrue(outcome.ledger_entries)
            self.assertTrue(ledger)
            self.assertTrue(
                any(e.get("detection_entry") and e.get("handling_step") for e in ledger)
            )
            self.assertEqual(
                _db_files_snapshot(store._path), before_files,
                "store 必须零写，主库/WAL/SHM 字节完全不变",
            )
            self.assertEqual(tuple(dict(r) for r in store.read_publish_intents(sid)), before_intents)

            # 2) 原本无 intent 行的非法交付状态任务：同样不插入 intent、零字节变化
            keeper.execute("COMMIT")
            keeper.execute("PRAGMA ignore_check_constraints = ON")
            keeper.execute("BEGIN IMMEDIATE")
            keeper.execute(
                "UPDATE stage_tasks SET delivery_status='BOGUS_STATUS' WHERE stage_task_id=?",
                (sid2,),
            )
            keeper.execute("COMMIT")
            keeper.execute("PRAGMA ignore_check_constraints = OFF")
            keeper.execute("BEGIN")
            keeper.execute("SELECT count(*) FROM resume_meta").fetchone()
            before_files2 = _db_files_snapshot(store._path)
            ledger2 = []
            outcome2 = reconcile_publish_windows(
                store, repo, recorder, "driver_mapping", sid2,
                ledger_sink=lambda e: ledger2.append(dict(e)),
            )
            self.assertFalse(outcome2.success)
            self.assertEqual(outcome2.delivery_status, "BOGUS_STATUS")
            self.assertTrue(outcome2.ledger_entries)
            self.assertTrue(ledger2)
            self.assertEqual(store.read_publish_intents(sid2), ())
            self.assertEqual(_db_files_snapshot(store._path), before_files2)
            keeper.execute("COMMIT")

            # 3) delivery_status 字符串合法（PENDING_PUBLISH）但库内存在物理 CHECK 违例，
            #    走到写 unresolved 时 _quick_check 拒绝写入 → 只读兜底返回非成功且 DB/WAL/SHM 零变化。
            keeper.execute("PRAGMA ignore_check_constraints = ON")
            keeper.execute("BEGIN IMMEDIATE")
            keeper.execute(
                "UPDATE stage_tasks SET delivery_status='PENDING_PUBLISH' WHERE stage_task_id=?",
                (sid2,),
            )
            keeper.execute(
                "UPDATE stage_tasks SET delivery_reason='   ' WHERE stage_task_id=?",
                (sid,),
            )
            keeper.execute("COMMIT")
            keeper.execute("PRAGMA ignore_check_constraints = OFF")
            qc3 = keeper.execute("PRAGMA quick_check").fetchall()
            self.assertNotEqual([r[0] for r in qc3], ["ok"])
            keeper.execute("BEGIN")
            keeper.execute("SELECT count(*) FROM resume_meta").fetchone()
            before_files3 = _db_files_snapshot(store._path)
            before_intents3 = tuple(dict(r) for r in store.read_publish_intents(sid))
            ledger3 = []
            bad_caller_intent = dict(intent)
            bad_caller_intent["measurement_id"] = "cable_loss_" + "0" * 32
            outcome3 = reconcile_publish_windows(
                store, repo, recorder, "cable_loss", sid,
                intent=bad_caller_intent,
                ledger_sink=lambda e: ledger3.append(dict(e)),
            )
            self.assertFalse(outcome3.success, outcome3)
            self.assertTrue(outcome3.ledger_entries)
            self.assertTrue(ledger3)
            self.assertEqual(
                _db_files_snapshot(store._path), before_files3,
                "物理 quick_check 失败时兜底分支同样不得写库",
            )
            self.assertEqual(
                tuple(dict(r) for r in store.read_publish_intents(sid)), before_intents3
            )
            keeper.execute("COMMIT")
        finally:
            keeper.close()

        # 4) 恢复正常 status/delivery_reason（清掉 DDL CHECK 违例）后验证库未被破坏，原 pending intent 未被改写
        repair = sqlite3.connect(str(store._path), isolation_level=None)
        try:
            repair.execute("PRAGMA ignore_check_constraints = ON")
            repair.execute(
                "UPDATE stage_tasks SET delivery_status='PENDING_PUBLISH' WHERE stage_task_id=?",
                (sid,),
            )
            repair.execute(
                "UPDATE stage_tasks SET delivery_status='MEASURING' WHERE stage_task_id=?",
                (sid2,),
            )
            repair.execute(
                "UPDATE stage_tasks SET delivery_reason=NULL WHERE stage_task_id=?",
                (sid,),
            )
            repair.execute("PRAGMA ignore_check_constraints = OFF")
        finally:
            repair.close()
        reopened, _, _, _, _ = _reopen_env(root, run_id=run_id)
        self.assertEqual(
            reopened.read_publish_intents(sid)[0]["status"], "pending",
            "只读保护期间绝不把原 pending intent 改成 unresolved 或 registered",
        )


class S41Round2RBReworkTests(unittest.TestCase):
    """第二轮复审 RB-B3（首次不可重建）/ RB-B4（CWD 无关）/ RB-B6（全路径完整性只读保护）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._old_cwd = os.getcwd()
        self.addCleanup(lambda: os.chdir(self._old_cwd))

    # ------------------------------------------------------------------ helpers

    def _stage_dir_snapshot(self, root: Path) -> dict[str, bytes]:
        test_results = root / "test_results"
        if not test_results.exists():
            return {}
        return {
            str(p.relative_to(test_results)).replace("\\", "/"): p.read_bytes()
            for p in sorted(test_results.rglob("*"))
            if p.is_file()
        }

    def _task_dir_snapshot(self, runs_repo, run_id: str) -> dict[str, bytes]:
        run_dir = runs_repo.layout(run_id).run_directory
        if not run_dir.exists():
            return {}
        return {
            str(p.relative_to(run_dir)).replace("\\", "/"): p.read_bytes()
            for p in sorted(run_dir.rglob("*"))
            if p.is_file() and not p.name.endswith(".lock")
        }

    def _assert_only_wal_keeper_alive_files_unchanged(self, db_path: Path, before: dict):
        self.assertEqual(
            _db_files_snapshot(db_path), before,
            "只读保护下主库/WAL/SHM 存在性与字节 SHA-256 必须完全不变",
        )

    @contextmanager
    def _corrupt_quick_check_keeper(self, db_path: Path, statements: list[tuple[str, tuple]]):
        """写入满足 `PRAGMA quick_check != ['ok']` 的 CHECK 违例并持有活跃读事务固定 WAL/SHM。"""
        keeper = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            keeper.execute("PRAGMA journal_mode=WAL")
            keeper.execute("PRAGMA wal_autocheckpoint=0")
            keeper.execute("PRAGMA ignore_check_constraints = ON")
            keeper.execute("BEGIN IMMEDIATE")
            for sql, params in statements:
                keeper.execute(sql, params)
            keeper.execute("COMMIT")
            keeper.execute("PRAGMA ignore_check_constraints = OFF")
            qc = [row[0] for row in keeper.execute("PRAGMA quick_check").fetchall()]
            self.assertNotEqual(qc, ["ok"], "夹具必须真实使 PRAGMA quick_check 失败")
            keeper.execute("BEGIN")
            keeper.execute("SELECT count(*) FROM resume_meta").fetchone()
            yield keeper
            keeper.execute("COMMIT")
        finally:
            keeper.close()

    def _assert_store_zero_writes_and_ledger(
        self, db_path: Path, before_files: dict, ledger: list, sink_seen: list,
        *, chosen_outcome_entries: tuple | None = None,
    ) -> None:
        self.assertTrue(ledger, "ledger_sink 回调必须收到非空台账记录")
        for entry in ledger:
            self.assertTrue(entry.get("reason") or entry.get("detection_entry"))
            self.assertTrue(entry.get("detection_entry"))
            self.assertTrue(entry.get("handling_step"))
        if chosen_outcome_entries is not None:
            self.assertTrue(chosen_outcome_entries)
        self._assert_only_wal_keeper_alive_files_unchanged(db_path, before_files)

    # ------------------------------------------------------------------ RB-B3

    def test_rb_b3_first_publish_unrebuildable_persists_all_null_unresolved_and_ledger(self):
        def corruptors(kind: str):
            bad_body = b'{"run_config": broken'

            def point_bad_json(raw, sid):
                raw.execute(
                    "UPDATE points SET values_json='{broken' WHERE stage_task_id=?", (sid,)
                )

            def point_non_object(raw, sid):
                # 合法 JSON 字符串（非对象）：独审实测原走 store_corrupt 分支
                raw.execute(
                    'UPDATE points SET values_json=\'"hello"\' WHERE stage_task_id=?', (sid,)
                )

            def frozen_json(raw, sid):
                raw.execute(
                    "UPDATE frozen_documents SET body=?, byte_size=?, sha256=? "
                    "WHERE stage_task_id=? AND kind='config'",
                    (bad_body, len(bad_body), hashlib.sha256(bad_body).hexdigest(), sid),
                )

            def frozen_sha(raw, sid):
                raw.execute(
                    "UPDATE frozen_documents SET sha256=? WHERE stage_task_id=? AND kind='config'",
                    ("0" * 64, sid),
                )

            def frozen_size_synced_sha_stale(raw, sid):
                body = bytes(raw.execute(
                    "SELECT body FROM frozen_documents WHERE stage_task_id=? AND kind='config'",
                    (sid,),
                ).fetchone()[0]) + b" "
                raw.execute(
                    "UPDATE frozen_documents SET body=?, byte_size=? "
                    "WHERE stage_task_id=? AND kind='config'",
                    (body, len(body), sid),
                )

            def frozen_utf8_bytes(raw, sid):
                raw_b = b'\xff\xfe invalid utf8 \x80'
                raw.execute(
                    "UPDATE frozen_documents SET body=?, byte_size=?, sha256=? "
                    "WHERE stage_task_id=? AND kind='config'",
                    (raw_b, len(raw_b), hashlib.sha256(raw_b).hexdigest(), sid),
                )

            return {
                "point_bad_json": point_bad_json,
                "point_non_object_json": point_non_object,
                "frozen_json": frozen_json,
                "frozen_sha": frozen_sha,
                "frozen_size_synced_sha_stale": frozen_size_synced_sha_stale,
                "frozen_invalid_utf8": frozen_utf8_bytes,
            }[kind]

        kinds = (
            "point_bad_json",
            "point_non_object_json",
            "frozen_json",
            "frozen_sha",
            "frozen_size_synced_sha_stale",
            "frozen_invalid_utf8",
        )
        for idx, kind in enumerate(kinds):
            for entry_idx, entry in enumerate(("publish", "prepare_direct", "prepare_no_sink")):
                with self.subTest(corruption=kind, entry=entry):
                    run_id = f"20261227T0621{idx}{entry_idx}0Z_b3{idx}{entry_idx}"
                    sub = self.root / f"rbb3-{kind}-{entry}"
                    store, repo, runs_repo, recorder, _ = _ensure_run(sub, run_id=run_id)
                    sid = make_cable_task(store, run_id=run_id)
                    self.assertEqual(store.read_publish_intents(sid), ())
                    self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
                    formal_before = _formal_files(sub)
                    manifest_before = Path(runs_repo.layout(run_id).manifest_path).read_bytes()

                    with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
                        corruptors(kind)(raw, sid)

                    files_before_call = _formal_files(sub)
                    ledger: list = []
                    expected_code = (
                        "point_json_corrupt" if kind.startswith("point_")
                        else "frozen_document_corrupt"
                    )
                    if entry == "publish":
                        with self.assertRaises(PublishIntentConflictError) as caught:
                            publish_formal_result(
                                store, repo, recorder, "cable_loss", sid, None,
                                ledger_sink=lambda e: ledger.append(dict(e)),
                            )
                        self.assertEqual(caught.exception.reason_code, expected_code)
                        self.assertNotIsInstance(caught.exception, (NameError, IndexError))
                        self.assertTrue(caught.exception.reason_code)
                        self.assertNotIn("墓碑", str(caught.exception))
                        self.assertNotIn("已删除", str(caught.exception))
                        self.assertTrue(ledger, "publish 首次不可重建必须先 emit 台账再抛错")
                    elif entry == "prepare_direct":
                        with self.assertRaises(PublishIntentConflictError) as caught:
                            prepare_publish_intent(
                                store, sid, None,
                                ledger_sink=lambda e: ledger.append(dict(e)),
                            )
                        self.assertEqual(caught.exception.reason_code, expected_code)
                        self.assertNotIsInstance(caught.exception, (NameError, IndexError))
                        self.assertTrue(caught.exception.reason_code)
                        self.assertNotIn("墓碑", str(caught.exception))
                        self.assertTrue(ledger)
                    else:
                        # 直接调用 prepare_publish_intent 不传 ledger_sink 也绝不抛 NameError
                        with self.assertRaises(PublishIntentConflictError) as caught:
                            prepare_publish_intent(store, sid, None)
                        self.assertEqual(caught.exception.reason_code, expected_code)
                        self.assertNotIsInstance(caught.exception, (NameError, IndexError))
                        self.assertTrue(caught.exception.reason_code)
                        self.assertNotIn("墓碑", str(caught.exception))

                    rows = store.read_publish_intents(sid)
                    self.assertEqual(len(rows), 1, "首次无 intent 必须补插且仅插一条 unresolved")
                    row = rows[0]
                    self.assertEqual(row["status"], "unresolved")
                    self.assertEqual(row["reason"], expected_code)
                    for col in PRECOMPUTED_COLS:
                        self.assertIsNone(row[col], f"首次无行不可重建八列必须全 NULL: {col}")

                    # 状态保持 PENDING_PUBLISH、零正式文件/manifest 登记、任务行仍在非墓碑
                    self.assertEqual(
                        store.read_summary(sid).delivery_status,
                        TaskDeliveryStatus.PENDING_PUBLISH,
                    )
                    self.assertEqual(_formal_files(sub), files_before_call)
                    self.assertEqual(_formal_files(sub), formal_before)
                    self.assertEqual(
                        Path(runs_repo.layout(run_id).manifest_path).read_bytes(),
                        manifest_before,
                    )
                    presence = store.read_stage_task_presence(sid)
                    self.assertTrue(presence["exists"] and not presence["retired"])

                    # 跨重启保持 unresolved，reason 不被覆盖
                    reopened, _, _, _, _ = _reopen_env(sub, run_id=run_id)
                    after = reopened.read_publish_intents(sid)
                    self.assertEqual(len(after), 1)
                    self.assertEqual(after[0]["status"], "unresolved")
                    self.assertEqual(after[0]["reason"], row["reason"])
                    for col in PRECOMPUTED_COLS:
                        self.assertIsNone(after[0][col])
                    self.assertEqual(
                        reopened.read_summary(sid).delivery_status,
                        TaskDeliveryStatus.PENDING_PUBLISH,
                    )

    def test_rb_b3_tombstone_and_version_refusal_preserved_on_first_publish(self):
        # 墓碑/版本拒绝绝不被吞成 unresolved（RB-B3 回归保护）
        sub = self.root / "rbb3-refusals"
        store, repo, runs_repo, recorder, _ = _ensure_run(
            sub, run_id="20261227T062200Z_refuse01"
        )
        sid = _create_task(
            store, "20261227T062200Z_refuse01", "driver_mapping",
            frequencies=(1.0,), targets=(-10.0,),
        )
        store.retire_unfinished_task(sid)
        self.assertEqual(store.read_publish_intents(sid), ())

        with self.assertRaises(FormalPublishError) as c1:
            prepare_publish_intent(store, sid, None, ledger_sink=lambda e: None)
        self.assertIn(c1.exception.reason_code, ("stage_task_retired", "stage_task_not_found"))

        with self.assertRaises(FormalPublishError) as c2:
            publish_formal_result(
                store, repo, recorder, "driver_mapping", sid, None, ledger_sink=lambda e: None
            )
        self.assertIn(c2.exception.reason_code, ("stage_task_retired", "stage_task_not_found"))
        self.assertEqual(store.read_publish_intents(sid), ())

        # schema 版本不支持：保留 version 拒绝码，绝不改写成 unresolved 或墓碑
        store2, repo2, _, rec2, _ = _ensure_run(
            self.root / "rbb3-ver", run_id="20261227T062210Z_ver999abc"
        )
        sid2 = make_cable_task(store2, run_id="20261227T062210Z_ver999abc")
        with closing(sqlite3.connect(str(store2._path), isolation_level=None)) as raw:
            raw.execute("UPDATE resume_meta SET value='999' WHERE key='schema_version'")
        for fn in (
            lambda: prepare_publish_intent(store2, sid2, None, ledger_sink=lambda e: None),
            lambda: publish_formal_result(
                store2, repo2, rec2, "cable_loss", sid2, None, ledger_sink=lambda e: None
            ),
        ):
            with self.assertRaises(Exception) as caught:
                fn()
            self.assertIn("version", str(caught.exception).lower())
        with closing(sqlite3.connect(str(store2._path))) as raw:
            self.assertEqual(
                raw.execute(
                    "SELECT count(*) FROM publish_intents WHERE stage_task_id=?", (sid2,)
                ).fetchone()[0],
                0,
            )

    # ------------------------------------------------------------------ RB-B4

    def _prepare_nonpointer_exact_env(self, subname: str, run_id: str):
        root = self.root / subname
        store, repo, runs_repo, recorder, _ = _ensure_run(root, run_id=run_id)
        sid = make_cable_task(store, run_id=run_id)
        intent, plan = prepare_publish_intent(store, sid, None)
        self.assertIsNotNone(plan)
        # 权威正式正文精确等于 builder 预计算字节 plan.body
        target = repo.resolve_intent_result_path("cable_loss", intent["result_path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(plan.body)
        nonpointer = {
            "run_id": run_id,
            "measurement_type": "cable_loss",
            "status": "completed",
            "measurement_id": intent["measurement_id"],
        }
        recorder.complete("cable_loss", nonpointer)
        return root, store, repo, runs_repo, recorder, sid, intent, plan

    def test_rb_b4_nonpointer_exact_body_w1_success_independent_of_cwd(self):
        repo_cwd = Path.cwd()
        for idx, label in enumerate(("cwd_pathservice_root", "cwd_repo_code_root")):
            with self.subTest(cwd=label):
                root, store, repo, runs_repo, recorder, sid, intent, plan = self._prepare_nonpointer_exact_env(
                    f"rbb4-{label}", f"20261227T0623{idx}0Z_rb4cwd{idx}ab"
                )
                target_cwd = root if idx == 0 else repo_cwd
                os.chdir(str(target_cwd))
                try:
                    self.assertEqual(Path(os.getcwd()).resolve(), target_cwd.resolve())
                    body_target = repo.resolve_intent_result_path("cable_loss", intent["result_path"])
                    sha_before = hashlib.sha256(body_target.read_bytes()).hexdigest()
                    manifest_path = Path(runs_repo.layout(intent["run_id"]).manifest_path)
                    manifest_before = manifest_path.read_bytes()
                    counting = _CountingRecorder(recorder)

                    outcome = reconcile_publish_windows(
                        store, repo, counting, "cable_loss", sid
                    )
                    self.assertEqual(outcome.window, "W1", outcome)
                    self.assertEqual(outcome.windows, ("W1", "W6"))
                    self.assertTrue(outcome.success, outcome)
                    self.assertEqual(outcome.delivery_status, "PENDING_DELIVERY")
                    self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)
                    self.assertEqual(outcome.intent["status"], "registered")
                    self.assertEqual(store.read_publish_intents(sid)[0]["status"], "registered")
                    # 正文 SHA 不变、不重复写正文/manifest
                    self.assertEqual(hashlib.sha256(body_target.read_bytes()).hexdigest(), sha_before)
                    self.assertEqual(body_target.read_bytes(), plan.body)
                    self.assertEqual(counting.calls, [])
                    self.assertEqual(manifest_path.read_bytes(), manifest_before)
                finally:
                    os.chdir(str(repo_cwd))

    def test_rb_b4_nonpointer_negatives_still_refused_under_any_cwd(self):
        repo_cwd = Path.cwd()
        for label in ("cwd_root", "cwd_external"):
            with self.subTest(cwd=label):
                root, store, repo, runs_repo, recorder, sid, intent, plan = self._prepare_nonpointer_exact_env(
                    f"rbb4-neg-{label}", f"20261227T0624{0 if label=='cwd_root' else 1}0Z_rb4neg{label[:3]}"
                )
                target = repo.resolve_intent_result_path("cable_loss", intent["result_path"])
                # 篡改正文 SHA：改成同 DTO 但数据不同
                doc = dict(plan.document)
                doc["cable_losses"] = {"1.0": {k: 88.8 for k in doc["cable_losses"]["1.0"]}}
                bad_bytes = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                target.write_bytes(bad_bytes)
                os.chdir(str(root if label == "cwd_root" else repo_cwd))
                try:
                    counting = _CountingRecorder(recorder)
                    outcome = reconcile_publish_windows(store, repo, counting, "cable_loss", sid)
                    self.assertFalse(outcome.success)
                    self.assertEqual(outcome.window, "W7")
                    self.assertNotIn("W1", outcome.windows)
                    self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
                    self.assertNotEqual(store.read_publish_intents(sid)[0]["status"], "registered")
                    self.assertEqual(counting.calls, [])
                    self.assertEqual(target.read_bytes(), bad_bytes)
                finally:
                    os.chdir(str(repo_cwd))

    # ------------------------------------------------------------------ RB-B6

    def _w1_env(self, subname: str, run_id: str):
        root = self.root / subname
        store, repo, runs_repo, recorder, _ = _ensure_run(root, run_id=run_id)
        sid = make_cable_task(store, run_id=run_id)
        publish_formal_result(
            store, repo, recorder, "cable_loss", sid, None, advance_delivery_status=False
        )
        with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
            raw.execute(
                "UPDATE publish_intents SET status='pending' WHERE stage_task_id=?", (sid,)
            )
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertEqual(store.read_publish_intents(sid)[0]["status"], "pending")
        return root, store, repo, runs_repo, recorder, sid

    def _w3_w4_w5_env(self, subname: str, run_id: str, kind: str):
        root = self.root / subname
        store, repo, runs_repo, recorder, _ = _ensure_run(root, run_id=run_id)
        sid = make_amp_task(store, run_id=run_id)
        publish_formal_result(
            store, repo, recorder, "amplifier", sid, None, advance_delivery_status=False
        )
        sr = runs_repo.load_manifest(run_id).stage("amplifier").result
        comp = _write_real_artifacts(runs_repo, run_id, sr, "amplifier")
        if kind == "W4":
            # W4: manifest result 已登记、PENDING_DELIVERY、无 artifact 记录
            store.transition_delivery_status(DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_DELIVERY,
                facts=DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
            ))
        elif kind == "W3":
            # W3: manifest result 已登记、PENDING_DELIVERY、两 artifact 均 completed 且文件核对通过
            _set_artifacts(runs_repo, run_id, comp)
            store.transition_delivery_status(DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_DELIVERY,
                facts=DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
            ))
        elif kind == "W5":
            # W5: manifest result 已登记、REPAIRING、两 artifact completed
            _set_artifacts(runs_repo, run_id, comp)
            store.transition_delivery_status(DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_DELIVERY,
                facts=DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
            ))
            store.transition_delivery_status(DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                target=TaskDeliveryStatus.REPAIRING,
                facts=DeliveryFacts(formal_result_registered=True, completed_artifact_issue=True, explicit_repair=True),
                delivery_reason="w5-setup",
            ))
        elif kind == "W2":
            # W2: PENDING_DELIVERY + 两 artifact 记录齐全且含 failed（manifest 原本无记录，直接构造干净元组）
            recs = (
                ArtifactRecord(
                    kind=ArtifactKind.CSV, status=ArtifactStatus.FAILED,
                    source_result=sr, error="csv failed",
                ),
                ArtifactRecord(
                    kind=ArtifactKind.REPORT, status=ArtifactStatus.PENDING,
                    source_result=sr,
                ),
            )
            runs_repo.mutate_manifest(
                run_id,
                lambda m, r=recs: dataclasses.replace(m, artifacts=tuple(r)),
                operation="w2-setup-failed-pending",
            )
            store.transition_delivery_status(DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_DELIVERY,
                facts=DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
            ))
        elif kind == "W7":
            # W7: DELIVERY_FAILED 但 manifest 无 failed 产物（显式矛盾）或 caller intent 冲突
            pass
        return root, store, repo, runs_repo, recorder, sid

    def test_rb_b6_quickcheck_fail_legal_delivery_status_all_windows_and_recover_publish(self):
        run_counter = 0

        def next_run_id() -> str:
            nonlocal run_counter
            run_counter += 1
            return f"20261227T0625{run_counter:02d}0Z_b6{run_counter:05d}"[:26]

        # 覆盖 W1 / W2 / W3 / W4 / W5 / W7 / CONTINUE_R / NOT_PUBLISHING（MEASURING）八种窗口
        cases = (
            "W1", "W2", "W3", "W4", "W5", "W7", "CONTINUE_R", "MEASURING",
        )
        for case in cases:
            for action in ("reconcile", "recover", "recover_no_advance", "publish"):
                with self.subTest(case=case, action=action):
                    run_id = next_run_id()
                    sub = self.root / f"b6-{case}-{action}"
                    if case == "W1":
                        root, store, repo, runs_repo, recorder, sid = self._w1_env(f"{case}-{action}", run_id)
                    elif case in ("W2", "W3", "W4", "W5", "W7"):
                        root, store, repo, runs_repo, recorder, sid = self._w3_w4_w5_env(
                            f"{case}-{action}", run_id, case
                        )
                    elif case == "CONTINUE_R":
                        root = self.root / f"{case}-{action}"
                        store, repo, runs_repo, recorder, _ = _ensure_run(root, run_id=run_id)
                        sid = make_cable_task(store, run_id=run_id)
                        prepare_publish_intent(store, sid, None)
                    else:
                        root = self.root / f"{case}-{action}"
                        store, repo, runs_repo, recorder, _ = _ensure_run(root, run_id=run_id)
                        sid = make_cable_task(store, run_id=run_id, to_pending=False)

                    if case == "W7":
                        # 给 caller 传入公式不符候选 intent，制造 W7 冲突（库本身 intent 仍 pending）
                        caller_intent = dict(store.read_publish_intents(sid)[0])
                        caller_intent["created_at"] = "2026-12-27T23:59:59Z"
                    else:
                        caller_intent = None

                    db_path = store._path
                    # 破坏兄弟表/行的 CHECK（delivery_states.updated_at 非时间格式），目标 delivery_status 合法
                    sib_sqls = [
                        ("UPDATE delivery_states SET updated_at='NOT-A-TS' WHERE stage_task_id=?", (sid,))
                    ]
                    with self._corrupt_quick_check_keeper(db_path, sib_sqls):
                        status_before = _raw_task_status_and_reason(db_path, sid)
                        intents_before = tuple(dict(r) for r in store.read_publish_intents(sid))
                        files_before = _db_files_snapshot(db_path)
                        stage_files_before = self._stage_dir_snapshot(root)
                        run_files_before = self._task_dir_snapshot(runs_repo, run_id)
                        manifest_before = Path(runs_repo.layout(run_id).manifest_path).read_bytes()

                        ledger: list = []
                        sink = lambda e: ledger.append(dict(e))

                        if action == "reconcile":
                            kw = {"intent": caller_intent} if caller_intent is not None else {}
                            outcome = reconcile_publish_windows(
                                store, repo, recorder, stage_for(sid), sid,
                                ledger_sink=sink, **kw,
                            )
                            self.assertFalse(outcome.success, f"{case} 在 quick_check 失败时绝不可返回 success=True: {outcome}")
                            self.assertNotIn("W1", outcome.windows if outcome.success else ())
                            if case != "W7":
                                self.assertEqual(outcome.windows, ("W7",) if outcome.window == "W7" else outcome.windows)
                            self.assertTrue(outcome.ledger_entries)
                            self._assert_store_zero_writes_and_ledger(
                                db_path, files_before, ledger, ledger,
                                chosen_outcome_entries=outcome.ledger_entries,
                            )
                        elif action in ("recover", "recover_no_advance"):
                            # recover 支持结构化非成功 RecoveryOutcome，要求不抛裸异常且返回 success=False
                            out_rec = recover_publish_intent(
                                store, repo, recorder, stage_for(sid), sid,
                                ledger_sink=sink,
                                advance_delivery_status=(action == "recover"),
                            )
                            self.assertFalse(out_rec.success, f"{case}/{action} 不可成功: {out_rec}")
                            self.assertTrue(out_rec.ledger_entries)
                            self._assert_store_zero_writes_and_ledger(
                                db_path, files_before, ledger, ledger,
                                chosen_outcome_entries=out_rec.ledger_entries,
                            )
                        else:
                            with self.assertRaises(FormalPublishError) as caught:
                                publish_formal_result(
                                    store, repo, recorder, stage_for(sid), sid, None,
                                    ledger_sink=sink,
                                )
                            self.assertIsNotNone(caught.exception.reason_code)
                            self.assertIsInstance(caught.exception.reason_code, str)
                            self.assertTrue(caught.exception.reason_code.strip())
                            self.assertTrue(ledger, f"{case}/publish 抛异常前必须已回调 ledger_sink")
                            self._assert_store_zero_writes_and_ledger(
                                db_path, files_before, ledger, ledger
                            )

                        # 库状态、intent、正式文件、manifest 全部零变化
                        self.assertEqual(_raw_task_status_and_reason(db_path, sid), status_before)
                        self.assertEqual(
                            tuple(dict(r) for r in store.read_publish_intents(sid)), intents_before
                        )
                        self.assertEqual(self._stage_dir_snapshot(root), stage_files_before)
                        self.assertEqual(self._task_dir_snapshot(runs_repo, run_id), run_files_before)
                        self.assertEqual(
                            Path(runs_repo.layout(run_id).manifest_path).read_bytes(), manifest_before
                        )
                        self.assertEqual(_db_files_snapshot(db_path), files_before)

    def test_rb_b6_bogus_status_recover_and_publish_zero_writes_and_ledger(self):
        for idx, mode in enumerate(("recover", "recover_no_advance", "publish", "prepare_direct")):
            with self.subTest(mode=mode):
                run_id = f"20261227T0630{idx:02d}0Z_bogus{idx:02d}abcd"
                root = self.root / f"bogus-{mode}"
                store, repo, runs_repo, recorder, _ = _ensure_run(root, run_id=run_id)
                sid = make_cable_task(store, run_id=run_id)
                prepare_publish_intent(store, sid, None)
                with self._corrupt_quick_check_keeper(
                    store._path,
                    [("UPDATE stage_tasks SET delivery_status='BOGUS_STATUS' WHERE stage_task_id=?", (sid,))],
                ):
                    status_before = _raw_task_status_and_reason(store._path, sid)
                    self.assertEqual(status_before[0], "BOGUS_STATUS")
                    intents_before = tuple(dict(r) for r in store.read_publish_intents(sid))
                    files_before = _db_files_snapshot(store._path)
                    stage_files_before = self._stage_dir_snapshot(root)
                    run_files_before = self._task_dir_snapshot(runs_repo, run_id)
                    manifest_before = Path(runs_repo.layout(run_id).manifest_path).read_bytes()
                    ledger: list = []

                    if mode in ("recover", "recover_no_advance"):
                        out = recover_publish_intent(
                            store, repo, recorder, "cable_loss", sid,
                            ledger_sink=lambda e: ledger.append(dict(e)),
                            advance_delivery_status=(mode == "recover"),
                        )
                        self.assertFalse(out.success, out)
                        self.assertTrue(out.ledger_entries)
                    else:
                        with self.assertRaises(FormalPublishError) as caught:
                            if mode == "publish":
                                publish_formal_result(
                                    store, repo, recorder, "cable_loss", sid, None,
                                    ledger_sink=lambda e: ledger.append(dict(e)),
                                )
                            else:
                                prepare_publish_intent(
                                    store, sid, None,
                                    ledger_sink=lambda e: ledger.append(dict(e)),
                                )
                        self.assertTrue(caught.exception.reason_code)

                    self.assertTrue(ledger, f"{mode} 必须先回调 ledger_sink")
                    self.assertEqual(_raw_task_status_and_reason(store._path, sid), status_before)
                    self.assertEqual(
                        tuple(dict(r) for r in store.read_publish_intents(sid)), intents_before
                    )
                    self.assertEqual(_db_files_snapshot(store._path), files_before)
                    self.assertEqual(self._stage_dir_snapshot(root), stage_files_before)
                    self.assertEqual(self._task_dir_snapshot(runs_repo, run_id), run_files_before)
                    self.assertEqual(
                        Path(runs_repo.layout(run_id).manifest_path).read_bytes(), manifest_before
                    )

    def test_rb_b6_underlying_store_write_primitives_enforce_structural_quick_check(self):
        # 底层 store.transition_delivery_status 与 mark_publish_intent 自身不绕过 quick_check
        sub = self.root / "store-structural"
        store, repo, runs_repo, recorder, _ = _ensure_run(sub, run_id="20261227T063100Z_prim01abc")
        sid = make_cable_task(store, run_id="20261227T063100Z_prim01abc")
        intent, _ = prepare_publish_intent(store, sid, None)

        with self._corrupt_quick_check_keeper(
            store._path,
            [("UPDATE progress_snapshots SET committed_valid_points=-1 WHERE stage_task_id=?", (sid,))],
        ):
            files_before = _db_files_snapshot(store._path)
            with self.assertRaises(ResumeStoreCorruptionError):
                store.transition_delivery_status(DeliveryTransitionRequest(
                    stage_task_id=sid,
                    expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                    target=TaskDeliveryStatus.PENDING_DELIVERY,
                    facts=DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
                ))
            with self.assertRaises(ResumeStoreCorruptionError):
                store.mark_publish_intent(
                    sid, intent["operation_id"], status="registered"
                )
            self.assertEqual(_db_files_snapshot(store._path), files_before)
        self.assertEqual(
            _raw_task_status_and_reason(store._path, sid)[0], "PENDING_PUBLISH"
        )
        self.assertEqual(store.read_publish_intents(sid)[0]["status"], "pending")


    def test_rb_b6_residual_uncheckpointed_wal_without_keeper_zero_bytes_change(self):
        # 真实模拟崩溃/外部写入后 WAL 帧尚未 checkpoint 到主库、且调用前无任何活跃连接持有 WAL：
        # 预检绝不能因打开原库最后一个 mode=rw 连接而触发 checkpoint 改写 DB/WAL/SHM 字节。
        for case_tag, bad_sql in (
            ("bogus", "UPDATE stage_tasks SET delivery_status='BOGUS_STATUS' WHERE stage_task_id=?"),
            ("check", "UPDATE delivery_states SET updated_at='NOT-A-TS' WHERE stage_task_id=?"),
        ):
            with self.subTest(residual_wal=case_tag):
                run_id = f"20261227T0701{0 if case_tag == 'bogus' else 1}0Z_rwal{case_tag}"[:26]
                root = self.root / f"residual-{case_tag}"
                store, repo, runs_repo, recorder, _ = _ensure_run(root, run_id=run_id)
                sid = make_cable_task(store, run_id=run_id)
                prepare_publish_intent(store, sid, None)
                db_path = store._path

                w = sqlite3.connect(str(db_path), isolation_level=None)
                w.execute("PRAGMA journal_mode=WAL")
                w.execute("PRAGMA wal_autocheckpoint=0")
                ro_hold = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None)
                ro_hold.execute("BEGIN")
                ro_hold.execute("SELECT count(*) FROM resume_meta").fetchone()
                w.execute("PRAGMA ignore_check_constraints = ON")
                w.execute("BEGIN IMMEDIATE")
                w.execute(bad_sql, (sid,))
                w.execute("COMMIT")
                # 在 w 与 ro_hold 仍持库时先读基线状态（避免第三连接最后关闭触发 checkpoint）
                before_intents_status = _raw_task_status_and_reason(db_path, sid)
                w.close()
                ro_hold.close()
                # 此刻库内无任何活跃连接，未 checkpoint 的 WAL 仍在磁盘上
                wal_file = Path(str(db_path) + "-wal")
                self.assertTrue(wal_file.is_file() and wal_file.stat().st_size > 0)
                before_stage_files = self._stage_dir_snapshot(root)
                manifest_before = Path(runs_repo.layout(run_id).manifest_path).read_bytes()
                before = _db_files_snapshot(db_path)

                ledger = []
                out = reconcile_publish_windows(
                    store, repo, recorder, "cable_loss", sid,
                    ledger_sink=lambda e: ledger.append(dict(e)),
                )
                self.assertFalse(out.success)
                self.assertTrue(out.ledger_entries)
                self.assertTrue(ledger)
                # 先做三文件字节快照对比（含 -wal/-shm 存在性与 SHA），验证预检本身 100% 零触原库。
                self.assertEqual(_db_files_snapshot(db_path), before)
                self.assertEqual(_raw_task_status_and_reason(db_path, sid), before_intents_status)
                self.assertEqual(self._stage_dir_snapshot(root), before_stage_files)
                self.assertEqual(
                    Path(runs_repo.layout(run_id).manifest_path).read_bytes(), manifest_before
                )

                # recover / publish 同样严格零字节写
                before3 = _db_files_snapshot(db_path)
                out_r = recover_publish_intent(store, repo, recorder, "cable_loss", sid)
                self.assertFalse(out_r.success)
                self.assertEqual(_db_files_snapshot(db_path), before3)
                with self.assertRaises(FormalPublishError) as caught:
                    publish_formal_result(store, repo, recorder, "cable_loss", sid, None)
                self.assertTrue(caught.exception.reason_code)
                self.assertEqual(_db_files_snapshot(db_path), before3)


class S41NB1NB2ReworkTests(unittest.TestCase):
    """第三轮复审 NB-1（recover 首次 no-intent R5 持久化）与 NB-2（续发摘要冲突台账）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    @staticmethod
    def _all_result_tree_files(root: Path) -> dict[str, bytes]:
        test_results = root / "test_results"
        if not test_results.exists():
            return {}
        return {
            str(p.relative_to(test_results)).replace("\\", "/"): p.read_bytes()
            for p in sorted(test_results.rglob("*"))
            if p.is_file()
        }

    @staticmethod
    def _quick_check_ok(db_path: Path) -> list[str]:
        with closing(sqlite3.connect(str(db_path), isolation_level=None)) as raw:
            return [str(r[0]) for r in raw.execute("PRAGMA quick_check").fetchall()]

    def test_nb1_recover_no_intent_unrebuildable_persists_all_null_unresolved_and_ledger(self):
        def corrupt_point_json(raw, sid):
            raw.execute("UPDATE points SET values_json='{broken' WHERE stage_task_id=?", (sid,))

        def corrupt_point_non_object(raw, sid):
            raw.execute('UPDATE points SET values_json=\'"bad"\' WHERE stage_task_id=?', (sid,))

        def corrupt_frozen_json(raw, sid):
            bad = b'{"run_config": broken'
            raw.execute(
                "UPDATE frozen_documents SET body=?, byte_size=?, sha256=? "
                "WHERE stage_task_id=? AND kind='config'",
                (bad, len(bad), hashlib.sha256(bad).hexdigest(), sid),
            )

        def corrupt_frozen_sha(raw, sid):
            raw.execute(
                "UPDATE frozen_documents SET sha256=? WHERE stage_task_id=? AND kind='config'",
                ("0" * 64, sid),
            )

        cases = (
            ("point_json", corrupt_point_json, "point_json_corrupt"),
            ("point_non_object", corrupt_point_non_object, "point_json_corrupt"),
            ("frozen_json", corrupt_frozen_json, "frozen_document_corrupt"),
            ("frozen_sha", corrupt_frozen_sha, "frozen_document_corrupt"),
        )
        for idx, (kind, corruptor, expected_reason) in enumerate(cases):
            with self.subTest(corruption=kind):
                run_id = f"20261227T085{idx}00Z_nb1c{idx}"
                sub = self.root / f"nb1-{kind}"
                store, repo, runs_repo, recorder, _ = _ensure_run(sub, run_id=run_id)
                sid = make_cable_task(store, run_id=run_id)
                self.assertEqual(store.read_publish_intents(sid), ())
                self.assertEqual(
                    store.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                )
                formal_before = _formal_files(sub)
                tree_before = self._all_result_tree_files(sub)
                manifest_path = Path(runs_repo.layout(run_id).manifest_path)
                manifest_before = manifest_path.read_bytes()

                with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
                    corruptor(raw, sid)
                # 物理完整性预检必须仍通过（仅应用层数据不可重建，非物理 CHECK 失败）
                self.assertEqual(self._quick_check_ok(store._path), ["ok"])

                ledger: list = []
                out = recover_publish_intent(
                    store, repo, recorder, "cable_loss", sid,
                    ledger_sink=lambda e: ledger.append(dict(e)),
                )
                self.assertFalse(out.success)
                self.assertEqual(out.rule, "R5")
                self.assertEqual(out.reason, expected_reason)
                self.assertIsNotNone(out.intent)
                self.assertEqual(out.intent["status"], "unresolved")
                self.assertEqual(out.intent["reason"], expected_reason)
                self.assertTrue(out.intent["operation_id"])
                for col in PRECOMPUTED_COLS:
                    self.assertIsNone(out.intent[col], f"out.intent 的 {col} 必须为 NULL")

                self.assertTrue(ledger)
                self.assertTrue(out.ledger_entries)
                self.assertEqual(len(ledger), len(out.ledger_entries))
                for entry in ledger:
                    self.assertEqual(entry.get("reason"), expected_reason)
                    self.assertTrue(entry.get("detection_entry"))
                    self.assertTrue(entry.get("handling_step"))

                rows = store.read_publish_intents(sid)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "unresolved")
                self.assertEqual(rows[0]["reason"], expected_reason)
                self.assertEqual(rows[0]["operation_id"], out.intent["operation_id"])
                for col in PRECOMPUTED_COLS:
                    self.assertIsNone(rows[0][col], col)
                self.assertEqual(
                    store.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                )
                self.assertEqual(_formal_files(sub), formal_before)
                self.assertEqual(self._all_result_tree_files(sub), tree_before)
                self.assertEqual(manifest_path.read_bytes(), manifest_before)
                self.assertEqual(
                    runs_repo.load_manifest(run_id).stage("cable_loss").status,
                    StageStatus.PENDING,
                )

                # 重启后 unresolved / 非空 reason / 八列 NULL 保留，且持久 unresolved 收敛
                reopened, repo_r, runs_repo_r, recorder_r, _ = _reopen_env(sub, run_id=run_id)
                after = reopened.read_publish_intents(sid)
                self.assertEqual(len(after), 1)
                self.assertEqual(after[0]["status"], "unresolved")
                self.assertEqual(after[0]["reason"], expected_reason)
                for col in PRECOMPUTED_COLS:
                    self.assertIsNone(after[0][col], f"重启后 {col} 必须仍为 NULL")
                with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
                    cnt = raw.execute(
                        "SELECT count(*) FROM publish_intents WHERE stage_task_id=? "
                        "AND status='unresolved' AND length(trim(reason)) > 0",
                        (sid,),
                    ).fetchone()[0]
                self.assertEqual(cnt, 1)

                # 再次 recover 重入：仍安全非成功、保留首因、行数不膨胀、不写文件/manifest
                ledger_re: list = []
                out_re = recover_publish_intent(
                    reopened, repo_r, recorder_r, "cable_loss", sid,
                    ledger_sink=lambda e: ledger_re.append(dict(e)),
                )
                self.assertFalse(out_re.success)
                self.assertEqual(out_re.rule, "R5")
                self.assertIsNotNone(out_re.intent)
                self.assertEqual(out_re.intent["status"], "unresolved")
                self.assertTrue(ledger_re)
                after_re = reopened.read_publish_intents(sid)
                self.assertEqual(len(after_re), 1)
                self.assertEqual(after_re[0]["status"], "unresolved")
                self.assertEqual(after_re[0]["reason"], expected_reason)
                self.assertEqual(
                    reopened.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                )
                self.assertEqual(_formal_files(sub), formal_before)
                self.assertEqual(runs_repo_r.load_manifest(run_id).stage("cable_loss").status, StageStatus.PENDING)
                self.assertEqual(manifest_path.read_bytes(), manifest_before)

    def test_nb2_publish_digest_conflict_emits_ledger_once_and_keeps_eight_cols(self):
        mismatch_modes = ("point_value_changed", "intent_sha_mutated")
        for idx, mode in enumerate(mismatch_modes):
            with self.subTest(mode=mode):
                run_id = f"20261227T086{idx}00Z_nb2c{idx}"
                sub = self.root / f"nb2-{mode}"
                store, repo, runs_repo, recorder, _ = _ensure_run(sub, run_id=run_id)
                sid = make_cable_task(store, run_id=run_id)
                intent_row, plan = prepare_publish_intent(store, sid, None)
                self.assertEqual(intent_row["status"], "pending")
                eight_before = {col: intent_row[col] for col in PRECOMPUTED_COLS}
                for col, val in eight_before.items():
                    self.assertIsNotNone(val, col)
                op_id_before = intent_row["operation_id"]
                formal_before = _formal_files(sub)
                tree_before = self._all_result_tree_files(sub)
                manifest_path = Path(runs_repo.layout(run_id).manifest_path)
                manifest_before = manifest_path.read_bytes()

                if mode == "point_value_changed":
                    with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
                        sel = raw.execute(
                            "SELECT values_json FROM points WHERE stage_task_id=? "
                            "AND scan_round=2 AND path='path1' AND frequency_ghz=1.0 LIMIT 1",
                            (sid,),
                        ).fetchone()
                    values = json.loads(sel[0])
                    new_loss = float(values["loss_db"]) + 2.5
                    values["loss_db"] = new_loss
                    values["raw_dbm"] = -new_loss
                    new_json = json.dumps(values, ensure_ascii=False, sort_keys=True)
                    with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
                        raw.execute(
                            "UPDATE points SET values_json=? WHERE stage_task_id=? "
                            "AND scan_round=2 AND path='path1' AND frequency_ghz=1.0",
                            (new_json, sid),
                        )
                else:
                    with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
                        raw.execute(
                            "UPDATE publish_intents SET planned_sha256=? "
                            "WHERE stage_task_id=? AND operation_id=?",
                            ("f" * 64, sid, op_id_before),
                        )
                    # 库内被外部篡改的列以当前持久值为准，其余七列必须保留
                    eight_before = {
                        col: ("f" * 64 if col == "planned_sha256" else eight_before[col])
                        for col in PRECOMPUTED_COLS
                    }

                self.assertEqual(self._quick_check_ok(store._path), ["ok"])
                ledger: list = []
                with self.assertRaises(PublishIntentConflictError) as caught:
                    publish_formal_result(
                        store, repo, recorder, "cable_loss", sid, None,
                        ledger_sink=lambda e: ledger.append(dict(e)),
                    )
                self.assertEqual(caught.exception.reason_code, "publish_digest_conflict")

                # 首次检测：抛错前 ledger_sink 已收到恰好 1 条完整台账（避免后续无限重复）
                self.assertEqual(len(ledger), 1)
                entry = ledger[0]
                self.assertEqual(entry.get("reason"), "publish_digest_conflict")
                self.assertTrue(entry.get("detection_entry"))
                self.assertTrue(entry.get("handling_step"))
                self.assertTrue(entry.get("responsible"))

                rows = store.read_publish_intents(sid)
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(row["status"], "unresolved")
                self.assertEqual(row["reason"], "publish_digest_conflict")
                self.assertEqual(row["operation_id"], op_id_before)
                for col, val in eight_before.items():
                    self.assertEqual(row[col], val, f"已有行的八列预计算值必须保留: {col}")
                self.assertEqual(
                    store.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                )
                self.assertEqual(_formal_files(sub), formal_before)
                self.assertEqual(self._all_result_tree_files(sub), tree_before)
                self.assertEqual(manifest_path.read_bytes(), manifest_before)

                # 重启后：unresolved、八列、PENDING_PUBLISH、文件/manifest 全部保持
                reopened, repo_r, runs_repo_r, recorder_r, _ = _reopen_env(sub, run_id=run_id)
                r_rows = reopened.read_publish_intents(sid)
                self.assertEqual(len(r_rows), 1)
                self.assertEqual(r_rows[0]["status"], "unresolved")
                self.assertEqual(r_rows[0]["reason"], "publish_digest_conflict")
                for col, val in eight_before.items():
                    self.assertEqual(r_rows[0][col], val, col)
                self.assertEqual(
                    reopened.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                )
                self.assertEqual(_formal_files(sub), formal_before)
                self.assertEqual(manifest_path.read_bytes(), manifest_before)
                self.assertEqual(
                    runs_repo_r.load_manifest(run_id).stage("cable_loss").status,
                    StageStatus.PENDING,
                )

                # 已有旧 unresolved 的重试：继续安全非成功，且不重复刷 ledger（无无限重复台账）
                retry_ledger: list = []
                with self.assertRaises(PublishIntentConflictError) as retry_caught:
                    publish_formal_result(
                        reopened, repo_r, recorder_r, "cable_loss", sid, None,
                        ledger_sink=lambda e: retry_ledger.append(dict(e)),
                    )
                self.assertEqual(retry_caught.exception.reason_code, "publish_digest_conflict")
                self.assertEqual(retry_ledger, [])
                r_rows_after = reopened.read_publish_intents(sid)
                self.assertEqual(len(r_rows_after), 1)
                self.assertEqual(r_rows_after[0]["status"], "unresolved")
                self.assertEqual(r_rows_after[0]["reason"], "publish_digest_conflict")
                for col, val in eight_before.items():
                    self.assertEqual(r_rows_after[0][col], val, col)
                self.assertEqual(
                    reopened.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                )
                self.assertEqual(_formal_files(sub), formal_before)
                self.assertEqual(self._all_result_tree_files(sub), tree_before)
                self.assertEqual(manifest_path.read_bytes(), manifest_before)


class S41DeliveredArtifactRepairWindowTests(unittest.TestCase):
    """S4.1 裁决回流：DELIVERED 全部 completed 记录但文件缺失/摘要异常进入修复窗口。

    裁决边界：
    - ``DELIVERED`` + manifest CSV/REPORT 均 ``completed`` + 至少一个文件缺失/摘要不符
      → 唯一分类器命中现有修复窗口 W5 扩展，action ``DELIVERED→REPAIRING`` 且 reason 非空；
    - 当前已是 ``REPAIRING`` 且同样损坏 → ``REPAIRING→REPAIRING``+非空 reason（现有 W5 自环）；
    - 记录齐全且文件校验通过 → ``DELIVERED`` 保持 ``CONSISTENT``，``REPAIRING`` 按现有 W5→``DELIVERED``；
    - 半套 pending/failed/not_applicable/completed、状态或 identity 冲突、正式结果未登记、
      不满足明确 completed repair 前提的其它组合 → 仍严格 W7/unresolved。
    所有状态写入只经 ``SqliteResumeStore``，manifest ``completed`` 记录与产物字节不被对账改写。
    """

    STAGES = ("cable_loss", "driver_mapping", "amplifier")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._run_counter = 0

    def _new_env(self, label: str):
        self._run_counter += 1
        run_id = f"20261228T0{self._run_counter // 3600:02d}{(self._run_counter // 60) % 60:02d}{self._run_counter % 60:02d}Z_s41drep"[:26]
        sub_root = self.root / f"{label}_{self._run_counter}"
        store, repo, runs_repo, recorder, layout = _ensure_run(sub_root, run_id=run_id)
        return sub_root, store, repo, runs_repo, recorder, layout, run_id

    @staticmethod
    def _make_stage_task(store, run_id: str, stage: str, *, to_pending: bool = True) -> str:
        if stage == "cable_loss":
            return make_cable_task(store, run_id=run_id, to_pending=to_pending)
        if stage == "driver_mapping":
            return make_driver_task(store, run_id=run_id, to_pending=to_pending)
        return make_amp_task(store, run_id=run_id, to_pending=to_pending)

    def _sibling_state(self, db_path: Path, sid: str) -> tuple:
        with closing(sqlite3.connect(str(db_path))) as raw:
            t_rows = tuple(raw.execute(
                "SELECT * FROM stage_tasks WHERE stage_task_id=?", (sid,)
            ).fetchall())
            d_rows = tuple(raw.execute(
                "SELECT * FROM delivery_states WHERE stage_task_id=?", (sid,)
            ).fetchall())
            intents = tuple(raw.execute(
                "SELECT * FROM publish_intents WHERE stage_task_id=?", (sid,)
            ).fetchall())
        return t_rows, d_rows, intents

    def _publish_delivered_with_completed(self, store, repo, runs_repo, recorder, stage: str, run_id: str, sid: str):
        publish_formal_result(store, repo, recorder, stage, sid, None)
        sr = runs_repo.load_manifest(run_id).stage(stage).result
        self.assertIsNotNone(sr)
        completed = _write_real_artifacts(runs_repo, run_id, sr, stage)
        _set_artifacts(runs_repo, run_id, completed)
        out = reconcile_publish_windows(store, repo, recorder, stage, sid)
        self.assertEqual(out.window, "W3", out)
        self.assertTrue(out.success, out)
        self.assertEqual(out.delivery_status, "DELIVERED")
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)
        return sr, completed

    # -- 1. 纯分类器边界矩阵 --------------------------------------------------

    def test_pure_classifier_delivered_completed_damaged_extends_w5_and_keeps_w7_boundaries(self):
        base = dict(
            stage_task_id=f"{RUN_ID}:amplifier",
            delivery_status=TaskDeliveryStatus.DELIVERED.value,
            intent_present=True,
            intent_status="registered",
            manifest_has_result=True,
            manifest_registered=True,
            csv_status="completed",
            report_status="completed",
            completed_files_verified=False,
        )
        # 正例：DELIVERED + 两 completed + 文件缺失/摘要未通过 → W5 扩展，DELIVERED→REPAIRING + reason
        for intent_status in ("pending", "registered", None):
            f = ReconciliationFacts(**{**base, "intent_status": intent_status, "intent_present": intent_status is not None})
            d = classify_reconciliation_window(f)
            self.assertEqual(d.window, "W5", d)
            self.assertEqual(d.windows, ("W5",), d)
            self.assertNotIn("W7", d.windows)
            self.assertEqual(d.target_status, TaskDeliveryStatus.REPAIRING.value)
            self.assertEqual(d.action, "to_repairing")
            self.assertTrue(d.reason and str(d.reason).strip(), d)
            self.assertFalse(d.w6_applied, d)

        # 记录齐全且文件校验通过时 DELIVERED 保持 CONSISTENT
        d_ok = classify_reconciliation_window(ReconciliationFacts(**{**base, "completed_files_verified": True}))
        self.assertEqual(d_ok.window, "CONSISTENT")
        self.assertEqual(d_ok.target_status, TaskDeliveryStatus.DELIVERED.value)
        self.assertEqual(d_ok.action, "none")
        self.assertFalse(d_ok.w6_applied)

        # REPAIRING：同样损坏保持 REPAIRING→REPAIRING+reason；校验通过按现有 W5→DELIVERED
        d_rep_bad = classify_reconciliation_window(ReconciliationFacts(**{
            **base, "delivery_status": TaskDeliveryStatus.REPAIRING.value,
        }))
        self.assertEqual(d_rep_bad.window, "W5")
        self.assertEqual(d_rep_bad.target_status, TaskDeliveryStatus.REPAIRING.value)
        self.assertEqual(d_rep_bad.action, "repair_failed_keep")
        self.assertTrue(d_rep_bad.reason and str(d_rep_bad.reason).strip())
        self.assertNotIn("W7", d_rep_bad.windows)

        d_rep_ok = classify_reconciliation_window(ReconciliationFacts(**{
            **base, "delivery_status": TaskDeliveryStatus.REPAIRING.value,
            "completed_files_verified": True,
        }))
        self.assertEqual(d_rep_ok.window, "W5")
        self.assertEqual(d_rep_ok.target_status, TaskDeliveryStatus.DELIVERED.value)
        self.assertEqual(d_rep_ok.action, "repair_to_delivered")

        # 严格 W7 反例：半套 pending/failed/not_applicable/completed、结果未登记、identity/元数据冲突等
        w7_overrides = (
            {"csv_status": "pending", "report_status": "pending"},
            {"csv_status": "failed", "report_status": "pending"},
            {"csv_status": "pending", "report_status": "failed"},
            {"csv_status": "failed", "report_status": "failed"},
            {"csv_status": "not_applicable", "report_status": "not_applicable"},
            # 半套记录：即使有一条 completed 且文件损坏也不满足明确 completed repair 前提
            {"csv_status": "completed", "report_status": None, "completed_files_verified": False},
            {"csv_status": None, "report_status": "completed", "completed_files_verified": False},
            {"csv_status": "completed", "report_status": "pending", "completed_files_verified": False},
            {"csv_status": "completed", "report_status": "failed", "completed_files_verified": False},
            {"csv_status": "completed", "report_status": "not_applicable", "completed_files_verified": False},
            {"csv_status": None, "report_status": None, "completed_files_verified": False},
            {"manifest_registered": False, "manifest_has_result": False},
            {"manifest_registered": False, "manifest_has_result": True},
            {"manifest_result_conflict": True},
            {"fixed_metadata_valid": False},
            {"intent_metadata_valid": False},
            {"presence_exists": False},
            {"presence_retired": True},
            {"extra_artifact_facts": True},
            {"delivery_status": "BOGUS_STATUS"},
        )
        for override in w7_overrides:
            with self.subTest(w7_override=override):
                d_w7 = classify_reconciliation_window(ReconciliationFacts(**{**base, **override}))
                self.assertEqual(d_w7.window, "W7", override)
                self.assertEqual(d_w7.windows, ("W7",), override)
                self.assertIsNone(d_w7.target_status, override)
                self.assertEqual(d_w7.action, "unresolved_no_transition", override)
                self.assertFalse(d_w7.w6_applied, override)
                self.assertTrue(d_w7.reason and str(d_w7.reason).strip(), override)

        # REPAIRING 半套损坏也绝不误放入本扩展（保持原 W7）
        for override in (
            {"delivery_status": "REPAIRING", "csv_status": "completed", "report_status": "pending", "completed_files_verified": False},
            {"delivery_status": "REPAIRING", "csv_status": "completed", "report_status": "failed", "completed_files_verified": False},
            {"delivery_status": "REPAIRING", "csv_status": "pending", "report_status": "failed", "completed_files_verified": False},
            {"delivery_status": "REPAIRING", "csv_status": "not_applicable", "report_status": "not_applicable"},
        ):
            with self.subTest(repairing_half_set_w7=override):
                d_r = classify_reconciliation_window(ReconciliationFacts(**{**base, **override}))
                self.assertEqual(d_r.window, "W7", override)
                self.assertEqual(d_r.windows, ("W7",), override)

    # -- 2. 三类型持久集成：DELIVERED 损坏 → REPAIRING →（修复后）DELIVERED ----

    def test_delivered_completed_file_missing_or_tampered_enters_repairing_and_closes_via_store(self):
        for stage in self.STAGES:
            for damage in ("csv_missing", "report_missing", "csv_tampered", "report_tampered"):
                with self.subTest(stage=stage, damage=damage):
                    sub_root, store, repo, runs_repo, recorder, _layout, run_id = self._new_env(
                        f"{stage}_{damage}"
                    )
                    sid = self._make_stage_task(store, run_id, stage)
                    # 兄弟阶段（选不同于目标的标准阶段）保持独立状态与 intent 供隔离核验。
                    sib_stage = "driver_mapping" if stage != "driver_mapping" else "cable_loss"
                    sib_sid = self._make_stage_task(store, run_id, sib_stage)
                    publish_formal_result(store, repo, recorder, sib_stage, sib_sid, None)

                    sr, comp = self._publish_delivered_with_completed(
                        store, repo, runs_repo, recorder, stage, run_id, sid
                    )
                    csv_rec = next(r for r in comp if r.kind is ArtifactKind.CSV)
                    report_rec = next(r for r in comp if r.kind is ArtifactKind.REPORT)
                    run_dir = runs_repo.layout(run_id).run_directory
                    manifest_path = runs_repo.layout(run_id).manifest_path

                    # 破坏至少一个 completed 文件（缺失或摘要篡改）
                    if damage == "csv_missing":
                        (run_dir / csv_rec.path).unlink()
                    elif damage == "report_missing":
                        (run_dir / report_rec.path).unlink()
                    elif damage == "csv_tampered":
                        (run_dir / csv_rec.path).write_bytes(b"tampered-csv-content")
                    else:
                        (run_dir / report_rec.path).write_bytes(b"tampered-report-content")

                    manifest_bytes_before = manifest_path.read_bytes()
                    manifest_records_before = runs_repo.load_manifest(run_id).artifacts
                    formal_files_before = _formal_files(sub_root)
                    artifact_files_before = {
                        str(p.relative_to(run_dir)).replace("\\", "/"): p.read_bytes()
                        for p in sorted((run_dir / "artifacts").rglob("*"))
                        if p.is_file()
                    }
                    intent_rows_before = store.read_publish_intents(sid)
                    sib_before = self._sibling_state(store._path, sib_sid)
                    self.assertTrue(intent_rows_before)
                    self.assertTrue(all(r["status"] == "registered" for r in intent_rows_before))

                    # 重开 store（模拟跨进程/重启后直接对原始事实执行对账/repair，不预改状态）
                    store, repo, runs_repo, recorder, _layout = _reopen_env(sub_root, run_id=run_id)
                    facts0 = __import__(
                        "application.resume.formal_publish_intent", fromlist=["_collect_reconciliation_facts"]
                    )._collect_reconciliation_facts(
                        store, repo, recorder, coerce_measurement_stage(stage), sid, intent_rows_before[0]
                    )
                    self.assertTrue(facts0.all_completed)
                    self.assertFalse(facts0.completed_files_verified)
                    d0 = classify_reconciliation_window(facts0)
                    self.assertEqual(d0.window, "W5", d0)
                    self.assertEqual(d0.action, "to_repairing", d0)

                    transition_calls = []
                    orig_transition = store.transition_delivery_status

                    def spy_transition(req, *a, _orig=orig_transition, **kw):
                        transition_calls.append(req)
                        return _orig(req, *a, **kw)

                    store.transition_delivery_status = spy_transition  # type: ignore[method-assign]
                    try:
                        out1 = reconcile_publish_windows(store, repo, recorder, stage, sid)
                    finally:
                        store.transition_delivery_status = orig_transition  # type: ignore[method-assign]

                    self.assertEqual(out1.window, "W5", out1)
                    self.assertNotIn("W7", out1.windows)
                    self.assertEqual(out1.decision.action, "to_repairing")
                    self.assertFalse(out1.success, out1)
                    self.assertEqual(out1.delivery_status, "REPAIRING")
                    self.assertTrue(out1.reason and str(out1.reason).strip())
                    self.assertTrue(transition_calls, "必须真实经 store.transition_delivery_status 持久转换")
                    self.assertTrue(any(
                        c.expected_current is TaskDeliveryStatus.DELIVERED
                        and c.target is TaskDeliveryStatus.REPAIRING
                        for c in transition_calls
                    ), transition_calls)

                    row1 = _raw_task_status_and_reason(store._path, sid)
                    self.assertEqual(row1[0], "REPAIRING")
                    self.assertTrue(row1[1] and str(row1[1]).strip(), row1)
                    self.assertEqual(row1[1], out1.reason)
                    # 跨重启持久保持 REPAIRING 与非空 delivery_reason
                    store_re, repo_re, runs_repo_re, recorder_re, _ = _reopen_env(sub_root, run_id=run_id)
                    self.assertEqual(_raw_task_status_and_reason(store_re._path, sid), row1)

                    # intent 保持 registered、八列与元数据原值不变、绝不落 unresolved
                    intents1 = store_re.read_publish_intents(sid)
                    self.assertEqual(intents1, intent_rows_before, "修复窗口不得改写或 unresolved 化 intent")
                    # manifest completed 记录、manifest 字节、正式结果正文与产物现场字节全部不被 S4.1 对账改写
                    self.assertEqual(manifest_path.read_bytes(), manifest_bytes_before)
                    self.assertEqual(runs_repo.load_manifest(run_id).artifacts, manifest_records_before)
                    self.assertEqual(_formal_files(sub_root), formal_files_before)
                    artifacts_now = {
                        str(p.relative_to(run_dir)).replace("\\", "/"): p.read_bytes()
                        for p in sorted((run_dir / "artifacts").rglob("*"))
                        if p.is_file()
                    }
                    self.assertEqual(artifacts_now, artifact_files_before, "对账不修写/不伪造损坏产物文件")
                    self.assertEqual(self._sibling_state(store_re._path, sib_sid), sib_before)

                    # 第二次：当前已是 REPAIRING 且同样损坏 → W5 repair_failed_keep（REPAIRING→REPAIRING+reason）
                    ledger2 = []
                    out2 = reconcile_publish_windows(
                        store_re, repo_re, recorder_re, stage, sid,
                        ledger_sink=lambda e: ledger2.append(dict(e)),
                    )
                    self.assertEqual(out2.window, "W5", out2)
                    self.assertNotIn("W7", out2.windows)
                    self.assertEqual(out2.decision.action, "repair_failed_keep")
                    self.assertFalse(out2.success, out2)
                    self.assertEqual(out2.delivery_status, "REPAIRING")
                    row2 = _raw_task_status_and_reason(store_re._path, sid)
                    self.assertEqual(row2[0], "REPAIRING")
                    self.assertTrue(row2[1] and str(row2[1]).strip())
                    self.assertEqual(row2[1], "repair_artifact_digest_mismatch")
                    self.assertTrue(
                        all(r["status"] == "registered" for r in store_re.read_publish_intents(sid))
                    )
                    self.assertEqual(manifest_path.read_bytes(), manifest_bytes_before)
                    self.assertEqual(_formal_files(sub_root), formal_files_before)
                    self.assertEqual(self._sibling_state(store_re._path, sib_sid), sib_before)

                    # 文件经显式修复恢复为登记摘要后 → 现有 W5 闭环 REPAIRING→DELIVERED，再对账保持 CONSISTENT
                    for rec, orig_bytes in (
                        (csv_rec, f"artifact:{stage}:{ArtifactKind.CSV.value}".encode("utf-8")),
                        (report_rec, f"artifact:{stage}:{ArtifactKind.REPORT.value}".encode("utf-8")),
                    ):
                        (run_dir / rec.path).parent.mkdir(parents=True, exist_ok=True)
                        (run_dir / rec.path).write_bytes(orig_bytes)
                    out3 = reconcile_publish_windows(store_re, repo_re, recorder_re, stage, sid)
                    self.assertEqual(out3.window, "W5", out3)
                    self.assertTrue(out3.success, out3)
                    self.assertEqual(out3.delivery_status, "DELIVERED")
                    self.assertEqual(_raw_task_status_and_reason(store_re._path, sid), ("DELIVERED", None))
                    self.assertTrue(all(r["status"] == "registered" for r in store_re.read_publish_intents(sid)))
                    self.assertEqual(runs_repo.load_manifest(run_id).artifacts, manifest_records_before)

                    out4 = reconcile_publish_windows(store_re, repo_re, recorder_re, stage, sid)
                    self.assertEqual(out4.window, "CONSISTENT")
                    self.assertTrue(out4.success)
                    self.assertEqual(out4.delivery_status, "DELIVERED")
                    self.assertEqual(self._sibling_state(store_re._path, sib_sid), sib_before)

    # -- 3. 持久反例：其它 DELIVERED 组合仍严格 W7/unresolved ----------------

    def test_delivered_half_set_or_identity_conflict_still_strict_w7_persisted(self):
        cases = (
            "half_set_csv_completed_missing_file",
            "half_set_csv_completed_verified",
            "intent_metadata_conflict",
            "manifest_pointer_identity_conflict",
        )
        for case in cases:
            with self.subTest(case=case):
                sub_root, store, repo, runs_repo, recorder, _layout, run_id = self._new_env(f"w7_{case}")
                sid = self._make_stage_task(store, run_id, "amplifier")
                sib_sid = self._make_stage_task(store, run_id, "cable_loss")
                publish_formal_result(store, repo, recorder, "cable_loss", sib_sid, None)
                sr, comp = self._publish_delivered_with_completed(
                    store, repo, runs_repo, recorder, "amplifier", run_id, sid
                )
                run_dir = runs_repo.layout(run_id).run_directory

                if case in ("half_set_csv_completed_missing_file", "half_set_csv_completed_verified"):
                    # 外部矛盾事实现场：DELIVERED 但 manifest 只剩单 CSV completed 记录。
                    # 直接改磁盘 manifest JSON 的 artifacts 列表（仓储 API 禁止删已登记产物记录）。
                    csv_rec = next(r for r in comp if r.kind is ArtifactKind.CSV)
                    manifest_json_path = runs_repo.layout(run_id).manifest_path
                    doc = json.loads(manifest_json_path.read_text(encoding="utf-8"))
                    doc["artifacts"] = [
                        a for a in doc.get("artifacts", ())
                        if a.get("kind") == ArtifactKind.CSV.value
                    ]
                    manifest_json_path.write_text(
                        json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8"
                    )
                    if case == "half_set_csv_completed_missing_file":
                        (run_dir / csv_rec.path).unlink()
                elif case == "intent_metadata_conflict":
                    (run_dir / comp[0].path).unlink()
                    with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
                        raw.execute(
                            "UPDATE publish_intents SET created_at='2026-12-28T09:59:59Z' WHERE stage_task_id=?",
                            (sid,),
                        )
                else:
                    (run_dir / comp[0].path).unlink()
                    # 篡改 manifest 指针文件中的 measurement_id 使 manifest result identity 冲突
                    m_now = runs_repo.load_manifest(run_id)
                    ptr_path = m_now.stage("amplifier").result
                    ptr_abs = run_dir / ptr_path
                    ptr_doc = json.loads(ptr_abs.read_text(encoding="utf-8"))
                    ptr_doc["measurement_id"] = "amplifier_" + "0" * 32
                    ptr_abs.write_text(json.dumps(ptr_doc, ensure_ascii=False, indent=2), encoding="utf-8")

                manifest_bytes_before = runs_repo.layout(run_id).manifest_path.read_bytes()
                formal_before = _formal_files(sub_root)
                artifacts_before = {
                    str(p.relative_to(run_dir)).replace("\\", "/"): p.read_bytes()
                    for p in sorted((run_dir / "artifacts").rglob("*"))
                    if p.is_file()
                }
                sib_before = self._sibling_state(store._path, sib_sid)
                status_before = store.read_summary(sid).delivery_status
                self.assertEqual(status_before, TaskDeliveryStatus.DELIVERED)

                ledger = []
                out1 = reconcile_publish_windows(
                    store, repo, recorder, "amplifier", sid,
                    ledger_sink=lambda e: ledger.append(dict(e)),
                )
                self.assertFalse(out1.success, out1)
                self.assertEqual(out1.window, "W7", (case, out1))
                self.assertEqual(out1.windows, ("W7",), out1)
                self.assertEqual(out1.delivery_status, "DELIVERED")
                self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)
                unres1 = [r for r in store.read_publish_intents(sid) if r["status"] == "unresolved"]
                self.assertTrue(unres1, case)
                self.assertTrue(unres1[0]["reason"])
                self.assertTrue(ledger)
                self.assertEqual(len(ledger), len(out1.ledger_entries))
                self.assertEqual(runs_repo.layout(run_id).manifest_path.read_bytes(), manifest_bytes_before)
                self.assertEqual(_formal_files(sub_root), formal_before)
                self.assertEqual(self._sibling_state(store._path, sib_sid), sib_before)

                # 跨重启再对账：仍 W7、DELIVERED 不变、首个 unresolved reason 不改写
                reason_first = unres1[0]["reason"]
                store_re, repo_re, runs_repo_re, recorder_re, _ = _reopen_env(sub_root, run_id=run_id)
                out2 = reconcile_publish_windows(store_re, repo_re, recorder_re, "amplifier", sid)
                self.assertFalse(out2.success)
                self.assertEqual(out2.window, "W7")
                self.assertEqual(_raw_task_status_and_reason(store_re._path, sid)[0], "DELIVERED")
                unres2 = [r for r in store_re.read_publish_intents(sid) if r["status"] == "unresolved"]
                self.assertTrue(unres2 and all(r["reason"] == reason_first for r in unres2))
                self.assertEqual(self._sibling_state(store_re._path, sib_sid), sib_before)
                artifacts_after = {
                    str(p.relative_to(run_dir)).replace("\\", "/"): p.read_bytes()
                    for p in sorted((run_dir / "artifacts").rglob("*"))
                    if p.is_file()
                }
                self.assertEqual(artifacts_after, artifacts_before)

    def test_delivered_damaged_without_intent_row_reconciles_to_repairing_without_new_intent(self):
        sub_root, store, repo, runs_repo, recorder, _layout, run_id = self._new_env("no_intent_delivered")
        sid = self._make_stage_task(store, run_id, "amplifier")
        sr, comp = self._publish_delivered_with_completed(
            store, repo, runs_repo, recorder, "amplifier", run_id, sid
        )
        # 删除 intent 行，保留已登记的正式结果与 completed 产物记录（模拟无 intent 的 DELIVERED 现场）
        with closing(sqlite3.connect(str(store._path), isolation_level=None)) as raw:
            raw.execute("PRAGMA foreign_keys = ON")
            raw.execute("DELETE FROM publish_intents WHERE stage_task_id=?", (sid,))
        run_dir = runs_repo.layout(run_id).run_directory
        (run_dir / comp[0].path).unlink()
        manifest_before = runs_repo.layout(run_id).manifest_path.read_bytes()

        store_re, repo_re, runs_repo_re, recorder_re, _ = _reopen_env(sub_root, run_id=run_id)
        out = reconcile_publish_windows(store_re, repo_re, recorder_re, "amplifier", sid)
        self.assertEqual(out.window, "W5", out)
        self.assertNotIn("W7", out.windows)
        self.assertEqual(out.decision.action, "to_repairing")
        self.assertEqual(out.delivery_status, "REPAIRING")
        row = _raw_task_status_and_reason(store_re._path, sid)
        self.assertEqual(row[0], "REPAIRING")
        self.assertTrue(row[1] and row[1].strip())
        self.assertEqual(store_re.read_publish_intents(sid), (), "后状态无 intent 行对账不得伪造/插入新 intent")
        self.assertEqual(runs_repo_re.layout(run_id).manifest_path.read_bytes(), manifest_before)


def stage_for(stage_task_id: str) -> str:
    return stage_task_id.rsplit(":", 1)[1]


if __name__ == "__main__":
    unittest.main()
