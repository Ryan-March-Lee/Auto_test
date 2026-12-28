"""S4.2 组合链路的跨进程崩溃恢复、跨存储窗口与阶段隔离集成验收。

全部场景使用临时目录中的真实 ``RunRepository``、``FileStageResultRepository``、
``SqliteResumeStore``、``ResumeSessionOwnership``（S1.4b 会话租约）与
``ResultArchivalService`` / ``ArchiveArtifactGenerator``。进程终止一律通过
``tests/support/process_crash.py`` 的 ``assert_crashes`` 启动 spawn 子进程并以
``os._exit`` 边界终止，绝不依赖进程内重试替代跨进程恢复。

不导入其它 ``tests.integration.test_*`` 模块；不接触真实硬件或业务运行目录。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from application.archival_service import (
    ArchivalRequestError,
    ResultArchivalService,
    archive_completed_stage,
)
from application.dto.archival import ArchivalRequest, ArchivalStatus
from application.dto.resume import (
    CreateResumeTaskRequest,
    DeliveryTransitionRequest,
    FrozenDocument,
    FrozenDocumentKind,
)
from application.ports.resume_store import ResumeStoreError
from application.ports.result_artifacts import (
    ArtifactGenerationError,
    ArtifactGenerationRequest,
    GeneratedArtifact,
)
from application.resume import formal_publish_intent
from application.resume.formal_publish import (
    StageFormalPublishService,
    publish_formal_stage,
    publish_resume_stage_delivery,
    reconcile_stage_windows,
)
from application.resume.formal_publish_intent import (
    PublishIntentConflictError,
    prepare_publish_intent,
    publish_formal_result,
)
from application.resume.formal_result_builder import build_formal_result
from application.run_stages import RunStageRecorder, read_stage_result_reference
from domain.resume.models import (
    TASK_SCOPED_TABLES,
    DeliveryFacts,
    PlannedMeasurementGrid,
    StageTaskIdentity,
    TaskDeliveryStatus,
)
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
    StageStatus,
)
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.artifact_generator import ArchiveArtifactGenerator
from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from tests import test_resume_formal_result_builder as golden
from tests.support.process_crash import assert_crashes


RUN_ID = golden.RUN_ID
CREATED_AT = golden.CREATED_AT
POINTER_PATHS = {
    STAGE_CABLE_LOSS: CABLE_LOSS_INPUT_PATH,
    STAGE_DRIVER_MAPPING: DRIVER_MAPPING_INPUT_PATH,
    STAGE_AMPLIFIER: AMPLIFIER_RESULT_PATH,
}
PRECOMPUTED_COLS = (
    "measurement_id",
    "result_path",
    "staging_path",
    "planned_sha256",
    "size_bytes",
    "source_rounds",
    "source_rounds_digest",
    "points_digest",
)


def _fake_plots(_result, _out_dir):
    return {}, ()


def _run_id_of(sid: str) -> str:
    return sid.rsplit(":", 1)[0]


def _open_env(root: Path, run_id: str = RUN_ID):
    root = Path(root)
    paths = PathService(root)
    repo = FileStageResultRepository(paths=paths)
    runs = RunRepository(root=root / "runs")
    layout = runs.layout(run_id)
    if not layout.manifest_path.is_file():
        layout, _ = runs.create_run(
            {"run_id": run_id},
            run_id=run_id,
            now=datetime(2026, 12, 27, 1, 2, 3, tzinfo=timezone.utc),
        )
    db_path = layout.resume_store_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = SqliteResumeStore(db_path, create_schema=True, journal_mode="WAL")
    recorder = RunStageRecorder(runs, run_id, stage_results=repo)
    generator = ArchiveArtifactGenerator(runs, report_plot_renderer=_fake_plots)
    return store, repo, runs, recorder, layout, generator


def _reopen_store(layout) -> SqliteResumeStore:
    return SqliteResumeStore(
        layout.resume_store_path, create_schema=False, journal_mode="WAL"
    )


def _make_archival(runs, generator, store=None):
    def factory(run_id: str):
        db_path = runs.layout(run_id).resume_store_path
        if not Path(db_path).is_file():
            return None
        return SqliteResumeStore(db_path, create_schema=False, journal_mode="WAL")

    if store is not None:
        return ResultArchivalService(runs=runs, generator=generator, store=store)
    return ResultArchivalService(
        runs=runs, generator=generator, resume_store_factory=factory
    )


def _make_service(runs, repo, recorder, store, generator, ledger=None, archival=None):
    arch = archival if archival is not None else _make_archival(runs, generator, store)
    return StageFormalPublishService(
        runs=runs,
        archival=arch,
        stage_results=repo,
        store=store,
        stage_recorder=recorder,
        ledger_sink=(ledger.append if ledger is not None else None),
    )


def _seed_golden_stage(store: SqliteResumeStore, root: Path, stage: str) -> str:
    with patch.object(golden, "SqliteResumeStore", return_value=store):
        _s, sid = golden.build_golden_store(Path(root), stage)
    assert sid == f"{RUN_ID}:{stage}"
    return sid


def _create_plain_measuring_task(
    store: SqliteResumeStore, run_id: str, stage: str, frequencies=(1.0,)
) -> str:
    sid = f"{run_id}:{stage}"
    grid = PlannedMeasurementGrid(
        stage_task_id=sid,
        stage=stage,
        frequencies=tuple(frequencies),
        paths=("path1",) if stage == STAGE_CABLE_LOSS else (),
        target_inputs_dbm=(-10.0, -5.0) if stage == STAGE_DRIVER_MAPPING else (),
        power_points_dbm=(-15.0, -10.0) if stage == STAGE_AMPLIFIER else (),
    )
    store.create_task(
        CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(run_id, stage),
            grid=grid,
            created_at=CREATED_AT,
            frozen_documents=(
                FrozenDocument(
                    stage_task_id=sid,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version="stage-config/1.0",
                    body=(
                        b'{"run_config":{"test_plan":{"compression_point":{"type":"1dB"}}}}'
                        if stage == STAGE_AMPLIFIER
                        else b'{"run_config":{}}'
                    ),
                ),
            ),
        )
    )
    return sid


def _raw_reason(db_path: Path, sid: str):
    with closing(sqlite3.connect(str(db_path))) as raw:
        row = raw.execute(
            "SELECT delivery_reason FROM stage_tasks WHERE stage_task_id=?", (sid,)
        ).fetchone()
    return row[0] if row else None


def _raw_status(db_path: Path, sid: str):
    with closing(sqlite3.connect(str(db_path))) as raw:
        row = raw.execute(
            "SELECT delivery_status FROM stage_tasks WHERE stage_task_id=?", (sid,)
        ).fetchone()
    return row[0] if row else None


def _tombstone_row(db_path: Path, sid: str):
    with closing(sqlite3.connect(str(db_path))) as raw:
        return raw.execute(
            "SELECT * FROM retired_stage_task_ids WHERE stage_task_id=?", (sid,)
        ).fetchone()


def _formal_stage_files(root: Path, stage: str) -> dict[str, bytes]:
    d = Path(root) / "test_results" / stage
    if not d.is_dir():
        return {}
    return {p.name: p.read_bytes() for p in sorted(d.glob("*.json"))}


def _produce_consistent_completed_artifacts(runs, run_id, stage, generator=None):
    """经唯一 ``ResultArchivalService``（不绑 store，不改 SQLite 状态）产出真实 completed 产物。"""
    gen = generator or ArchiveArtifactGenerator(runs, report_plot_renderer=_fake_plots)
    bare = ResultArchivalService(runs=runs, generator=gen)
    out = bare.archive(ArchivalRequest(run_id, stage))
    if out.csv.status is not ArtifactStatus.COMPLETED or out.report.status is not ArtifactStatus.COMPLETED:
        raise AssertionError(f"fixture 产物生成失败: {out.artifacts}")
    manifest = runs.load_manifest(run_id)
    return tuple(
        manifest.find_artifact(kind, source_result=POINTER_PATHS[stage])
        for kind in (ArtifactKind.CSV, ArtifactKind.REPORT)
    )


def _sibling_snapshot(root, runs, run_id, stage, sid):
    layout = runs.layout(run_id)
    db_path = layout.resume_store_path
    with closing(sqlite3.connect(str(db_path))) as raw:
        task_rows = tuple(
            raw.execute("SELECT * FROM stage_tasks WHERE stage_task_id=?", (sid,)).fetchall()
        )
        delivery_rows = tuple(
            raw.execute("SELECT * FROM delivery_states WHERE stage_task_id=?", (sid,)).fetchall()
        )
    art_dir = layout.run_directory / "artifacts"
    art_files = (
        {
            p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(art_dir.glob(f"{stage}*"))
            if p.is_file()
        }
        if art_dir.is_dir()
        else {}
    )
    formal_files = {
        name: (
            hashlib.sha256(b).hexdigest(),
            (root / "test_results" / stage / name).stat().st_mtime_ns,
        )
        for name, b in _formal_stage_files(root, stage).items()
    }
    return (
        task_rows,
        delivery_rows,
        store_intent_repr(db_path, sid),
        art_files,
        formal_files,
        tuple(
            r
            for r in runs.load_manifest(run_id).artifacts
            if r.source_result == POINTER_PATHS[stage]
        ),
    )


def store_intent_repr(db_path: Path, sid: str):
    with closing(sqlite3.connect(str(db_path))) as raw:
        rows = raw.execute(
            "SELECT * FROM publish_intents WHERE stage_task_id=? ORDER BY operation_id", (sid,)
        ).fetchall()
    return tuple(tuple(row) for row in rows)


def _intent_rows_dicts(db_path: Path, sid: str) -> dict[str, dict]:
    """按 ``operation_id`` 索引完整 intent 行字典，用于断言非状态/原因列零改动。"""
    with closing(sqlite3.connect(str(db_path))) as raw:
        cur = raw.execute(
            "SELECT * FROM publish_intents WHERE stage_task_id=? ORDER BY operation_id", (sid,)
        )
        cols = [d[0] for d in cur.description]
        return {
            str(dict(zip(cols, row))["operation_id"]): dict(zip(cols, row))
            for row in cur.fetchall()
        }


def _assert_intent_identity_columns_unchanged(testcase, before: dict[str, dict], after: dict[str, dict]):
    """W7/R5 只把状态置 unresolved 并写 reason；已存在 intent 行的身份/规划八列等不得改动。"""
    for op_id, row_before in before.items():
        testcase.assertIn(op_id, after, "禁止删除既有 intent 行")
        row_after = after[op_id]
        for col, val in row_before.items():
            if col in ("status", "reason", "updated_at"):
                continue
            testcase.assertEqual(row_after[col], val, f"intent 列 {col} 不得改动")


class _CountingRecorder:
    def __init__(self, inner):
        self._inner = inner
        self.repository = inner.repository
        self.run_id = getattr(inner, "run_id", None)
        self.calls = []

    def manifest(self):
        return self._inner.manifest()

    def complete_with_stage_result(self, stage, reference, **kwargs):
        self.calls.append((stage, str(reference.path)))
        return self._inner.complete_with_stage_result(stage, reference, **kwargs)


# ---------------------------------------------------------------------------
# 子进程崩溃/跨进程执行目标（模块顶层以便 multiprocessing spawn 导入）
# ---------------------------------------------------------------------------


def _child_publish_crash(root_str: str, run_id: str, stage: str, sid: str, phase: str) -> None:
    root = Path(root_str)
    store, repo, runs, recorder, layout, generator = _open_env(root, run_id)
    svc = _make_service(runs, repo, recorder, store, generator)

    def hook(current_phase, _ctx):
        if current_phase == phase:
            os._exit(7)

    svc.publish_and_archive(sid, hook=hook)
    os._exit(99)


def _child_publish_with_recorded_rules(root_str: str, run_id: str, stage: str, sid: str) -> None:
    root = Path(root_str)
    store, repo, runs, recorder, layout, generator = _open_env(root, run_id)
    rules = []

    def hook(phase, ctx):
        if phase == "r_branch_classified":
            rules.append(ctx["rule"])

    ledger = []
    svc = _make_service(runs, repo, recorder, store, generator, ledger=ledger)
    outcome = svc.publish_and_archive(sid, hook=hook)
    summary = {
        "success": outcome.success,
        "delivery_status": outcome.delivery_status,
        "measurement_id": outcome.measurement_id,
        "reason": outcome.reason,
        "rules": rules,
        "ledger_reasons": [e.get("reason") for e in ledger],
        "intents": [
            {k: row.get(k) for k in ("status", "reason", *PRECOMPUTED_COLS)}
            for row in store.read_publish_intents(sid)
        ],
    }
    (root / "child-s42-outcome.json").write_text(
        json.dumps(summary, ensure_ascii=False), encoding="utf-8"
    )
    os._exit(7)


def _child_artifact_generated_before_publish_crash(
    root_str: str, run_id: str, stage: str, sid: str
) -> None:
    root = Path(root_str)
    store, repo, runs, recorder, layout, generator = _open_env(root, run_id)
    real_publish = RunRepository.publish_artifact

    def crash_before_register(self_repo, run_id_arg, record, staged_path, **kwargs):
        staged_abs = Path(self_repo.layout(run_id_arg).run_directory) / staged_path
        if staged_abs.is_file():
            os._exit(7)
        return real_publish(self_repo, run_id_arg, record, staged_path, **kwargs)

    svc = _make_service(runs, repo, recorder, store, generator)
    with patch.object(RunRepository, "publish_artifact", new=crash_before_register):
        svc.publish_and_archive(sid)
    os._exit(98)


def _child_enter_repairing_then_crash(
    root_str: str, run_id: str, stage: str, sid: str
) -> None:
    root = Path(root_str)
    store, repo, runs, recorder, layout, generator = _open_env(root, run_id)
    real_generate = generator.generate

    def crash_during_repair(request):
        status = store.read_summary(sid).delivery_status
        if status is TaskDeliveryStatus.REPAIRING:
            os._exit(7)
        return real_generate(request)

    generator.generate = crash_during_repair
    svc = _make_service(runs, repo, recorder, store, generator)
    svc.publish_and_archive(sid)
    os._exit(97)


# ---------------------------------------------------------------------------
# 测试用例
# ---------------------------------------------------------------------------


class StageScopedS42TestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def _new_container(self, name: str = "main"):
        root = self.base / name
        store, repo, runs, recorder, layout, generator = _open_env(root, RUN_ID)
        return root, store, repo, runs, recorder, layout, generator


class SubprocessRBranchRecoveryTests(StageScopedS42TestCase):
    """使用 ``assert_crashes`` 在子进程按 S4.1 R1–R5 各分支做真实跨进程恢复。"""

    def _assert_delivered_single_result(self, root, runs, run_id, stage, sid):
        spec = golden.GOLDEN_CASES[stage]
        json_path = root / "test_results" / stage / f"{spec['measurement_id']}.json"
        self.assertTrue(json_path.is_file())
        self.assertEqual(json_path.read_bytes(), spec["body_text"].encode("utf-8"))
        self.assertEqual(len(list((root / "test_results" / stage).glob("*.json"))), 1)
        self.assertEqual(len(runs.load_manifest(run_id).artifacts), 2)
        self.assertEqual(
            _raw_status(runs.layout(run_id).resume_store_path, sid),
            TaskDeliveryStatus.DELIVERED.value,
        )

    def test_r1_process_crash_after_body_written_before_manifest_registers_recovers(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("r1")
        sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)
        sib_sid = _create_plain_measuring_task(store, RUN_ID, STAGE_DRIVER_MAPPING)
        sib_snap = _sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, sib_sid)

        assert_crashes(self, _child_publish_crash, str(root), RUN_ID, STAGE_CABLE_LOSS, sid, "after_result_file_written")
        reopened = _reopen_store(layout)
        self.assertEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertIsNone(runs.load_manifest(RUN_ID).stage(STAGE_CABLE_LOSS).result)
        json_path = root / "test_results" / STAGE_CABLE_LOSS / f"{golden.GOLDEN_CASES[STAGE_CABLE_LOSS]['measurement_id']}.json"
        mtime_before = json_path.stat().st_mtime_ns

        rules_seen = []
        svc = _make_service(runs, repo, recorder, reopened, generator)
        out = svc.publish_and_archive(
            sid,
            hook=lambda p, ctx: rules_seen.append(ctx["rule"]) if p == "r_branch_classified" else None,
        )
        self.assertTrue(out.success, out.reason)
        self.assertEqual(rules_seen, ["R1"])
        self.assertEqual(json_path.stat().st_mtime_ns, mtime_before, "R1 不得重写已存在且摘要匹配的正文")
        self._assert_delivered_single_result(root, runs, RUN_ID, STAGE_CABLE_LOSS, sid)
        self.assertEqual(reopened.read_publish_intents(sid)[0]["status"], "registered")
        self.assertEqual(_sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, sib_sid), sib_snap)

    def test_r2_staging_complete_promoted_after_staging_crash(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("r2")
        sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)
        sib_sid = _create_plain_measuring_task(store, RUN_ID, STAGE_DRIVER_MAPPING)
        sib_snap = _sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, sib_sid)

        assert_crashes(self, _child_publish_crash, str(root), RUN_ID, STAGE_CABLE_LOSS, sid, "after_staging_written")
        intent_row = _reopen_store(layout).read_publish_intents(sid)[0]
        self.assertEqual(intent_row["status"], "pending")
        stg_abs = repo.resolve_intent_staging_path(STAGE_CABLE_LOSS, intent_row["staging_path"])
        self.assertTrue(stg_abs.is_file(), "子进程在暂存写入后终止，暂存文件应已在磁盘")

        reopened = _reopen_store(layout)
        rules_seen = []
        svc = _make_service(runs, repo, recorder, reopened, generator)
        out = svc.publish_and_archive(
            sid,
            hook=lambda p, ctx: rules_seen.append(ctx["rule"]) if p == "r_branch_classified" else None,
        )
        self.assertTrue(out.success, out.reason)
        self.assertEqual(rules_seen, ["R2"])
        self.assertFalse(stg_abs.exists(), "R2 转正后本 intent 暂存文件被提升移除")
        self._assert_delivered_single_result(root, runs, RUN_ID, STAGE_CABLE_LOSS, sid)
        self.assertEqual(_sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, sib_sid), sib_snap)

    def test_r3_rebuilt_by_shared_builder_after_intent_committed_before_write(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("r3")
        sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)

        assert_crashes(self, _child_publish_crash, str(root), RUN_ID, STAGE_CABLE_LOSS, sid, "r_branch_classified")
        intent_row = _reopen_store(layout).read_publish_intents(sid)[0]
        self.assertEqual(intent_row["status"], "pending")
        self.assertEqual(_formal_stage_files(root, STAGE_CABLE_LOSS), {})
        stg_abs = repo.resolve_intent_staging_path(STAGE_CABLE_LOSS, intent_row["staging_path"])
        self.assertFalse(stg_abs.exists())

        reopened = _reopen_store(layout)
        rules_seen = []
        svc = _make_service(runs, repo, recorder, reopened, generator)
        out = svc.publish_and_archive(
            sid,
            hook=lambda p, ctx: rules_seen.append(ctx["rule"]) if p == "r_branch_classified" else None,
        )
        self.assertTrue(out.success, out.reason)
        self.assertEqual(rules_seen, ["R3"])
        self.assertEqual(out.measurement_id, intent_row["measurement_id"])
        self.assertEqual(out.planned_sha256, intent_row["planned_sha256"])
        self._assert_delivered_single_result(root, runs, RUN_ID, STAGE_CABLE_LOSS, sid)

    def test_r4_corrupt_owned_staging_cleaned_rebuilt_and_foreign_staging_kept(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("r4")
        sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)
        intent = prepare_publish_intent(store, sid, None)[0]
        stg_abs = repo.resolve_intent_staging_path(STAGE_CABLE_LOSS, intent["staging_path"])
        stg_abs.parent.mkdir(parents=True, exist_ok=True)
        stg_abs.write_bytes(b"corrupted-owned-staging")
        own_extra = stg_abs.parent / f"{intent['measurement_id']}.{intent['operation_id']}.part.tmp.json"
        own_extra.write_bytes(b"owned-residual")
        foreign = stg_abs.parent / "cable_loss_othermeasurement.abcdef1234567890.tmp.json"
        foreign.write_bytes(b"other-intent-residual-keep")

        assert_crashes(self, _child_publish_with_recorded_rules, str(root), RUN_ID, STAGE_CABLE_LOSS, sid)
        summary = json.loads((root / "child-s42-outcome.json").read_text(encoding="utf-8"))
        self.assertTrue(summary["success"], summary)
        self.assertEqual(summary["rules"], ["R4"], summary)
        self.assertEqual(summary["measurement_id"], intent["measurement_id"])
        self.assertFalse(stg_abs.exists())
        self.assertFalse(own_extra.exists())
        self.assertTrue(foreign.is_file(), "其它 intent 残留必须保留，不得清理")
        self.assertEqual(foreign.read_bytes(), b"other-intent-residual-keep")
        self._assert_delivered_single_result(root, runs, RUN_ID, STAGE_CABLE_LOSS, sid)
        self.assertEqual(
            (root / "test_results" / STAGE_CABLE_LOSS / f"{intent['measurement_id']}.json").read_bytes(),
            golden.GOLDEN_CASES[STAGE_CABLE_LOSS]["body_text"].encode("utf-8"),
        )

    def test_r5_target_sha_conflict_refuses_overwrite_unresolved_persists(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("r5")
        sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)
        sib_sid = _create_plain_measuring_task(store, RUN_ID, STAGE_DRIVER_MAPPING)
        sib_snap = _sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, sib_sid)

        intent = prepare_publish_intent(store, sid, None)[0]
        target_abs = repo.resolve_intent_result_path(STAGE_CABLE_LOSS, intent["result_path"])
        target_abs.parent.mkdir(parents=True, exist_ok=True)
        target_abs.write_bytes(b'{"different_authoritative_body": true}')
        other_foreign = target_abs.parent / ".resume_staging" / "cable_loss_foreign.0123456789abcdef.tmp.json"
        other_foreign.parent.mkdir(parents=True, exist_ok=True)
        other_foreign.write_bytes(b"keep-foreign")

        assert_crashes(self, _child_publish_with_recorded_rules, str(root), RUN_ID, STAGE_CABLE_LOSS, sid)
        payload = json.loads((root / "child-s42-outcome.json").read_text(encoding="utf-8"))
        self.assertFalse(payload["success"], payload)
        self.assertIn("R5", payload["rules"])
        self.assertIn("publish_file_conflict", payload["ledger_reasons"])
        self.assertEqual(_raw_status(layout.resume_store_path, sid), TaskDeliveryStatus.PENDING_PUBLISH.value)
        self.assertEqual(target_abs.read_bytes(), b'{"different_authoritative_body": true}', "R5 绝不覆盖不同摘要正文")
        self.assertTrue(other_foreign.is_file())

        rows = _reopen_store(layout).read_publish_intents(sid)
        unresolved = [r for r in rows if r["status"] == "unresolved"]
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0]["reason"], "publish_file_conflict")
        for col in PRECOMPUTED_COLS:
            self.assertIsNotNone(unresolved[0][col], col)

        reopened = _reopen_store(layout)
        svc2 = _make_service(runs, repo, recorder, reopened, generator)
        out2 = svc2.publish_and_archive(sid)
        self.assertFalse(out2.success)
        self.assertEqual(out2.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH.value)
        rows_after = reopened.read_publish_intents(sid)
        self.assertTrue(all(r["status"] == "unresolved" for r in rows_after))
        self.assertEqual(rows_after[0]["reason"], "publish_file_conflict")
        self.assertIsNone(runs.load_manifest(RUN_ID).stage(STAGE_CABLE_LOSS).result)
        self.assertEqual(_sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, sib_sid), sib_snap)


class PublishInterruptionTests(StageScopedS42TestCase):
    """三类发布中断：正文已写未登记、引用已登记未归档、产物已写未登记。"""

    def test_body_written_before_manifest_registration(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("body")
        sid = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
        assert_crashes(self, _child_publish_crash, str(root), RUN_ID, STAGE_AMPLIFIER, sid, "after_result_file_written")
        mid = golden.GOLDEN_CASES[STAGE_AMPLIFIER]["measurement_id"]
        json_file = root / "test_results" / STAGE_AMPLIFIER / f"{mid}.json"
        mtime_before = json_file.stat().st_mtime_ns
        bytes_before = json_file.read_bytes()
        self.assertIsNone(runs.load_manifest(RUN_ID).stage(STAGE_AMPLIFIER).result)

        reopened = _reopen_store(layout)
        svc = _make_service(runs, repo, recorder, reopened, generator)
        out = svc.publish_and_archive(sid)
        self.assertTrue(out.success, out.reason)
        self.assertEqual(out.measurement_id, mid)
        self.assertEqual(json_file.read_bytes(), bytes_before)
        self.assertEqual(json_file.stat().st_mtime_ns, mtime_before, "同一正文已存在不得重写")
        self.assertEqual(len(list((root / "test_results" / STAGE_AMPLIFIER).glob("*.json"))), 1)
        manifest = runs.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage(STAGE_AMPLIFIER).result, AMPLIFIER_RESULT_PATH)
        for rec in manifest.artifacts:
            self.assertEqual(rec.source_result, AMPLIFIER_RESULT_PATH)

    def test_manifest_reference_registered_before_archival(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("ref")
        sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)
        assert_crashes(self, _child_publish_crash, str(root), RUN_ID, STAGE_CABLE_LOSS, sid, "pre_advance_delivery")
        mid = golden.GOLDEN_CASES[STAGE_CABLE_LOSS]["measurement_id"]
        manifest_after_crash = runs.load_manifest(RUN_ID)
        self.assertEqual(manifest_after_crash.stage(STAGE_CABLE_LOSS).result, CABLE_LOSS_INPUT_PATH)
        self.assertEqual(manifest_after_crash.artifacts, ())
        self.assertEqual(_raw_status(layout.resume_store_path, sid), "PENDING_PUBLISH")

        reopened = _reopen_store(layout)
        svc = _make_service(runs, repo, recorder, reopened, generator)
        out1 = svc.publish_and_archive(sid)
        self.assertTrue(out1.success, out1.reason)
        self.assertEqual(out1.measurement_id, mid)
        csv_rec1 = runs.load_manifest(RUN_ID).find_artifact(ArtifactKind.CSV, source_result=CABLE_LOSS_INPUT_PATH)
        self.assertEqual(csv_rec1.path, "artifacts/cable_loss.csv")
        sha1 = csv_rec1.sha256
        out2 = svc.publish_and_archive(sid)
        self.assertTrue(out2.success)
        csv_rec2 = runs.load_manifest(RUN_ID).find_artifact(ArtifactKind.CSV, source_result=CABLE_LOSS_INPUT_PATH)
        self.assertEqual(csv_rec2.path, csv_rec1.path)
        self.assertEqual(csv_rec2.sha256, sha1)
        self.assertEqual(
            len([r for r in runs.load_manifest(RUN_ID).artifacts if r.source_result == CABLE_LOSS_INPUT_PATH]),
            2,
        )

    def test_artifact_written_before_manifest_publish_artifact(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("art")
        sid = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
        assert_crashes(
            self, _child_artifact_generated_before_publish_crash, str(root), RUN_ID, STAGE_AMPLIFIER, sid
        )
        manifest_crash = runs.load_manifest(RUN_ID)
        self.assertEqual(manifest_crash.stage(STAGE_AMPLIFIER).result, AMPLIFIER_RESULT_PATH)
        csv_crash = manifest_crash.find_artifact(ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH)
        self.assertIsNotNone(csv_crash)
        self.assertIs(csv_crash.status, ArtifactStatus.PENDING)
        self.assertEqual(_raw_status(layout.resume_store_path, sid), "PENDING_DELIVERY")

        reopened = _reopen_store(layout)
        svc = _make_service(runs, repo, recorder, reopened, generator)
        out = svc.publish_and_archive(sid)
        self.assertTrue(out.success, out.reason)
        self.assertEqual(out.delivery_status, TaskDeliveryStatus.DELIVERED.value)
        self.assertEqual(out.measurement_id, golden.GOLDEN_CASES[STAGE_AMPLIFIER]["measurement_id"])
        manifest_final = runs.load_manifest(RUN_ID)
        amp_records = [r for r in manifest_final.artifacts if r.source_result == AMPLIFIER_RESULT_PATH]
        self.assertEqual(len(amp_records), 2, "不得产生重复产物记录")
        self.assertTrue(all(r.status is ArtifactStatus.COMPLETED for r in amp_records))
        artifacts_dir = layout.run_directory / "artifacts"
        # 已发布正式产物各只有一份；目标阶段正式路径与摘要唯一，不遗留未提升的重复正文。
        self.assertEqual([p.name for p in artifacts_dir.glob("*.csv")], ["amplifier.csv"])
        self.assertEqual([p.name for p in artifacts_dir.glob("*.html")], ["amplifier_report.html"])
        runs.verify_artifact_files(RUN_ID)


class ReconciliationWindowsS42Tests(StageScopedS42TestCase):
    """通过 S4.2 组合入口委托 S4.1 唯一 W1–W7 对账的跨存储故障注入验收。"""

    def _pending_delivery_task(self, name: str):
        root, store, repo, runs, recorder, layout, generator = self._new_container(name)
        sid = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
        ref, plan = publish_formal_result(
            store, repo, recorder, STAGE_AMPLIFIER, sid, None, advance_delivery_status=False
        )
        store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_DELIVERY,
                facts=DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
            )
        )
        svc = _make_service(runs, repo, recorder, store, generator)
        return root, store, repo, runs, recorder, layout, generator, svc, sid, ref, plan

    def _to_repairing(self, store, sid, reason="manual-repair"):
        store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                target=TaskDeliveryStatus.REPAIRING,
                facts=DeliveryFacts(
                    formal_result_registered=True,
                    completed_artifact_issue=True,
                    explicit_repair=True,
                ),
                delivery_reason=reason,
            )
        )

    def _put_completed_records(self, runs, run_id, stage, layout):
        comp = _produce_consistent_completed_artifacts(runs, run_id, stage)
        return comp

    def test_w1_pending_publish_with_manifest_registered_only_updates_status_and_w6(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("w1")
        sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)
        plan = build_formal_result(store.read_formal_publish_snapshot(sid))
        prepare_publish_intent(store, sid, None)
        saved = repo.save_canonical_bytes(
            STAGE_CABLE_LOSS, plan.measurement_id, plan.body, operation_id="w1-op"
        )
        counting = _CountingRecorder(recorder)
        counting.complete_with_stage_result(STAGE_CABLE_LOSS, saved)
        counting.calls.clear()
        sib_sid = _create_plain_measuring_task(store, RUN_ID, STAGE_DRIVER_MAPPING)
        sib_before = _sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, sib_sid)

        svc = _make_service(runs, repo, counting, store, generator)
        outcome = svc.reconcile(sid)
        self.assertTrue(outcome.success, outcome)
        self.assertEqual(outcome.window, "W1")
        self.assertNotEqual(outcome.window, "W7")
        self.assertEqual(outcome.windows, ("W1", "W6"))
        self.assertEqual(outcome.delivery_status, "PENDING_DELIVERY")
        self.assertEqual(outcome.intent["status"], "registered")
        self.assertEqual(counting.calls, [], "W1 不得重复写结果/manifest 登记")
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)
        w_again = reconcile_stage_windows(store, runs, repo, sid, stage_recorder=recorder)
        self.assertNotIn("W7", w_again.windows)
        self.assertEqual(_sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, sib_sid), sib_before)
        out_pub = svc.publish_and_archive(sid)
        self.assertTrue(out_pub.success, out_pub.reason)
        self.assertEqual(out_pub.delivery_status, "DELIVERED")

    def test_w2_failed_and_pending_rules_and_retry_not_repairing(self):
        root, store, repo, runs, recorder, layout, generator, svc, sid, ref, plan = self._pending_delivery_task("w2a")
        # 先构造 failed CSV 记录：生产路径首次生成失败产生合法 manifest failed。
        def _seed_failed_csv(m):
            m2 = m.with_artifact(
                ArtifactRecord(
                    kind=ArtifactKind.CSV,
                    status=ArtifactStatus.FAILED,
                    source_result=AMPLIFIER_RESULT_PATH,
                    error="csv write failed",
                )
            )
            return m2.with_artifact(
                ArtifactRecord(
                    kind=ArtifactKind.REPORT,
                    status=ArtifactStatus.PENDING,
                    source_result=AMPLIFIER_RESULT_PATH,
                )
            )

        runs.mutate_manifest(RUN_ID, _seed_failed_csv, operation="test-failed-csv")
        outcome = svc.reconcile(sid)
        self.assertEqual(outcome.window, "W2")
        self.assertNotIn("W7", outcome.windows)
        self.assertTrue(outcome.success)
        self.assertEqual(outcome.delivery_status, "DELIVERY_FAILED")
        self.assertNotEqual(outcome.intent["status"], "unresolved")
        self.assertTrue(_raw_reason(layout.resume_store_path, sid))

        again = svc.reconcile(sid)
        self.assertEqual(again.window, "W2")
        self.assertEqual(again.delivery_status, "DELIVERY_FAILED")

        keep = svc.publish_and_archive(sid, retry_failed=False)
        self.assertFalse(keep.success)
        self.assertEqual(keep.delivery_status, TaskDeliveryStatus.DELIVERY_FAILED.value)
        self.assertEqual(keep.window, "W2")

        fixed = svc.publish_and_archive(sid, retry_failed=True)
        self.assertTrue(fixed.success, fixed.reason)
        self.assertEqual(fixed.delivery_status, "DELIVERED")
        self.assertEqual(
            runs.load_manifest(RUN_ID).find_artifact(ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH).path,
            "artifacts/amplifier.csv",
        )

        # W2 纯 pending：PENDING_DELIVERY + CSV completed verified + REPORT pending → 保持 PENDING_DELIVERY 不落 W7。
        root2, store2, repo2, runs2, rec2, lay2, gen2, svc2, sid2, _, _ = self._pending_delivery_task("w2b")
        from infrastructure.persistence.artifact_generator import CsvArtifactGenerator

        csv_only_arch = ResultArchivalService(runs=runs2, generator=CsvArtifactGenerator(runs2))
        csv_only_out = csv_only_arch.archive(ArchivalRequest(RUN_ID, STAGE_AMPLIFIER))
        self.assertIs(csv_only_out.csv.status, ArtifactStatus.COMPLETED)
        self.assertIs(csv_only_out.report.status, ArtifactStatus.PENDING)
        w2_keep = svc2.reconcile(sid2)
        self.assertEqual(w2_keep.window, "W2")
        self.assertEqual(w2_keep.delivery_status, "PENDING_DELIVERY")
        self.assertNotIn("W7", w2_keep.windows)
        self.assertTrue(w2_keep.success)
        after_deliver = svc2.publish_and_archive(sid2, retry_failed=False)
        self.assertTrue(after_deliver.success, after_deliver.reason)
        self.assertEqual(after_deliver.delivery_status, "DELIVERED")

    def test_w3_both_completed_verified_delivered_or_missing_file_repairing_then_repaired(self):
        root, store, repo, runs, recorder, layout, generator, svc, sid, ref, plan = self._pending_delivery_task("w3a")
        self._put_completed_records(runs, RUN_ID, STAGE_AMPLIFIER, layout)
        comp_csv = runs.load_manifest(RUN_ID).find_artifact(ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH)
        csv_path = layout.run_directory / comp_csv.path
        csv_bytes = csv_path.read_bytes()
        out = svc.reconcile(sid)
        self.assertEqual(out.window, "W3")
        self.assertTrue(out.success)
        self.assertEqual(out.delivery_status, "DELIVERED")
        self.assertEqual(csv_path.read_bytes(), csv_bytes, "W3 对已核对产物不重写文件")

        # 缺失文件 → W3 转 REPAIRING + reason，随后经 S4.2 修复回 DELIVERED 且文件字节与原 sha 一致。
        root2, store2, repo2, runs2, rec2, lay2, gen2, svc2, sid2, _, _ = self._pending_delivery_task("w3b")
        comp2 = self._put_completed_records(runs2, RUN_ID, STAGE_AMPLIFIER, lay2)
        (lay2.run_directory / comp2[1].path).unlink()
        bad = svc2.reconcile(sid2)
        self.assertEqual(bad.window, "W3")
        self.assertNotIn("W7", bad.windows)
        self.assertEqual(bad.delivery_status, "REPAIRING")
        self.assertFalse(bad.success)
        self.assertTrue(_raw_reason(lay2.resume_store_path, sid2))
        fixed = svc2.repair(sid2)
        self.assertTrue(fixed.success, fixed.reason)
        self.assertEqual(fixed.delivery_status, "DELIVERED")
        self.assertEqual(
            hashlib.sha256((lay2.run_directory / comp2[1].path).read_bytes()).hexdigest(),
            comp2[1].sha256,
        )

    def test_w4_initializes_missing_pending_only_and_continues_to_delivered(self):
        root, store, repo, runs, recorder, layout, generator, svc, sid, ref, plan = self._pending_delivery_task("w4")
        self.assertEqual(runs.load_manifest(RUN_ID).artifacts, ())
        out = svc.reconcile(sid)
        self.assertEqual(out.window, "W4")
        self.assertTrue(out.success)
        self.assertTrue(out.manifest_initialized)
        manifest = runs.load_manifest(RUN_ID)
        self.assertEqual([r.kind for r in manifest.artifacts], [ArtifactKind.CSV, ArtifactKind.REPORT])
        self.assertTrue(all(r.status is ArtifactStatus.PENDING for r in manifest.artifacts))
        pub = svc.publish_and_archive(sid)
        self.assertTrue(pub.success, pub.reason)
        self.assertEqual(pub.delivery_status, "DELIVERED")
        self.assertEqual(len(runs.load_manifest(RUN_ID).artifacts), 2)

    def test_w5_repairing_completed_verified_and_digest_mismatch_self_loop(self):
        root, store, repo, runs, recorder, layout, generator, svc, sid, ref, plan = self._pending_delivery_task("w5a")
        self._put_completed_records(runs, RUN_ID, STAGE_AMPLIFIER, layout)
        self._to_repairing(store, sid)
        out = svc.reconcile(sid)
        self.assertEqual(out.window, "W5")
        self.assertTrue(out.success)
        self.assertEqual(out.delivery_status, "DELIVERED")

        root2, store2, repo2, runs2, rec2, lay2, gen2, svc2, sid2, _, _ = self._pending_delivery_task("w5b")
        comp2 = self._put_completed_records(runs2, RUN_ID, STAGE_AMPLIFIER, lay2)
        self._to_repairing(store2, sid2, "repair-start")
        (lay2.run_directory / comp2[0].path).write_bytes(b"tampered-csv-content")
        bad = svc2.reconcile(sid2)
        self.assertEqual(bad.window, "W5")
        self.assertNotIn("W7", bad.windows)
        self.assertFalse(bad.success)
        self.assertEqual(bad.delivery_status, "REPAIRING")
        reason = _raw_reason(lay2.resume_store_path, sid2)
        self.assertTrue(reason)
        reopened = _reopen_store(lay2)
        self.assertEqual(_raw_reason(lay2.resume_store_path, sid2), reason)
        self.assertTrue(all(r["status"] != "unresolved" for r in reopened.read_publish_intents(sid2)))
        fixed = svc2.repair(sid2)
        self.assertTrue(fixed.success, fixed.reason)
        self.assertEqual(fixed.delivery_status, "DELIVERED")

    def test_w7_negatives_keep_status_unresolved_ledger_and_never_revert_to_registered(self):
        cases = (
            ("delivery_failed_no_failed", TaskDeliveryStatus.DELIVERY_FAILED, "no_failed"),
            ("pending_delivery_no_result", TaskDeliveryStatus.PENDING_DELIVERY, "no_result"),
            ("delivery_failed_no_result", TaskDeliveryStatus.DELIVERY_FAILED, "no_result"),
            ("repairing_no_result", TaskDeliveryStatus.REPAIRING, "no_result"),
            ("delivered_with_pending", TaskDeliveryStatus.DELIVERED, "artifacts_pending"),
            ("pending_publish_artifacts", TaskDeliveryStatus.PENDING_PUBLISH, "artifacts_on_pp"),
            ("fixed_metadata_conflict", TaskDeliveryStatus.PENDING_DELIVERY, "fixed_metadata"),
        )
        for label, target_status, flavor in cases:
            with self.subTest(case=label):
                root, store, repo, runs, recorder, layout, generator = self._new_container(label)
                sid = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
                sib_sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)
                sib_snap = _sibling_snapshot(root, runs, RUN_ID, STAGE_CABLE_LOSS, sib_sid)

                if flavor == "artifacts_on_pp":
                    runs.mutate_manifest(
                        RUN_ID,
                        lambda m: m.with_artifact(
                            ArtifactRecord(
                                kind=ArtifactKind.CSV, status=ArtifactStatus.PENDING,
                                source_result=AMPLIFIER_RESULT_PATH,
                            )
                        ),
                        operation="test-pp-artifact",
                    )
                elif flavor == "no_result":
                    with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                        raw.execute(
                            "UPDATE stage_tasks SET delivery_status=? WHERE stage_task_id=?",
                            (target_status.value, sid),
                        )
                else:
                    publish_formal_result(
                        store, repo, recorder, STAGE_AMPLIFIER, sid, None, advance_delivery_status=False
                    )
                    store.transition_delivery_status(
                        DeliveryTransitionRequest(
                            stage_task_id=sid,
                            expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                            target=TaskDeliveryStatus.PENDING_DELIVERY,
                            facts=DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
                        )
                    )
                    if flavor == "no_failed":
                        store.transition_delivery_status(
                            DeliveryTransitionRequest(
                                stage_task_id=sid,
                                expected_current=TaskDeliveryStatus.PENDING_DELIVERY,
                                target=TaskDeliveryStatus.DELIVERY_FAILED,
                                facts=DeliveryFacts(manifest_failed_artifact=True, delivery_failure=True),
                            )
                        )
                    elif flavor == "fixed_metadata":
                        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                            raw.execute(
                                "UPDATE publish_intents SET created_at='2026-01-01T00:00:00Z' WHERE stage_task_id=?",
                                (sid,),
                            )
                    elif flavor == "artifacts_pending":
                        # 先真实交付到 DELIVERED，再把 manifest 的 CSV 记录（completed）通过删除重建为矛盾事实不可行，
                        # 因此用 report 仍为 pending 的状态配合 DELIVERED（在 DELIVERED 前把 report 记录删掉留 CSV completed + pending？）：
                        # 改为合法模拟：DELIVERED 状态下 manifest 写入未完成的另一来源 artifact 不行；
                        # 使用 report 记录覆盖为 pending 同样违反 completed 不可回退——改为让 DELIVERED 任务的 manifest result 指针
                        # 指向身份不符正文（W7 identity 冲突），覆盖 `DELIVERED` 无 W7 事实保护负例。
                        svc_real = _make_service(runs, repo, recorder, store, generator)
                        self.assertTrue(svc_real.publish_and_archive(sid).success)
                        ptr_abs = layout.run_directory / AMPLIFIER_RESULT_PATH
                        doc = json.loads(ptr_abs.read_text(encoding="utf-8"))
                        doc["measurement_id"] = "amplifier_" + "0" * 32
                        ptr_abs.write_text(json.dumps(doc), encoding="utf-8")
                        runs.register_file(RUN_ID, AMPLIFIER_RESULT_PATH, stage=STAGE_AMPLIFIER)

                before_status = _raw_status(layout.resume_store_path, sid)
                before_formal = _formal_stage_files(root, STAGE_AMPLIFIER)
                ledger = []
                svc = _make_service(runs, repo, recorder, store, generator, ledger=ledger)
                out = svc.reconcile(sid)
                self.assertFalse(out.success, label)
                self.assertEqual(out.window, "W7", (label, out.window))
                self.assertEqual(out.windows, ("W7",), label)
                self.assertFalse(out.decision.w6_applied, label)
                self.assertEqual(_raw_status(layout.resume_store_path, sid), before_status)
                self.assertEqual(out.intent["status"], "unresolved")
                self.assertTrue(out.intent["reason"])
                self.assertTrue(ledger)
                self.assertEqual(ledger[-1]["reason"], out.reason or "delivery_state_conflict")
                self.assertEqual(ledger[-1]["handling_step"], "S4.2")
                self.assertTrue(ledger[-1].get("detection_entry"))
                self.assertTrue(ledger[-1].get("responsible"))
                self.assertEqual(_formal_stage_files(root, STAGE_AMPLIFIER), before_formal)
                self.assertEqual(
                    _sibling_snapshot(root, runs, RUN_ID, STAGE_CABLE_LOSS, sib_sid), sib_snap
                )

                before_reason = [r["reason"] for r in store.read_publish_intents(sid) if r["status"] == "unresolved"][0]
                pub = svc.publish_and_archive(sid)
                self.assertFalse(pub.success, label)
                self.assertEqual(_raw_status(layout.resume_store_path, sid), before_status)
                reopened = _reopen_store(layout)
                rows_re = reopened.read_publish_intents(sid)
                self.assertTrue(rows_re)
                self.assertTrue(all(r["status"] == "unresolved" for r in rows_re))
                self.assertTrue(all(r["reason"] == before_reason for r in rows_re))


class CompletedIssueAndLeaseRecoveryTests(StageScopedS42TestCase):
    """completed 文件缺失/摘要损坏（DELIVERED / PENDING_DELIVERY）进入 REPAIRING 与跨进程租约恢复。"""

    def test_completed_missing_from_delivered_and_pending_delivery_enters_repairing(self):
        # 严格服从 S4.1 分类器：
        # - PENDING_DELIVERY + 全部 completed 但 CSV 文件缺失 → W3（授权转入 REPAIRING 再回 DELIVERED）；
        # - DELIVERED + 两 completed 记录但文件缺失/摘要异常（无需预先显式修复）→ W5 扩展（DELIVERED→REPAIRING 修复）；
        # - DELIVERED 先经 S1.1 explicit_repair 合法进入 REPAIRING 再缺文件 → W5（授权修复回 DELIVERED）。
        for name, target_status in (
            ("pending_delivery", TaskDeliveryStatus.PENDING_DELIVERY),
            ("delivered_explicit_repair_w5", TaskDeliveryStatus.DELIVERED),
        ):
            with self.subTest(initial=target_status.value):
                root, store, repo, runs, recorder, layout, generator = self._new_container(name)
                sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)
                if target_status is TaskDeliveryStatus.DELIVERED:
                    svc_first = _make_service(runs, repo, recorder, store, generator)
                    first = svc_first.publish_and_archive(sid)
                    self.assertTrue(first.success, first.reason)
                    moved = store.transition_delivery_status(
                        DeliveryTransitionRequest(
                            stage_task_id=sid,
                            expected_current=TaskDeliveryStatus.DELIVERED,
                            target=TaskDeliveryStatus.REPAIRING,
                            facts=DeliveryFacts(
                                formal_result_registered=True,
                                completed_artifact_issue=True,
                                explicit_repair=True,
                            ),
                            delivery_reason="explicit-repair-seed",
                        )
                    )
                    self.assertTrue(moved.allowed, moved)
                    self.assertEqual(
                        store.read_summary(sid).delivery_status,
                        TaskDeliveryStatus.REPAIRING,
                    )
                else:
                    # 先经 S4.1 发布并推进 PENDING_PUBLISH→PENDING_DELIVERY，再用不绑 store 的 archival
                    # 只生成 manifest completed 产物，使 SQLite 保持在 PENDING_DELIVERY。
                    publish_formal_result(store, repo, recorder, STAGE_CABLE_LOSS, sid, None, advance_delivery_status=False)
                    store.transition_delivery_status(
                        DeliveryTransitionRequest(
                            stage_task_id=sid,
                            expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                            target=TaskDeliveryStatus.PENDING_DELIVERY,
                            facts=DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
                        )
                    )
                    bare_gen = ResultArchivalService(runs=runs, generator=generator)
                    arch_out = bare_gen.archive(ArchivalRequest(RUN_ID, STAGE_CABLE_LOSS))
                    self.assertIs(arch_out.csv.status, ArtifactStatus.COMPLETED)
                    self.assertIs(arch_out.report.status, ArtifactStatus.COMPLETED)
                    self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)

                # 通过 resume_store_factory 接入同一续测库的 repair 入口。
                arch_with_store_factory = _make_archival(runs, generator, store=None)
                manifest = runs.load_manifest(RUN_ID)
                csv_rec = manifest.find_artifact(ArtifactKind.CSV, source_result=CABLE_LOSS_INPUT_PATH)
                csv_bytes_before = (layout.run_directory / csv_rec.path).read_bytes()
                (layout.run_directory / csv_rec.path).unlink()

                expected_entry = "REPAIRING" if target_status is TaskDeliveryStatus.DELIVERED else target_status.value
                intents0 = store.read_publish_intents(sid)
                chosen0 = next((r for r in intents0 if r["status"] in ("pending", "registered")), None)
                facts0 = formal_publish_intent._collect_reconciliation_facts(
                    store, repo, recorder, formal_publish_intent.coerce_measurement_stage(STAGE_CABLE_LOSS), sid, chosen0
                )
                self.assertEqual(formal_publish_intent.classify_reconciliation_window(facts0).window, "W5" if target_status is TaskDeliveryStatus.DELIVERED else "W3")

                transitions = []
                orig_tr = SqliteResumeStore.transition_delivery_status

                def spy_tr(self_st, req, *a, **kw):
                    dec = orig_tr(self_st, req, *a, **kw)
                    if dec.allowed and req.stage_task_id == sid:
                        transitions.append((req.expected_current.value, req.target.value, req.delivery_reason))
                    return dec

                with patch.object(SqliteResumeStore, "transition_delivery_status", new=spy_tr):
                    out = arch_with_store_factory.repair_artifacts(RUN_ID, retry_failed=True)
                self.assertFalse(out.has_failures, out.failures)
                pairs = [(a, b) for a, b, _ in transitions]
                if expected_entry == "PENDING_DELIVERY":
                    self.assertIn(
                        ("PENDING_DELIVERY", "REPAIRING"),
                        pairs,
                        "PENDING_DELIVERY 缺文件修复必须先按冻结表进入 REPAIRING",
                    )
                else:
                    self.assertEqual(
                        pairs[0][0], "REPAIRING", "W5 起点已在 REPAIRING，不应先退回其它窗口"
                    )
                self.assertIn(("REPAIRING", "DELIVERED"), pairs)
                for frm, to, _ in transitions:
                    self.assertNotEqual((frm, to), ("DELIVERY_FAILED", "REPAIRING"))
                csv_after = runs.load_manifest(RUN_ID).find_artifact(
                    ArtifactKind.CSV, source_result=CABLE_LOSS_INPUT_PATH
                )
                self.assertEqual(csv_after, csv_rec)
                self.assertEqual((layout.run_directory / csv_rec.path).read_bytes(), csv_bytes_before)
                self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)
                self.assertFalse(any(r["status"] == "unresolved" for r in store.read_publish_intents(sid)))

        # 直接 DELIVERED + 两 completed 记录但文件缺失（无需先显式进入 REPAIRING）：
        # S4.1 判 W5（to_repairing），repair_artifacts 必须经 DELIVERED→REPAIRING→DELIVERED 正向修复。
        for sub_name, unlink_report in (
            ("delivered_direct_missing_w5_csv", False),
            ("delivered_direct_missing_w5_both_completed_files", True),
        ):
            with self.subTest(initial="DELIVERED", scenario=sub_name):
                root, store, repo, runs, recorder, layout, generator = self._new_container(sub_name)
                sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)
                svc = _make_service(runs, repo, recorder, store, generator)
                self.assertTrue(svc.publish_and_archive(sid).success)
                self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)
                manifest_before = runs.load_manifest(RUN_ID)
                csv_rec = manifest_before.find_artifact(ArtifactKind.CSV, source_result=CABLE_LOSS_INPUT_PATH)
                report_rec = manifest_before.find_artifact(ArtifactKind.REPORT, source_result=CABLE_LOSS_INPUT_PATH)
                self.assertIs(csv_rec.status, ArtifactStatus.COMPLETED)
                self.assertIs(report_rec.status, ArtifactStatus.COMPLETED)
                csv_abs = layout.run_directory / csv_rec.path
                report_abs = layout.run_directory / report_rec.path
                csv_bytes = csv_abs.read_bytes()
                report_bytes = report_abs.read_bytes()
                csv_abs.unlink()
                if unlink_report:
                    report_abs.unlink()
                intents_before = store.read_publish_intents(sid)
                self.assertTrue(intents_before and all(r["status"] == "registered" for r in intents_before))

                # 原始事实未经 reconcile 即命中 W5（DELIVERED→REPAIRING，非 W7/unresolved）。
                chosen = next(r for r in intents_before if r["status"] in ("pending", "registered"))
                facts = formal_publish_intent._collect_reconciliation_facts(
                    store, repo, recorder, formal_publish_intent.coerce_measurement_stage(STAGE_CABLE_LOSS), sid, chosen
                )
                self.assertTrue(facts.all_completed)
                self.assertFalse(facts.completed_files_verified)
                decision = formal_publish_intent.classify_reconciliation_window(facts)
                self.assertEqual(decision.window, "W5", decision)
                self.assertNotIn("W7", decision.windows)
                self.assertEqual(decision.action, "to_repairing", decision)
                self.assertEqual(decision.target_status, TaskDeliveryStatus.REPAIRING.value, decision)
                self.assertTrue(decision.reason and str(decision.reason).strip())

                transitions = []
                orig_tr = SqliteResumeStore.transition_delivery_status

                def spy_tr_direct(self_st, req, *a, **kw):
                    dec = orig_tr(self_st, req, *a, **kw)
                    if dec.allowed and req.stage_task_id == sid:
                        transitions.append((req.expected_current.value, req.target.value, req.delivery_reason))
                    return dec

                arch = _make_archival(runs, generator, store)
                with patch.object(SqliteResumeStore, "transition_delivery_status", new=spy_tr_direct):
                    out_w5 = arch.repair_artifacts(RUN_ID, retry_failed=True)

                self.assertFalse(out_w5.has_failures, out_w5.failures)
                self.assertIn(ArtifactKind.CSV, out_w5.repaired)
                pairs = [(a, b) for a, b, _ in transitions]
                self.assertIn(("DELIVERED", "REPAIRING"), pairs, transitions)
                self.assertIn(("REPAIRING", "DELIVERED"), pairs, transitions)
                self.assertLess(
                    pairs.index(("DELIVERED", "REPAIRING")),
                    pairs.index(("REPAIRING", "DELIVERED")),
                    f"必须先经 W5 进入 REPAIRING 再修复回 DELIVERED: {transitions}",
                )
                for frm, to, reason in transitions:
                    self.assertNotEqual((frm, to), ("DELIVERED", "DELIVERY_FAILED"))
                    if (frm, to) == ("DELIVERED", "REPAIRING"):
                        self.assertTrue(reason, f"进入 REPAIRING 必须携带非空原因: {transitions}")
                self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)
                self.assertIsNone(_raw_reason(layout.resume_store_path, sid), "修复回 DELIVERED 后应清理 delivery_reason")
                self.assertEqual(store.read_publish_intents(sid), intents_before, "W5 正向修复不得改动或 unresolved 化 intent")
                manifest_after = runs.load_manifest(RUN_ID)
                self.assertEqual(manifest_after.artifacts, manifest_before.artifacts, "completed manifest 记录不可改写")
                self.assertEqual(manifest_after.stage(STAGE_CABLE_LOSS), manifest_before.stage(STAGE_CABLE_LOSS))
                self.assertEqual(csv_abs.read_bytes(), csv_bytes)
                self.assertEqual(report_abs.read_bytes(), report_bytes)
                self.assertEqual(
                    hashlib.sha256(csv_abs.read_bytes()).hexdigest(), csv_rec.sha256
                )
                self.assertEqual(
                    hashlib.sha256(report_abs.read_bytes()).hexdigest(), report_rec.sha256
                )
                runs.verify_artifact_files(RUN_ID)

                # 二次幂等调用：已 DELIVERED 且两 completed 文件均校验通过 → 不再进入 REPAIRING、仍成功。
                again = arch.repair_artifacts(RUN_ID, retry_failed=True)
                self.assertFalse(again.has_failures, again.failures)
                self.assertEqual(again.repaired, ())
                self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)

    def test_process_kill_in_repairing_recovers_repairing_under_s14b_lease_and_repairs(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("leasekill")
        sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)
        sib_sid = _seed_golden_stage(store, root, STAGE_DRIVER_MAPPING)
        svc = _make_service(runs, repo, recorder, store, generator)
        self.assertTrue(svc.publish_and_archive(sid).success)
        self.assertTrue(svc.publish_and_archive(sib_sid).success)

        # S4.1 分类器将“DELIVERED 下直接缺文件”判为 W7（拒绝修复）；本用例验证“已在 REPAIRING
        # 窗口内进程终止”的 S1.4b 租约恢复，故先经冻结表 explicit_repair 合法进入 REPAIRING 再删文件。
        moved = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.DELIVERED,
                target=TaskDeliveryStatus.REPAIRING,
                facts=DeliveryFacts(
                    formal_result_registered=True,
                    completed_artifact_issue=True,
                    explicit_repair=True,
                ),
                delivery_reason="explicit-repair-before-kill",
            )
        )
        self.assertTrue(moved.allowed, moved)
        manifest = runs.load_manifest(RUN_ID)
        csv_rec = manifest.find_artifact(ArtifactKind.CSV, source_result=CABLE_LOSS_INPUT_PATH)
        csv_bytes = (layout.run_directory / csv_rec.path).read_bytes()
        (layout.run_directory / csv_rec.path).unlink()
        sib_snap_before = _sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, sib_sid)
        mid_before = store.read_publish_intents(sid)[0]["measurement_id"]

        assert_crashes(
            self, _child_enter_repairing_then_crash, str(root), RUN_ID, STAGE_CABLE_LOSS, sid
        )

        reopened_store = _reopen_store(layout)
        self.assertEqual(
            reopened_store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.REPAIRING,
            "进程终止重启后仍必须保持 REPAIRING",
        )
        self.assertEqual(_raw_status(layout.resume_store_path, sib_sid), "DELIVERED")
        csv_manifest_mid = runs.load_manifest(RUN_ID).find_artifact(
            ArtifactKind.CSV, source_result=CABLE_LOSS_INPUT_PATH
        )
        self.assertEqual(csv_manifest_mid, csv_rec, "manifest completed 记录在修复期间不可变")

        # 经 S1.4b 取得有效会话租约与凭证，在租约内完成显式修复 → REPAIRING→DELIVERED。
        ownership = ResumeSessionOwnership(runs.root)
        with ownership.session(RUN_ID, reopened_store) as lease:
            self.assertTrue(lease.held)
            self.assertTrue(ownership.is_session_active(RUN_ID))
            arch_in_lease = _make_archival(runs, generator, reopened_store)
            repair_out = arch_in_lease.repair_artifacts(RUN_ID, retry_failed=True)
            self.assertFalse(repair_out.has_failures, repair_out.failures)
            self.assertEqual(
                reopened_store.read_summary(sid).delivery_status,
                TaskDeliveryStatus.DELIVERED,
            )
            self.assertIsNone(_raw_reason(layout.resume_store_path, sid), "修复成功后清理 delivery_reason")
        self.assertFalse(ownership.is_session_active(RUN_ID))
        self.assertEqual((layout.run_directory / csv_rec.path).read_bytes(), csv_bytes)
        self.assertEqual(reopened_store.read_publish_intents(sid)[0]["measurement_id"], mid_before)
        self.assertEqual(
            _sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, sib_sid), sib_snap_before
        )

    def test_repair_failure_keeps_repairing_with_persisted_reason_and_untouched_files(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("repfail")
        sid = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
        svc = _make_service(runs, repo, recorder, store, generator)
        self.assertTrue(svc.publish_and_archive(sid).success)
        # S4.1 分类器把 DELIVERED 下文件损坏判为 W7（拒绝修复）；本用例验证修复生成失败时保持
        # REPAIRING 并持久原因、重启后不被误判 W7，故先经冻结表合法进入 REPAIRING（W5 修复窗口）。
        moved = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.DELIVERED,
                target=TaskDeliveryStatus.REPAIRING,
                facts=DeliveryFacts(
                    formal_result_registered=True,
                    completed_artifact_issue=True,
                    explicit_repair=True,
                ),
                delivery_reason="explicit-repair-repfail",
            )
        )
        self.assertTrue(moved.allowed, moved)
        manifest = runs.load_manifest(RUN_ID)
        csv_rec = manifest.find_artifact(ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH)
        csv_abs = layout.run_directory / csv_rec.path
        csv_abs.write_bytes(b"tampered-external-corruption")
        tampered_before = csv_abs.read_bytes()

        bad_gen = ArchiveArtifactGenerator(runs, report_plot_renderer=_fake_plots)
        real_gen = bad_gen.generate

        def wrong_bytes(request):
            real_gen(request)
            p = runs.layout(RUN_ID).run_directory / request.target_path
            p.write_bytes(p.read_bytes() + b"extra")
            return GeneratedArtifact(
                request.target_path,
                hashlib.sha256(p.read_bytes()).hexdigest(),
                len(p.read_bytes()),
            )

        bad_gen.generate = wrong_bytes
        ledger = []
        bad_arch = ResultArchivalService(runs=runs, generator=bad_gen, store=store, ledger_sink=ledger.append)
        out = bad_arch.repair_artifacts(RUN_ID, retry_failed=True)
        self.assertTrue(out.has_failures)
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.REPAIRING)
        reason1 = _raw_reason(layout.resume_store_path, sid)
        self.assertTrue(reason1)
        self.assertEqual(csv_abs.read_bytes(), tampered_before, "修复失败不得清理或覆盖原文件")
        self.assertEqual(
            runs.load_manifest(RUN_ID).find_artifact(ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH),
            csv_rec,
        )
        reopened = _reopen_store(layout)
        self.assertEqual(_raw_reason(layout.resume_store_path, sid), reason1)
        svc2 = _make_service(
            runs, repo, recorder, reopened, bad_gen, ledger=ledger,
            archival=ResultArchivalService(runs=runs, generator=bad_gen, store=reopened, ledger_sink=ledger.append),
        )
        out2 = svc2.publish_and_archive(sid)
        self.assertFalse(out2.success)
        self.assertEqual(out2.delivery_status, TaskDeliveryStatus.REPAIRING.value)
        self.assertTrue(_raw_reason(layout.resume_store_path, sid))
        self.assertTrue(any(e.get("reason") == "repair_failed" for e in ledger))

        good_arch = _make_archival(runs, generator, reopened)
        out3 = good_arch.repair_artifacts(RUN_ID, retry_failed=True)
        self.assertFalse(out3.has_failures)
        self.assertEqual(reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)
        self.assertEqual(hashlib.sha256(csv_abs.read_bytes()).hexdigest(), csv_rec.sha256)


class TombstoneAndIsolationDefenseTests(StageScopedS42TestCase):
    def test_retired_tombstone_and_deleted_pending_publish_are_refused_without_resurrection(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("tomb")
        sid_ret = _create_plain_measuring_task(store, RUN_ID, STAGE_CABLE_LOSS)
        store.retire_unfinished_task(sid_ret)
        tomb_before = _tombstone_row(layout.resume_store_path, sid_ret)
        self.assertIsNotNone(tomb_before)
        self.assertIsNone(_raw_status(layout.resume_store_path, sid_ret))

        # PENDING_PUBLISH 行并发/异常删除防御。
        sid_del = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
        prepare_publish_intent(store, sid_del, None)
        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
            raw.execute("PRAGMA foreign_keys = OFF")
            for tbl in reversed(TASK_SCOPED_TABLES):
                raw.execute(f"DELETE FROM {tbl} WHERE stage_task_id=?", (sid_del,))

        ledger = []
        svc = _make_service(runs, repo, recorder, store, generator, ledger=ledger)
        with (
            patch.object(
                SqliteResumeStore,
                "retire_unfinished_task",
                side_effect=AssertionError("归档/repair 严禁调用 retire_unfinished_task"),
            ) as spy_retire,
            patch(
                "application.resume.management_service.ResumeManagementService.delete_task",
                side_effect=AssertionError("归档/repair 严禁调用 delete_task"),
                create=True,
            ),
        ):
            for target_sid in (sid_ret, sid_del):
                self.assertFalse(svc.publish_and_archive(target_sid).success)
                self.assertFalse(svc.repair(target_sid).success)
                self.assertFalse(svc.reconcile(target_sid).success)
            self.assertEqual(spy_retire.call_count, 0)

        self.assertEqual(_tombstone_row(layout.resume_store_path, sid_ret), tomb_before)
        self.assertIsNone(_raw_status(layout.resume_store_path, sid_ret))
        self.assertIsNone(_raw_status(layout.resume_store_path, sid_del))
        self.assertEqual(_formal_stage_files(root, STAGE_CABLE_LOSS), {})
        self.assertEqual(_formal_stage_files(root, STAGE_AMPLIFIER), {})
        self.assertIsNone(runs.load_manifest(RUN_ID).stage(STAGE_CABLE_LOSS).result)
        self.assertIsNone(runs.load_manifest(RUN_ID).stage(STAGE_AMPLIFIER).result)
        self.assertFalse((layout.run_directory / "artifacts" / "cable_loss.csv").exists())
        self.assertFalse((layout.run_directory / "artifacts" / "amplifier.csv").exists())
        self.assertFalse(store.read_publish_intents(sid_ret))
        self.assertTrue(ledger)

    def test_repair_artifacts_skips_retired_stage_and_leaves_siblings_untouched(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("tombrep")
        cable_sid = _seed_golden_stage(store, root, STAGE_CABLE_LOSS)
        driver_sid = _seed_golden_stage(store, root, STAGE_DRIVER_MAPPING)
        svc = _make_service(runs, repo, recorder, store, generator)
        self.assertTrue(svc.publish_and_archive(cable_sid).success)
        self.assertTrue(svc.publish_and_archive(driver_sid).success)
        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
            row = raw.execute(
                "SELECT created_at FROM stage_tasks WHERE stage_task_id=?", (cable_sid,)
            ).fetchone()
            created_at_row = row[0]
            raw.execute("PRAGMA foreign_keys = OFF")
            for tbl in reversed(TASK_SCOPED_TABLES):
                raw.execute(f"DELETE FROM {tbl} WHERE stage_task_id=?", (cable_sid,))
            raw.execute(
                "INSERT INTO retired_stage_task_ids "
                "(stage_task_id, run_id, stage, original_created_at, retired_at, "
                "delete_operation_id, reason_code, audit_digest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cable_sid, RUN_ID, STAGE_CABLE_LOSS, created_at_row, CREATED_AT,
                    "op_tomb_test", "external_delete", "a" * 64,
                ),
            )

        tomb_before = _tombstone_row(layout.resume_store_path, cable_sid)
        self.assertIsNotNone(tomb_before)
        cable_csv = layout.run_directory / "artifacts" / "cable_loss.csv"
        cable_csv.unlink()
        sib_before = _sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, driver_sid)
        arch = _make_archival(runs, generator, store)
        out = arch.repair_artifacts(RUN_ID, retry_failed=True)
        self.assertIsNone(_raw_status(layout.resume_store_path, cable_sid), "墓碑阶段不得复活 stage_tasks 行")
        self.assertEqual(_tombstone_row(layout.resume_store_path, cable_sid), tomb_before)
        self.assertFalse(cable_csv.exists(), "已退役/墓碑阶段不得再新写交付产物文件")
        cable_stage_out = [s for s in out.stages if s.stage == STAGE_CABLE_LOSS][0]
        self.assertTrue(cable_stage_out.has_failures)
        self.assertEqual(_sibling_snapshot(root, runs, RUN_ID, STAGE_DRIVER_MAPPING, driver_sid), sib_before)

    def test_publish_and_repair_one_stage_never_changes_siblings_status_intent_or_files(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("sibiso")
        sids = {
            stage: _seed_golden_stage(store, root, stage)
            for stage in (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER)
        }
        svc = _make_service(runs, repo, recorder, store, generator)
        for stage, sid in sids.items():
            out = svc.publish_and_archive(sid)
            self.assertTrue(out.success, (stage, out.reason))

        real_gen = ArchiveArtifactGenerator.generate
        for target_stage, sibling_stages in (
            (STAGE_CABLE_LOSS, (STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER)),
            (STAGE_DRIVER_MAPPING, (STAGE_CABLE_LOSS, STAGE_AMPLIFIER)),
            (STAGE_AMPLIFIER, (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING)),
        ):
            sib_snaps = {
                st: _sibling_snapshot(root, runs, RUN_ID, st, sids[st]) for st in sibling_stages
            }
            # S4.1 分类器把 DELIVERED 下文件损坏判为 W7（阻断）；本用例验证目标阶段修复与失败
            # 不影响兄弟阶段，故每次损坏前先经冻结表 explicit_repair 合法进入 REPAIRING（W5 修复窗口）。
            sid_t = sids[target_stage]
            moved = store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=sid_t,
                    expected_current=TaskDeliveryStatus.DELIVERED,
                    target=TaskDeliveryStatus.REPAIRING,
                    facts=DeliveryFacts(
                        formal_result_registered=True,
                        completed_artifact_issue=True,
                        explicit_repair=True,
                    ),
                    delivery_reason="explicit-repair-sibling-isolation",
                )
            )
            self.assertTrue(moved.allowed, moved)
            # 状态进入 REPAIRING 后更新目标自身的兄弟快照基线（本循环只关注其它兄弟阶段不变）。
            sib_snaps = {
                st: _sibling_snapshot(root, runs, RUN_ID, st, sids[st]) for st in sibling_stages
            }
            target_csv = layout.run_directory / f"artifacts/{target_stage}.csv"
            target_csv_bytes = target_csv.read_bytes()
            target_csv.write_bytes(b"corrupted-target-stage-artifact")

            # 1) repair 目标阶段（真实生成器可修复成功）：兄弟完全不变。
            rep = svc.repair(sids[target_stage], retry_failed=True)
            self.assertTrue(rep.success, rep.reason)
            self.assertEqual(target_csv.read_bytes(), target_csv_bytes)
            for st, snap in sib_snaps.items():
                self.assertEqual(_sibling_snapshot(root, runs, RUN_ID, st, sids[st]), snap, (target_stage, st))

            # 2) 目标阶段产物损坏且修复生成器失败：目标保持 REPAIRING + 持久 delivery_reason，兄弟依然完全不变。
            moved_2 = store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=sid_t,
                    expected_current=TaskDeliveryStatus.DELIVERED,
                    target=TaskDeliveryStatus.REPAIRING,
                    facts=DeliveryFacts(
                        formal_result_registered=True,
                        completed_artifact_issue=True,
                        explicit_repair=True,
                    ),
                    delivery_reason="explicit-repair-sibling-isolation-fail",
                )
            )
            self.assertTrue(moved_2.allowed, moved_2)
            target_csv.write_bytes(b"corrupted-target-stage-artifact")

            def fail_target_only(gen_self, request):
                if request.stage == target_stage and request.kind is ArtifactKind.CSV:
                    raise ArtifactGenerationError("目标阶段模拟修复失败")
                return real_gen(gen_self, request)

            with patch.object(ArchiveArtifactGenerator, "generate", new=fail_target_only):
                fail_rep = svc.repair(sids[target_stage], retry_failed=True)
            self.assertFalse(fail_rep.success)
            self.assertEqual(fail_rep.delivery_status, TaskDeliveryStatus.REPAIRING.value)
            self.assertTrue(_raw_reason(layout.resume_store_path, sids[target_stage]))
            self.assertEqual(target_csv.read_bytes(), b"corrupted-target-stage-artifact")
            # manifest 不出现 repairing 状态，completed 记录未被改写。
            for rec in runs.load_manifest(RUN_ID).artifacts:
                self.assertNotEqual(rec.status.value, "repairing")
            for st, snap in sib_snaps.items():
                self.assertEqual(
                    _sibling_snapshot(root, runs, RUN_ID, st, sids[st]), snap,
                    ("after-fail", target_stage, st),
                )
            # 恢复目标阶段供下一个子测试继续。
            self.assertTrue(svc.repair(sids[target_stage], retry_failed=True).success)


class ArchiveRepairPrecheckDefenseTests(StageScopedS42TestCase):
    """B2：archive/repair 公开入口在 S4.1 对账 W7/unresolved、库打开/schema 失败时拒绝。"""

    def _assert_refused_non_success_archive(self, outcome):
        self.assertIsNotNone(outcome)
        self.assertNotEqual(outcome.archive_status.value, "completed", outcome)

    def _assert_refused_non_success_stage_repair(self, outcome):
        self.assertTrue(outcome.has_failures, outcome)
        self.assertEqual(outcome.repaired, ())
        self.assertEqual(outcome.unchanged, ())

    def _assert_unresolved_archival_entries_refused(self, label, setup_unresolved):
        root, store, repo, runs, recorder, layout, generator = self._new_container(label)
        stage = STAGE_AMPLIFIER
        sid = _seed_golden_stage(store, root, stage)
        reason_expected = setup_unresolved(store, runs, recorder, repo, sid, layout, generator)
        status_before = _raw_status(layout.resume_store_path, sid)
        manifest_before = runs.load_manifest(RUN_ID)
        formal_before = _formal_stage_files(root, stage)
        artifacts_dir = layout.run_directory / "artifacts"
        artifact_bytes_before = (
            {
                p.relative_to(layout.run_directory).as_posix(): p.read_bytes()
                for p in sorted(artifacts_dir.rglob("*"))
                if p.is_file()
            }
            if artifacts_dir.is_dir()
            else {}
        )

        ledger = []
        calls = []
        real_gen = generator.generate

        def spy_gen(request):
            calls.append((request.stage, request.kind.value))
            return real_gen(request)

        generator.generate = spy_gen
        arch = ResultArchivalService(
            runs=runs, generator=generator, store=store, ledger_sink=ledger.append
        )

        self._assert_refused_non_success_archive(
            arch.archive(ArchivalRequest(RUN_ID, stage), retry_failed=True)
        )
        from application.archival_service import archive_completed_stage

        self._assert_refused_non_success_archive(
            archive_completed_stage(arch, run_id=RUN_ID, stage=stage)
        )

        whole = arch.repair_artifacts(RUN_ID, retry_failed=True)
        self.assertTrue(whole.has_failures, whole)
        self.assertEqual(whole.repaired, ())
        self.assertTrue(whole.stages)
        self._assert_refused_non_success_stage_repair(
            arch.repair_stage_artifacts(RUN_ID, stage, retry_failed=True)
        )

        svc = StageFormalPublishService(
            runs=runs, archival=arch, stage_results=repo,
            store=store, stage_recorder=recorder, ledger_sink=ledger.append,
        )
        rep = svc.repair(sid, retry_failed=True)
        self.assertFalse(rep.success, rep)
        self.assertEqual(rep.delivery_status, status_before)

        self.assertEqual(calls, [], f"{label}: 禁止触发产物生成")
        self.assertEqual(_raw_status(layout.resume_store_path, sid), status_before)
        self.assertEqual(runs.load_manifest(RUN_ID), manifest_before)
        self.assertEqual(_formal_stage_files(root, stage), formal_before)
        artifact_bytes_after = (
            {
                p.relative_to(layout.run_directory).as_posix(): p.read_bytes()
                for p in sorted(artifacts_dir.rglob("*"))
                if p.is_file()
            }
            if artifacts_dir.is_dir()
            else {}
        )
        self.assertEqual(artifact_bytes_after, artifact_bytes_before)
        rows = store.read_publish_intents(sid)
        self.assertTrue(any(r["status"] == "unresolved" for r in rows), label)
        if reason_expected:
            self.assertTrue(
                all(
                    r["reason"] == reason_expected
                    for r in rows if r["status"] == "unresolved"
                ),
                (label, [r["reason"] for r in rows]),
            )
        self.assertTrue(ledger, f"{label}: 拒绝时必须登记台账")

    def test_after_s41_reconcile_w7_then_archive_and_repair_public_apis_refuse(self):
        def setup(store, runs, recorder, repo, sid, layout, generator):
            runs.mutate_manifest(
                RUN_ID,
                lambda m: m.with_artifact(
                    ArtifactRecord(
                        kind=ArtifactKind.CSV,
                        status=ArtifactStatus.PENDING,
                        source_result=AMPLIFIER_RESULT_PATH,
                    )
                ),
                operation="seed-w7-before-reconcile",
            )
            arch = _make_archival(runs, generator, store)
            svc = StageFormalPublishService(
                runs=runs, archival=arch, stage_results=repo,
                store=store, stage_recorder=recorder,
            )
            outcome_w = svc.reconcile(sid)
            assert not outcome_w.success and outcome_w.window == "W7", outcome_w
            assert _raw_status(layout.resume_store_path, sid) == "PENDING_PUBLISH"
            rows = store.read_publish_intents(sid)
            return next(r["reason"] for r in rows if r["status"] == "unresolved")

        self._assert_unresolved_archival_entries_refused("after_w7_reconcile", setup)

    def test_unresolved_from_protected_source_round_blocks_archive_and_repair(self):
        def setup(store, runs, recorder, repo, sid, layout, generator):
            with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                raw.execute(
                    "UPDATE scan_rounds SET status='protection_aborted', protection_triggered=1 "
                    "WHERE stage_task_id=? AND scan_round=2",
                    (sid,),
                )
            svc = _make_service(runs, repo, recorder, store, generator)
            pub = svc.publish_and_archive(sid)
            assert not pub.success
            assert _raw_status(layout.resume_store_path, sid) == "PENDING_PUBLISH"
            rows = store.read_publish_intents(sid)
            assert any(r["status"] == "unresolved" for r in rows), rows
            return None

        self._assert_unresolved_archival_entries_refused("protected_unresolved", setup)

    def test_pending_delivery_with_unresolved_intent_blocks_archive_and_repair(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("pd_unresolved")
        sid = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
        publish_formal_result(
            store, repo, recorder, STAGE_AMPLIFIER, sid, None, advance_delivery_status=False
        )
        store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                target=TaskDeliveryStatus.PENDING_DELIVERY,
                facts=DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
            )
        )
        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
            raw.execute(
                "UPDATE stage_tasks SET delivery_status='DELIVERY_FAILED' WHERE stage_task_id=?",
                (sid,),
            )
        w_out = reconcile_stage_windows(store, runs, repo, sid, stage_recorder=recorder)
        self.assertEqual(w_out.window, "W7")
        self.assertFalse(w_out.success)
        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
            raw.execute(
                "UPDATE stage_tasks SET delivery_status='PENDING_DELIVERY' WHERE stage_task_id=?",
                (sid,),
            )

        status_before = _raw_status(layout.resume_store_path, sid)
        manifest_before = runs.load_manifest(RUN_ID)
        calls = []
        real_gen = generator.generate

        def spy_gen(request):
            calls.append(request.kind.value)
            return real_gen(request)

        generator.generate = spy_gen
        arch = ResultArchivalService(runs=runs, generator=generator, store=store)
        self._assert_refused_non_success_archive(
            arch.archive(ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), retry_failed=True)
        )
        self._assert_refused_non_success_stage_repair(
            arch.repair_stage_artifacts(RUN_ID, STAGE_AMPLIFIER, retry_failed=True)
        )
        self.assertTrue(arch.repair_artifacts(RUN_ID, retry_failed=True).has_failures)
        self.assertEqual(calls, [])
        self.assertEqual(_raw_status(layout.resume_store_path, sid), status_before)
        self.assertEqual(runs.load_manifest(RUN_ID), manifest_before)
        self.assertTrue(all(r["status"] == "unresolved" for r in store.read_publish_intents(sid)))

    def test_existing_resume_db_open_failure_and_schema_version_fail_closed(self):
        from application.ports.result_artifacts import GeneratedArtifact
        from infrastructure.persistence.resume_schema import ResumeSchemaError

        class _SpyGen:
            supported_kinds = frozenset({ArtifactKind.CSV, ArtifactKind.REPORT})

            def __init__(self):
                self.calls = []

            def generate(self, request):
                self.calls.append(request.kind.value)
                return GeneratedArtifact(request.target_path, "0" * 64, 1)

        for mode in ("oserror", "resumestoreerror", "factory_none", "v99_store"):
            with self.subTest(mode=mode):
                root, store, repo, runs, recorder, layout, generator = self._new_container(f"db_{mode}")
                sid = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
                publish_formal_result(
                    store, repo, recorder, STAGE_AMPLIFIER, sid, None, advance_delivery_status=False
                )
                if mode == "v99_store":
                    with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                        raw.execute("UPDATE resume_meta SET value='99' WHERE key='schema_version'")

                    def factory(_rid):
                        raise ResumeSchemaError(
                            "version_unsupported: 续测 SQLite schema 版本不受支持: '99'",
                            reason_code="version_unsupported",
                        )
                elif mode == "oserror":
                    def factory(_rid):
                        raise OSError("Permission denied opening resume.sqlite3")
                elif mode == "resumestoreerror":
                    def factory(_rid):
                        raise ResumeStoreError("locked database", reason_code="store_read_error")
                else:
                    def factory(_rid):
                        return None

                db_bytes_before = layout.resume_store_path.read_bytes()
                manifest_before = runs.load_manifest(RUN_ID)
                ptr_abs = layout.run_directory / AMPLIFIER_RESULT_PATH
                ptr_bytes_before = ptr_abs.read_bytes()
                stage_files_before = _formal_stage_files(root, STAGE_AMPLIFIER)
                artifacts_before = layout.run_directory / "artifacts"
                spy_gen = _SpyGen()

                arch = ResultArchivalService(
                    runs=runs, generator=spy_gen, resume_store_factory=factory
                )
                self._assert_refused_non_success_archive(
                    arch.archive(ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), retry_failed=True)
                )
                whole = arch.repair_artifacts(RUN_ID, retry_failed=True)
                self.assertTrue(whole.has_failures, whole)
                self._assert_refused_non_success_stage_repair(
                    arch.repair_stage_artifacts(RUN_ID, STAGE_AMPLIFIER, retry_failed=True)
                )

                svc_factory = StageFormalPublishService(
                    runs=runs, archival=arch, stage_results=repo,
                    store_factory=factory, stage_recorder=recorder,
                )
                pub_f = svc_factory.publish_and_archive(sid)
                self.assertFalse(pub_f.success, pub_f)
                self.assertNotEqual(pub_f.delivery_status, "DELIVERED")

                self.assertEqual(spy_gen.calls, [], "库打开/schema 拒绝时不得触发产物生成")
                if mode != "v99_store":
                    self.assertEqual(
                        _raw_status(layout.resume_store_path, sid), "PENDING_PUBLISH"
                    )
                self.assertEqual(layout.resume_store_path.read_bytes(), db_bytes_before)
                self.assertEqual(runs.load_manifest(RUN_ID), manifest_before)
                self.assertEqual(ptr_abs.read_bytes(), ptr_bytes_before)
                self.assertEqual(_formal_stage_files(root, STAGE_AMPLIFIER), stage_files_before)
                self.assertEqual(
                    [p for p in artifacts_before.rglob("*") if p.is_file()]
                    if artifacts_before.exists() else [],
                    [],
                )

    def test_real_sqlite_v99_open_failure_fail_closed(self):
        root, store, repo, runs, recorder, layout, generator = self._new_container("real_v99")
        sid = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
        publish_formal_result(
            store, repo, recorder, STAGE_AMPLIFIER, sid, None, advance_delivery_status=False
        )
        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
            raw.execute("UPDATE resume_meta SET value='99' WHERE key='schema_version'")
        db_bytes_before = layout.resume_store_path.read_bytes()
        manifest_before = runs.load_manifest(RUN_ID)

        def real_factory(_rid):
            return SqliteResumeStore(
                layout.resume_store_path, create_schema=False, journal_mode="WAL"
            )

        arch = ResultArchivalService(
            runs=runs, generator=generator, resume_store_factory=real_factory
        )
        self._assert_refused_non_success_archive(
            arch.archive(ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), retry_failed=True)
        )
        self.assertTrue(arch.repair_artifacts(RUN_ID, retry_failed=True).has_failures)
        self._assert_refused_non_success_stage_repair(
            arch.repair_stage_artifacts(RUN_ID, STAGE_AMPLIFIER, retry_failed=True)
        )
        self.assertEqual(layout.resume_store_path.read_bytes(), db_bytes_before)
        self.assertEqual(runs.load_manifest(RUN_ID), manifest_before)
        self.assertEqual(archived_artifact_files(layout), {})

    def test_legacy_without_resume_db_still_archives_and_repairs_and_never_calls_factory(self):
        root = self.base / "legacy_no_db_b2"
        paths = PathService(root)
        repo = FileStageResultRepository(paths=paths)
        runs = RunRepository(root=root / "runs")
        layout, _ = runs.create_run({"run_id": RUN_ID}, run_id=RUN_ID)
        self.assertFalse(layout.resume_store_path.exists())
        rec = RunStageRecorder(runs, RUN_ID, stage_results=repo)
        rec.start(STAGE_AMPLIFIER)
        rec.complete(
            STAGE_AMPLIFIER,
            {
                "measurement_type": "amplifier",
                "status": "completed",
                "run_id": RUN_ID,
                "measurement_id": "20261227T030405Z_legacy_amp_b2",
                "created_at": CREATED_AT,
                "schema_version": "1.0",
            },
            result_path=AMPLIFIER_RESULT_PATH,
        )

        from application.ports.result_artifacts import GeneratedArtifact

        class _SimpleGen:
            supported_kinds = frozenset({ArtifactKind.CSV, ArtifactKind.REPORT})

            def generate(self, request):
                abs_path = layout.run_directory / request.target_path
                abs_path.parent.mkdir(parents=True, exist_ok=True)
                abs_path.write_bytes(b"artifact-content-" + request.kind.value.encode())
                return GeneratedArtifact(
                    request.target_path,
                    hashlib.sha256(abs_path.read_bytes()).hexdigest(),
                    abs_path.stat().st_size,
                )

        def forbidden_factory(_rid):
            raise AssertionError("无 resume.sqlite3 的旧运行绝不调用 resume_store_factory")

        arch = ResultArchivalService(
            runs=runs, generator=_SimpleGen(), resume_store_factory=forbidden_factory
        )
        out = arch.archive(ArchivalRequest(RUN_ID, STAGE_AMPLIFIER))
        self.assertEqual(out.archive_status.value, "completed")
        csv_abs = layout.run_directory / "artifacts" / "amplifier.csv"
        csv_abs.unlink()
        fixed = arch.repair_artifacts(RUN_ID, retry_failed=True)
        self.assertFalse(fixed.has_failures, fixed.failures)
        self.assertTrue(csv_abs.is_file())
        self.assertFalse(layout.resume_store_path.exists())


    def test_delivered_with_unresolved_intent_does_not_enter_repairing_or_regenerate(self):
        # 已 DELIVERED 且 CSV completed 文件缺失：正常 repair 会重建；但若任务持有 unresolved intent，
        # 必须先拒绝——不转 REPAIRING、不重新生成文件、不改 manifest completed 记录。
        root, store, repo, runs, recorder, layout, generator = self._new_container("deliv_unres")
        sid = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
        svc = _make_service(runs, repo, recorder, store, generator)
        self.assertTrue(svc.publish_and_archive(sid).success)
        store.mark_publish_intent_conflict_unresolved(
            sid, reason="manual_unresolved_hold"
        )
        manifest = runs.load_manifest(RUN_ID)
        csv_rec = manifest.find_artifact(
            ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
        )
        csv_abs = layout.run_directory / csv_rec.path
        csv_abs.unlink()

        arch = ResultArchivalService(runs=runs, generator=generator, store=store)
        arch_out = arch.archive(ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), retry_failed=True)
        self._assert_refused_non_success_archive(arch_out)
        rep_out = arch.repair_artifacts(RUN_ID, retry_failed=True)
        self.assertTrue(rep_out.has_failures)
        rep_one = arch.repair_stage_artifacts(RUN_ID, STAGE_AMPLIFIER, retry_failed=True)
        self.assertTrue(rep_one.has_failures)
        self.assertFalse(csv_abs.exists(), "unresolved 阻断时不得重建产物文件")
        self.assertEqual(
            store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED
        )
        self.assertEqual(runs.load_manifest(RUN_ID), manifest)
        reasons = [
            r["reason"] for r in store.read_publish_intents(sid) if r["status"] == "unresolved"
        ]
        self.assertEqual(reasons, ["manual_unresolved_hold"])

    def test_real_sqlite_readonly_store_on_v99_rejected_on_read_gate(self):
        # 只读 SqliteResumeStore 在 __init__ 时不做 schema 版本预检，首次读时才抛 ResumeStoreError；
        # ResultArchivalService 必须先做只读探活将其识别为 schema/version 拒绝而非无库回退。
        root, store, repo, runs, recorder, layout, generator = self._new_container("ro_v99")
        sid = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
        publish_formal_result(
            store, repo, recorder, STAGE_AMPLIFIER, sid, None, advance_delivery_status=False
        )
        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
            raw.execute("UPDATE resume_meta SET value='99' WHERE key='schema_version'")
        db_bytes_before = layout.resume_store_path.read_bytes()
        manifest_before = runs.load_manifest(RUN_ID)
        ro_store = SqliteResumeStore(layout.resume_store_path, read_only=True)

        arch = ResultArchivalService(runs=runs, generator=generator, store=ro_store)
        self._assert_refused_non_success_archive(
            arch.archive(ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), retry_failed=True)
        )
        self.assertTrue(arch.repair_artifacts(RUN_ID, retry_failed=True).has_failures)
        self._assert_refused_non_success_stage_repair(
            arch.repair_stage_artifacts(RUN_ID, STAGE_AMPLIFIER, retry_failed=True)
        )
        self.assertEqual(layout.resume_store_path.read_bytes(), db_bytes_before)
        self.assertEqual(runs.load_manifest(RUN_ID), manifest_before)
        self.assertEqual(archived_artifact_files(layout), {})


class UnreconciledW7MatrixTests(StageScopedS42TestCase):
    """严格服从 S4.1 唯一分类器：未预先 reconcile 的原始 W7/R5 事实集在所有公开入口均被前置阻断。

    所有用例从原始矛盾事实出发，**绝不先调 reconcile**，直接调用公开入口验证：
    非成功返回/抛错、原 ``delivery_status`` 不变、正文/manifest/产物文件字节不变、
    intent 身份/规划列不变、兄弟阶段不变、S4.1 执行器持久 ``unresolved`` + 非空 ``reason``、
    台账经非 None ``ledger_sink`` 真实回调且返回 DTO / 异常对象 ``ledger_entries`` 可获取，
    且二次调用（含跨实例重开 store）继续非成功、不改写首个 reason。
    """

    ENTRY_NAMES = (
        "archive",
        "archive_completed_stage",
        "repair_artifacts",
        "repair_stage_artifacts",
        "StageFormalPublishService.repair",
        "StageFormalPublishService.publish_and_archive",
        "publish_formal_stage_fn",
        "publish_resume_stage_delivery",
        "publish_resume_stage_delivery_none",
    )

    SCENARIOS = (
        "delivery_failed_no_failed",
        "pending_delivery_intent_metadata_conflict",
        "delivered_intent_metadata_conflict_files_intact",
        "delivered_intent_metadata_conflict_file_missing",
        "pending_publish_no_intent_manifest_identity_conflict",
        "pending_delivery_no_manifest_result",
        "repairing_intent_metadata_conflict",
        "pending_delivery_r5_unrebuildable_snapshot",
    )

    NEW_W7_SCENARIOS = (
        "pd_half_csv_failed",
        "pd_half_report_pending",
        "pd_half_csv_pending",
        "pd_both_na",
        "repairing_half_csv_failed",
        "repairing_both_pending",
        "repairing_only_csv_completed",
        "df_half_csv_failed_only",
        "pp_with_csv_completed_record",
    )

    # 原误标 W7 的两类 DELIVERED 事实：S4.1 裁决后属于 W5 修复分流（非 W7、不落 unresolved）。
    NEW_W5_DELIVERED_SCENARIOS = (
        "delivered_csv_missing_clean",
        "delivered_csv_tampered_clean",
    )

    def _set_raw_status(self, db_path: Path, sid: str, status: str) -> None:
        with closing(sqlite3.connect(str(db_path), isolation_level=None)) as raw:
            raw.execute(
                "UPDATE stage_tasks SET delivery_status=? WHERE stage_task_id=?",
                (status, sid),
            )

    def _seed_scenario(self, name: str, flavor: str, stage: str = STAGE_AMPLIFIER):
        root, store, repo, runs, recorder, layout, generator = self._new_container(name)
        sid = _seed_golden_stage(store, root, stage)
        source = (
            AMPLIFIER_RESULT_PATH
            if stage == STAGE_AMPLIFIER
            else default_stage_result_path(stage)
        )
        if flavor != "pending_delivery_no_manifest_result":
            publish_formal_result(
                store, repo, recorder, stage, sid, None, advance_delivery_status=False
            )

        if flavor == "delivery_failed_no_failed":
            self._set_raw_status(layout.resume_store_path, sid, "DELIVERY_FAILED")
        elif flavor.startswith("delivered_intent_metadata_conflict"):
            svc = _make_service(runs, repo, recorder, store, generator)
            self.assertTrue(svc.publish_and_archive(sid).success)
            if flavor.endswith("file_missing"):
                rec = runs.load_manifest(RUN_ID).find_artifact(
                    ArtifactKind.CSV, source_result=source
                )
                (layout.run_directory / rec.path).unlink()
            with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                raw.execute(
                    "UPDATE publish_intents SET created_at='2026-01-01T00:00:00Z' WHERE stage_task_id=?",
                    (sid,),
                )
        elif flavor == "pending_delivery_intent_metadata_conflict":
            self._set_raw_status(layout.resume_store_path, sid, "PENDING_DELIVERY")
            with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                raw.execute(
                    "UPDATE publish_intents SET created_at='2026-01-01T00:00:00Z' WHERE stage_task_id=?",
                    (sid,),
                )
        elif flavor == "repairing_intent_metadata_conflict":
            self._set_raw_status(layout.resume_store_path, sid, "REPAIRING")
            with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                raw.execute(
                    "UPDATE publish_intents SET created_at='2026-01-01T00:00:00Z' WHERE stage_task_id=?",
                    (sid,),
                )
        elif flavor == "pending_publish_no_intent_manifest_identity_conflict":
            with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                raw.execute("DELETE FROM publish_intents WHERE stage_task_id=?", (sid,))
            ptr_path = layout.run_directory / source
            doc = json.loads(ptr_path.read_text(encoding="utf-8"))
            doc["sha256"] = "0" * 64
            ptr_path.write_text(json.dumps(doc), encoding="utf-8")
            runs.register_file(RUN_ID, source, stage=stage)
        elif flavor == "pending_delivery_no_manifest_result":
            self._set_raw_status(layout.resume_store_path, sid, "PENDING_DELIVERY")
        elif flavor == "pending_delivery_r5_unrebuildable_snapshot":
            # 破坏 frozen_documents 的 sha256（保持 quick_check 物理完整，触发 R5 不可重建而非 B6）
            self._set_raw_status(layout.resume_store_path, sid, "PENDING_DELIVERY")
            with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                raw.execute(
                    "UPDATE frozen_documents SET sha256=? WHERE stage_task_id=? AND kind='config'",
                    ("0" * 64, sid),
                )
        elif flavor in (
            "pd_half_csv_failed",
            "pd_half_report_pending",
            "pd_half_csv_pending",
            "pd_both_na",
            "repairing_half_csv_failed",
            "repairing_both_pending",
            "repairing_only_csv_completed",
            "df_half_csv_failed_only",
            "pp_with_csv_completed_record",
        ):
            status_map = {
                "pd_": "PENDING_DELIVERY",
                "repairing_": "REPAIRING",
                "df_": "DELIVERY_FAILED",
                "pp_": "PENDING_PUBLISH",
            }
            prefix = next(k for k in status_map if flavor.startswith(k))
            self._set_raw_status(layout.resume_store_path, sid, status_map[prefix])

            def _add(kind, st, *, path=None, sha256=None, size_bytes=None, error=None):
                rec = ArtifactRecord(
                    kind=kind,
                    status=st,
                    source_result=source,
                    path=path,
                    sha256=sha256,
                    size_bytes=size_bytes,
                    error=error,
                )
                runs.mutate_manifest(
                    RUN_ID, lambda m, r=rec: m.with_artifact(r), operation=f"seed-{flavor}"
                )

            def _csv_file_and_rec(delete=False):
                from application.ports.result_artifacts import ArtifactGenerationRequest
                gen = ArchiveArtifactGenerator(runs, report_plot_renderer=_fake_plots)
                out = gen.generate(
                    ArtifactGenerationRequest(
                        run_id=RUN_ID,
                        stage=stage,
                        kind=ArtifactKind.CSV,
                        target_path=f"artifacts/{stage}_probe.csv",
                        source_result=source,
                    )
                )
                if delete:
                    (layout.run_directory / out.path).unlink()
                return out

            if flavor == "pd_half_csv_failed":
                _add(ArtifactKind.CSV, ArtifactStatus.FAILED, error="半套 CSV failed")
            elif flavor == "pd_half_report_pending":
                _add(ArtifactKind.REPORT, ArtifactStatus.PENDING)
            elif flavor == "pd_half_csv_pending":
                _add(ArtifactKind.CSV, ArtifactStatus.PENDING)
            elif flavor == "pd_both_na":
                _add(ArtifactKind.CSV, ArtifactStatus.NOT_APPLICABLE)
                _add(ArtifactKind.REPORT, ArtifactStatus.NOT_APPLICABLE)
            elif flavor == "repairing_half_csv_failed":
                _add(ArtifactKind.CSV, ArtifactStatus.FAILED, error="repairing 半套 failed")
            elif flavor == "repairing_both_pending":
                _add(ArtifactKind.CSV, ArtifactStatus.PENDING)
                _add(ArtifactKind.REPORT, ArtifactStatus.PENDING)
            elif flavor == "repairing_only_csv_completed":
                out = _csv_file_and_rec()
                _add(
                    ArtifactKind.CSV,
                    ArtifactStatus.COMPLETED,
                    path=out.path,
                    sha256=out.sha256,
                    size_bytes=out.size_bytes,
                )
            elif flavor == "df_half_csv_failed_only":
                _add(ArtifactKind.CSV, ArtifactStatus.FAILED, error="DELIVERY_FAILED 半套 failed")
            elif flavor == "pp_with_csv_completed_record":
                out = _csv_file_and_rec()
                _add(
                    ArtifactKind.CSV,
                    ArtifactStatus.COMPLETED,
                    path=out.path,
                    sha256=out.sha256,
                    size_bytes=out.size_bytes,
                )
            else:
                raise AssertionError(flavor)
            # 注意：repairing_only_csv_completed 探针文件使用非交付路径 artifacts/<stage>_probe.csv，
            # 为严格满足“产物字节不变”，下方快照覆盖整个 run_dir 所有非 SQLite 文件（含该探针文件）。
            # 但 S4.1 采集器检查 manifest 记录中的路径，真实文件存在且 sha256 匹配 → non-all-completed W7。
        elif flavor == "delivered_csv_missing_clean":
            svc = _make_service(runs, repo, recorder, store, generator)
            self.assertTrue(svc.publish_and_archive(sid).success)
            rec = runs.load_manifest(RUN_ID).find_artifact(ArtifactKind.CSV, source_result=source)
            (layout.run_directory / rec.path).unlink()
        elif flavor == "delivered_csv_tampered_clean":
            svc = _make_service(runs, repo, recorder, store, generator)
            self.assertTrue(svc.publish_and_archive(sid).success)
            rec = runs.load_manifest(RUN_ID).find_artifact(ArtifactKind.CSV, source_result=source)
            csv_abs = layout.run_directory / rec.path
            csv_abs.write_bytes(csv_abs.read_bytes() + b"-tampered-bytes")
        else:
            raise AssertionError(flavor)
        return root, store, repo, runs, recorder, layout, generator, sid, source

    def _business_dir_files(self, run_dir: Path) -> dict[str, bytes]:
        """运行目录下全部非 SQLite 业务文件（含子目录中的正文、manifest、CSV/报告）字节快照。"""
        run_dir = Path(run_dir)
        return {
            p.relative_to(run_dir).as_posix(): p.read_bytes()
            for p in sorted(run_dir.rglob("*"))
            if p.is_file() and not p.name.startswith("resume.sqlite3")
        }

    def _invoke_entry(
        self, entry_name: str, stage: str, *, runs, store, repo, recorder, generator, arch
    ):
        stage_task_id = f"{RUN_ID}:{stage}"
        if entry_name == "archive":
            return arch.archive(ArchivalRequest(RUN_ID, stage), retry_failed=True)
        if entry_name == "archive_completed_stage":
            return archive_completed_stage(arch, run_id=RUN_ID, stage=stage)
        if entry_name == "repair_artifacts":
            return arch.repair_artifacts(RUN_ID, retry_failed=True)
        if entry_name == "repair_stage_artifacts":
            return arch.repair_stage_artifacts(RUN_ID, stage, retry_failed=True)
        if entry_name in (
            "StageFormalPublishService.repair",
            "StageFormalPublishService.publish_and_archive",
        ):
            svc = StageFormalPublishService(
                runs=runs, archival=arch, stage_results=repo,
                store=store, stage_recorder=recorder,
                ledger_sink=arch._ledger_sink,
            )
            self._last_repair_service = svc
            if entry_name == "StageFormalPublishService.repair":
                return svc.repair(stage_task_id, retry_failed=True)
            return svc.publish_and_archive(stage_task_id, retry_failed=True)
        self._last_repair_service = None
        if entry_name == "publish_formal_stage_fn":
            return publish_formal_stage(
                store,
                runs,
                repo,
                arch,
                stage_task_id,
                stage_recorder=recorder,
                retry_failed=True,
                ledger_sink=arch._ledger_sink,
            )
        if entry_name == "publish_resume_stage_delivery":
            return publish_resume_stage_delivery(
                store=store,
                runs=runs,
                stage_results=repo,
                stage_recorder=recorder,
                archival_service=arch,
                stage=stage,
                stage_task_id=stage_task_id,
            )
        if entry_name == "publish_resume_stage_delivery_none":
            return publish_resume_stage_delivery(
                store=store,
                runs=runs,
                stage_results=repo,
                stage_recorder=recorder,
                archival_service=None,
                stage=stage,
                stage_task_id=stage_task_id,
                ledger_sink=arch._ledger_sink,
            )
        raise AssertionError(entry_name)

    def _assert_non_success_return(self, entry_name: str, result) -> tuple | None:
        self.assertIsNotNone(result, entry_name)
        if entry_name in ("archive", "archive_completed_stage"):
            self.assertNotEqual(result.archive_status, ArchivalStatus.COMPLETED, entry_name)
            return result.ledger_entries
        if entry_name == "repair_artifacts":
            self.assertTrue(result.has_failures, entry_name)
            self.assertEqual(result.repaired, (), entry_name)
            return result.ledger_entries
        if entry_name == "repair_stage_artifacts":
            self.assertTrue(result.has_failures, entry_name)
            self.assertEqual(result.repaired, (), entry_name)
            self.assertEqual(result.unchanged, (), entry_name)
            return result.ledger_entries
        if entry_name in (
            "StageFormalPublishService.repair",
            "StageFormalPublishService.publish_and_archive",
            "publish_formal_stage_fn",
        ):
            self.assertFalse(result.success, entry_name)
            self.assertIn(result.window, ("W7", "R5"), (entry_name, result))
            return result.ledger_entries
        self.fail(f"{entry_name} 必须抛 PublishIntentConflictError，不应返回 {result!r}")
        return None

    def test_unreconciled_w7_matrix_all_entries_refuse_before_state_or_file_writes(self):
        self._run_w7_matrix(self.SCENARIOS, "w7base")

    def test_new_w7_classifier_flavors_all_entries_refuse_without_prior_reconcile(self):
        """其余新增分类器 W7 事实：半套 pending/failed/both NA、REPAIRING 非全完成等仍严格 W7 阻断。"""
        self._run_w7_matrix(self.NEW_W7_SCENARIOS, "w7new")

    def test_delivered_completed_missing_or_tampered_w5_flavors_repair_positive_without_prior_reconcile(self):
        """DELIVERED + 两 completed 但 CSV 缺失/篡改 → W5 修复窗口：不预 reconcile 也不落 unresolved。

        对全部 9 个公开入口 × 有/无 ledger sink（2×9×2=36 组）验证：
        - 原始事实经 S4.1 分类器判 W5 且不含 W7，所有入口前置均不落 ``unresolved``；
        - 修复类入口（``repair_artifacts`` / ``repair_stage_artifacts`` / ``service.repair``）经
          ``DELIVERED→REPAIRING→DELIVERED`` 正向闭环成功，文件 sha256 与登记一致；
        - 组合发布入口（``service.publish_and_archive`` / ``publish_formal_stage`` / ``publish_resume_stage_delivery``）
          委托 W5 修复成功回 ``DELIVERED``；
        - ``archive`` / ``archive_completed_stage`` 前置 S4.1 判 W5 放行，主体拒绝复用损坏 completed 而转入
          ``REPAIRING``（不伪造文件），随后 ``repair_artifacts`` 闭环修复回 ``DELIVERED``；
        - ``publish_resume_stage_delivery_none``（无 archival）幂等核对正文引用、不伪造产物、不改 ``DELIVERED``。
        """
        repair_entries = (
            "repair_artifacts",
            "repair_stage_artifacts",
            "StageFormalPublishService.repair",
        )
        publish_entries = (
            "StageFormalPublishService.publish_and_archive",
            "publish_formal_stage_fn",
            "publish_resume_stage_delivery",
        )
        archive_entries = ("archive", "archive_completed_stage")
        # publish_resume_stage_delivery_none（archival_service=None）仅走 S4.1 正式结果兼容核对，不生成产物。

        for flavor in self.NEW_W5_DELIVERED_SCENARIOS:
            for entry_name in self.ENTRY_NAMES:
                for with_sink in (True, False):
                    label = f"{flavor}::{entry_name}::sink={int(with_sink)}"
                    with self.subTest(case=label):
                        stage = STAGE_AMPLIFIER
                        sib_stage = STAGE_DRIVER_MAPPING
                        digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:16]
                        root, store, repo, runs, recorder, layout, generator, sid, source = self._seed_scenario(
                            f"w5deliv_{digest}", flavor, stage=stage
                        )
                        sib_sid = _seed_golden_stage(store, root, sib_stage)
                        sib_pub = _make_service(runs, repo, recorder, store, generator).publish_and_archive(sib_sid)
                        self.assertTrue(sib_pub.success, sib_pub.reason)

                        # 不预先 reconcile、不预写 unresolved：直接断言原始分类为 W5。
                        intents0 = store.read_publish_intents(sid)
                        self.assertTrue(intents0 and all(r["status"] == "registered" for r in intents0))
                        chosen0 = next(r for r in intents0 if r["status"] in ("pending", "registered"))
                        facts0 = formal_publish_intent._collect_reconciliation_facts(
                            store, repo, recorder, formal_publish_intent.coerce_measurement_stage(stage), sid, chosen0
                        )
                        self.assertEqual(facts0.delivery_status, TaskDeliveryStatus.DELIVERED.value)
                        self.assertTrue(facts0.all_completed)
                        self.assertFalse(facts0.completed_files_verified)
                        decision0 = formal_publish_intent.classify_reconciliation_window(facts0)
                        self.assertEqual(decision0.window, "W5", (label, decision0))
                        self.assertNotIn("W7", decision0.windows, (label, decision0))
                        self.assertEqual(decision0.action, "to_repairing", (label, decision0))

                        manifest_before = runs.load_manifest(RUN_ID)
                        csv_rec = manifest_before.find_artifact(ArtifactKind.CSV, source_result=source)
                        report_rec = manifest_before.find_artifact(ArtifactKind.REPORT, source_result=source)
                        csv_abs = layout.run_directory / csv_rec.path
                        report_abs = layout.run_directory / report_rec.path
                        report_orig_sha = report_rec.sha256
                        report_orig_bytes = report_abs.read_bytes()
                        csv_bytes_before_call = csv_abs.read_bytes() if csv_abs.is_file() else None

                        sib_snap_before = _sibling_snapshot(root, runs, RUN_ID, sib_stage, sib_sid)
                        formal_before = _formal_stage_files(root, stage)
                        ledger: list[dict] = []
                        arch = ResultArchivalService(
                            runs=runs,
                            generator=generator,
                            store=store,
                            ledger_sink=(ledger.append if with_sink else None),
                            stage_results=repo,
                            stage_recorder=recorder,
                        )

                        transitions = []
                        orig_tr = SqliteResumeStore.transition_delivery_status

                        def spy_tr(self_st, req, *a, **kw):
                            dec = orig_tr(self_st, req, *a, **kw)
                            if dec.allowed and req.stage_task_id == sid:
                                transitions.append((req.expected_current.value, req.target.value, req.delivery_reason))
                            return dec

                        if entry_name in ("archive", "archive_completed_stage"):
                            try:
                                with patch.object(SqliteResumeStore, "transition_delivery_status", new=spy_tr):
                                    res = self._invoke_entry(
                                        entry_name,
                                        stage,
                                        runs=runs,
                                        store=store,
                                        repo=repo,
                                        recorder=recorder,
                                        generator=generator,
                                        arch=arch,
                                    )
                            except ArchivalRequestError:
                                self.assertEqual(entry_name, "archive", label)
                                res = None
                        else:
                            with patch.object(SqliteResumeStore, "transition_delivery_status", new=spy_tr):
                                res = self._invoke_entry(
                                    entry_name,
                                    stage,
                                    runs=runs,
                                    store=store,
                                    repo=repo,
                                    recorder=recorder,
                                    generator=generator,
                                    arch=arch,
                                )

                        self.assertEqual(_formal_stage_files(root, stage), formal_before, f"{label}: 正式正文不得被改写")
                        self.assertEqual(
                            runs.load_manifest(RUN_ID).find_artifact(ArtifactKind.CSV, source_result=source),
                            csv_rec,
                            f"{label}: CSV completed 记录不得被改写",
                        )
                        self.assertEqual(
                            runs.load_manifest(RUN_ID).find_artifact(ArtifactKind.REPORT, source_result=source),
                            report_rec,
                            f"{label}: REPORT completed 记录不得被改写",
                        )
                        self.assertEqual(report_abs.read_bytes(), report_orig_bytes, f"{label}: 完好报告不得被改写")
                        self.assertEqual(
                            hashlib.sha256(report_abs.read_bytes()).hexdigest(), report_orig_sha, label
                        )
                        self.assertEqual(
                            _sibling_snapshot(root, runs, RUN_ID, sib_stage, sib_sid),
                            sib_snap_before,
                            f"{label}: 兄弟阶段不得改动",
                        )
                        self.assertFalse(
                            any(r["status"] == "unresolved" for r in store.read_publish_intents(sid)),
                            f"{label}: W5 修复窗口严禁落 unresolved intent",
                        )

                        if entry_name in archive_entries:
                            # 公开 archive 发现 completed 文件缺失/篡改：前置 S4.1 判 W5 放行（不落 W7/unresolved），
                            # archive 主体因 completed 文件不可复用而进入 REPAIRING（带非空原因）且不伪造/重写产物；
                            # 随后经 repair_artifacts 完成 W5 闭环修复回 DELIVERED 且字节与登记 sha256 一致。
                            pairs = [(a, b) for a, b, _ in transitions]
                            self.assertIn(("DELIVERED", "REPAIRING"), pairs, (label, transitions))
                            self.assertEqual(_raw_status(layout.resume_store_path, sid), "REPAIRING", label)
                            self.assertTrue(_raw_reason(layout.resume_store_path, sid), label)
                            self.assertEqual(
                                csv_abs.read_bytes() if csv_abs.is_file() else None,
                                csv_bytes_before_call,
                                f"{label}: archive 拒绝复用损坏 completed 时不得重写/伪造该文件",
                            )
                            if entry_name == "archive":
                                self.assertIsNone(res, f"{label}: archive 对损坏 completed 抛 ArchivalRequestError")
                            else:
                                self.assertIsNone(res, f"{label}: archive_completed_stage 对 ArchivalRequestError 降级返回 None")

                            repaired = arch.repair_artifacts(RUN_ID, retry_failed=True)
                            self.assertFalse(repaired.has_failures, (label, repaired.failures))
                            self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED, label)
                            self.assertTrue(csv_abs.is_file(), label)
                            self.assertEqual(hashlib.sha256(csv_abs.read_bytes()).hexdigest(), csv_rec.sha256, label)
                            self.assertFalse(
                                any(r["status"] == "unresolved" for r in store.read_publish_intents(sid)), label
                            )
                        else:
                            self.assertIsNotNone(res, label)
                            self.assertEqual(_raw_status(layout.resume_store_path, sid), "DELIVERED", label)

                            if entry_name in repair_entries:
                                pairs = [(a, b) for a, b, _ in transitions]
                                self.assertIn(("DELIVERED", "REPAIRING"), pairs, (label, transitions))
                                self.assertIn(("REPAIRING", "DELIVERED"), pairs, (label, transitions))
                                self.assertTrue(csv_abs.is_file(), label)
                                self.assertEqual(hashlib.sha256(csv_abs.read_bytes()).hexdigest(), csv_rec.sha256, label)
                                if entry_name == "repair_artifacts":
                                    self.assertFalse(res.has_failures, (label, res.failures))
                                    self.assertIn(ArtifactKind.CSV, res.repaired)
                                elif entry_name == "repair_stage_artifacts":
                                    self.assertFalse(res.has_failures, (label, res.failures))
                                    self.assertIn(ArtifactKind.CSV, res.repaired)
                                else:
                                    self.assertTrue(res.success, (label, res.reason))
                                    self.assertEqual(res.delivery_status, "DELIVERED", label)
                            elif entry_name in publish_entries:
                                pairs = [(a, b) for a, b, _ in transitions]
                                self.assertIn(("DELIVERED", "REPAIRING"), pairs, (label, transitions))
                                self.assertIn(("REPAIRING", "DELIVERED"), pairs, (label, transitions))
                                self.assertEqual(hashlib.sha256(csv_abs.read_bytes()).hexdigest(), csv_rec.sha256, label)
                                if entry_name == "publish_resume_stage_delivery":
                                    ref, plan, arch_out = res
                                    self.assertIsNotNone(ref, label)
                                    self.assertIsNotNone(plan, label)
                                    self.assertIsNotNone(arch_out, label)
                                else:
                                    self.assertTrue(res.success, (label, res.reason, res.window))
                                    self.assertEqual(res.delivery_status, "DELIVERED", label)
                                    self.assertEqual(res.window, "W5", label)
                            elif entry_name == "publish_resume_stage_delivery_none":
                                # publish_resume_stage_delivery_none：S4.1 幂等核对正文引用后返回 (ref, plan, None)，
                                # 不写交付产物、不改交付状态、不落 unresolved。
                                ref, plan, arch_out = res
                                self.assertIsNotNone(ref, label)
                                self.assertIsNotNone(plan, label)
                                self.assertIsNone(arch_out, label)
                                self.assertEqual(
                                    csv_abs.read_bytes() if csv_abs.is_file() else None,
                                    csv_bytes_before_call,
                                    f"{label}: None 归档模式不得改写产物现场",
                                )
                            else:
                                self.fail(f"未覆盖的入口分类: {entry_name}")

    def _run_w7_matrix(self, scenarios, tag: str):
        for flavor in scenarios:
            for entry_name in self.ENTRY_NAMES:
                for with_sink in (True, False):
                    label = f"{flavor}::{entry_name}::sink={int(with_sink)}"
                    with self.subTest(case=label):
                        stage = STAGE_AMPLIFIER
                        sib_stage = STAGE_DRIVER_MAPPING
                        digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:16]
                        root, store, repo, runs, recorder, layout, generator, sid, source = self._seed_scenario(
                            f"{tag}_{digest}",
                            flavor,
                            stage=stage,
                        )
                        # 播种一个已 DELIVERED 且产物完好的兄弟阶段，验证入口绝不误伤兄弟。
                        sib_sid = _seed_golden_stage(store, root, sib_stage)
                        sib_pub = _make_service(runs, repo, recorder, store, generator).publish_and_archive(sib_sid)
                        self.assertTrue(sib_pub.success, sib_pub.reason)

                        # 直接对原始事实采集并调分类器核验（不先 reconcile，不预写 unresolved）。
                        intents0 = store.read_publish_intents(sid)
                        self.assertFalse(
                            any(r["status"] == "unresolved" for r in intents0),
                            "用例必须从未预落 unresolved 的原始事实集出发",
                        )
                        chosen0 = (
                            next((r for r in intents0 if r["status"] in ("pending", "registered")), None)
                            or (intents0[-1] if intents0 else None)
                        )
                        facts0 = formal_publish_intent._collect_reconciliation_facts(
                            store,
                            repo,
                            recorder,
                            formal_publish_intent.coerce_measurement_stage(stage),
                            sid,
                            chosen0,
                        )
                        is_r5_scenario = facts0.unrebuildable_reason is not None
                        if is_r5_scenario:
                            self.assertTrue(facts0.intent_metadata_valid and facts0.fixed_metadata_valid, label)
                        else:
                            decision0 = formal_publish_intent.classify_reconciliation_window(facts0)
                            self.assertEqual(decision0.window, "W7", (label, decision0))

                        status_before = _raw_status(layout.resume_store_path, sid)
                        manifest_path = layout.manifest_path
                        manifest_bytes_before = manifest_path.read_bytes()
                        manifest_before = runs.load_manifest(RUN_ID)
                        all_run_files_before = self._business_dir_files(layout.run_directory)
                        intent_rows_before = _intent_rows_dicts(layout.resume_store_path, sid)
                        sib_snap_before = _sibling_snapshot(root, runs, RUN_ID, sib_stage, sib_sid)

                        ledger: list[dict] = []
                        calls: list[tuple[str, str]] = []
                        real_gen = generator.generate

                        def spy_gen(request, _calls=calls, _real=real_gen):
                            _calls.append((request.stage, request.kind.value))
                            return _real(request)

                        generator.generate = spy_gen
                        arch = ResultArchivalService(
                            runs=runs,
                            generator=generator,
                            store=store,
                            ledger_sink=(ledger.append if with_sink else None),
                            stage_results=repo,
                        )

                        try:
                            res = self._invoke_entry(
                                entry_name,
                                stage,
                                runs=runs,
                                store=store,
                                repo=repo,
                                recorder=recorder,
                                generator=generator,
                                arch=arch,
                            )
                        except PublishIntentConflictError as error:
                            self.assertTrue(str(error.reason_code).strip(), label)
                            self.assertTrue(getattr(error, "ledger_entries", None), label)
                            if with_sink:
                                self.assertTrue(ledger, f"{label}: 非 None sink 必须收到台账回调")
                                self.assertEqual(len(ledger), len(error.ledger_entries), label)
                        else:
                            outcome_entries = self._assert_non_success_return(entry_name, res)
                            self.assertTrue(outcome_entries, f"{label}: DTO 必须携带非空 ledger_entries")
                            if entry_name.startswith("StageFormalPublishService."):
                                inst_entries = self._last_repair_service.ledger_entries
                            elif entry_name == "publish_formal_stage_fn":
                                inst_entries = outcome_entries
                            else:
                                inst_entries = arch.ledger_entries
                            self.assertTrue(inst_entries, f"{label}: 实例台账出口必须非空")
                            if with_sink:
                                self.assertTrue(ledger, f"{label}: 显式 ledger_sink 必须收到回调")
                                self.assertEqual(len(ledger), len(outcome_entries), label)

                        self.assertEqual(calls, [], f"{label}: 禁止生成任何产物")
                        self.assertEqual(
                            _raw_status(layout.resume_store_path, sid),
                            status_before,
                            f"{label}: 原 TaskDeliveryStatus 必须保持不变",
                        )
                        self.assertEqual(manifest_path.read_bytes(), manifest_bytes_before, label)
                        self.assertEqual(runs.load_manifest(RUN_ID), manifest_before, label)
                        self.assertEqual(
                            self._business_dir_files(layout.run_directory),
                            all_run_files_before,
                            f"{label}: 正文/manifest/产物字节必须全部不变",
                        )
                        _assert_intent_identity_columns_unchanged(
                            self, intent_rows_before, _intent_rows_dicts(layout.resume_store_path, sid)
                        )
                        self.assertEqual(
                            _sibling_snapshot(root, runs, RUN_ID, sib_stage, sib_sid),
                            sib_snap_before,
                            f"{label}: 兄弟阶段不得改动",
                        )
                        rows1 = store.read_publish_intents(sid)
                        unres1 = [r for r in rows1 if r["status"] == "unresolved"]
                        self.assertTrue(unres1, f"{label}: 必须持久 unresolved intent")
                        self.assertTrue(all(r["reason"] and str(r["reason"]).strip() for r in unres1))
                        first_reason = unres1[0]["reason"]

                        # 二次调用（重开 store，跨实例）：仍非成功/抛错、保持原状态、原 reason 不被改写。
                        store2 = _reopen_store(layout)
                        arch2 = ResultArchivalService(
                            runs=runs, generator=generator, store=store2,
                            ledger_sink=(ledger.append if with_sink else None),
                            stage_results=repo,
                        )
                        ledger2_len = len(ledger)
                        try:
                            res2 = self._invoke_entry(
                                entry_name,
                                stage,
                                runs=runs,
                                store=store2,
                                repo=repo,
                                recorder=recorder,
                                generator=generator,
                                arch=arch2,
                            )
                        except PublishIntentConflictError as error2:
                            if with_sink:
                                self.assertTrue(len(ledger) > ledger2_len, label)
                                self.assertEqual(len(ledger) - ledger2_len, len(error2.ledger_entries), label)
                        else:
                            out2_entries = self._assert_non_success_return(entry_name, res2)
                            if with_sink:
                                self.assertEqual(len(ledger) - ledger2_len, len(out2_entries), label)
                        self.assertEqual(calls, [], f"{label}: 二次调用禁止生成产物")
                        self.assertEqual(
                            _raw_status(layout.resume_store_path, sid), status_before, label
                        )
                        self.assertEqual(manifest_path.read_bytes(), manifest_bytes_before, label)
                        self.assertEqual(
                            self._business_dir_files(layout.run_directory),
                            all_run_files_before,
                            label,
                        )
                        _assert_intent_identity_columns_unchanged(
                            self, intent_rows_before, _intent_rows_dicts(layout.resume_store_path, sid)
                        )
                        self.assertEqual(
                            _sibling_snapshot(root, runs, RUN_ID, sib_stage, sib_sid),
                            sib_snap_before,
                            label,
                        )
                        rows2 = store2.read_publish_intents(sid)
                        unres2 = [r for r in rows2 if r["status"] == "unresolved"]
                        self.assertTrue(unres2)
                        self.assertTrue(all(r["reason"] == first_reason for r in unres2), label)

    def test_publish_resume_stage_delivery_archival_none_w7_direct_and_reentry(self):
        """阻断1：archival_service=None 下真实 PENDING_PUBLISH + manifest CSV pending（W7）直接拦截。"""
        for flavor in ("pp_csv_pending", "pp_fixed_metadata_conflict", "pp_no_intent_identity_conflict"):
            for with_sink in (True, False):
                with self.subTest(flavor=flavor, with_sink=with_sink):
                    root, store, repo, runs, recorder, layout, generator = self._new_container(
                        f"none_{flavor}_{int(with_sink)}"
                    )
                    stage = STAGE_AMPLIFIER
                    sid = _seed_golden_stage(store, root, stage)
                    if flavor in ("pp_csv_pending", "pp_fixed_metadata_conflict"):
                        publish_formal_result(
                            store, repo, recorder, stage, sid, None, advance_delivery_status=False
                        )
                    if flavor == "pp_csv_pending":
                        runs.mutate_manifest(
                            RUN_ID,
                            lambda m: m.with_artifact(
                                ArtifactRecord(
                                    kind=ArtifactKind.CSV,
                                    status=ArtifactStatus.PENDING,
                                    source_result=AMPLIFIER_RESULT_PATH,
                                )
                            ),
                            operation="seed-csv-pending",
                        )
                    elif flavor == "pp_fixed_metadata_conflict":
                        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                            raw.execute(
                                "UPDATE publish_intents SET created_at='2026-01-01T00:00:00Z' WHERE stage_task_id=?",
                                (sid,),
                            )
                    else:
                        publish_formal_result(
                            store, repo, recorder, stage, sid, None, advance_delivery_status=False
                        )
                        with closing(sqlite3.connect(str(layout.resume_store_path), isolation_level=None)) as raw:
                            raw.execute("DELETE FROM publish_intents WHERE stage_task_id=?", (sid,))
                        ptr_path = layout.run_directory / AMPLIFIER_RESULT_PATH
                        doc = json.loads(ptr_path.read_text(encoding="utf-8"))
                        doc["sha256"] = "0" * 64
                        ptr_path.write_text(json.dumps(doc), encoding="utf-8")
                        runs.register_file(RUN_ID, AMPLIFIER_RESULT_PATH, stage=stage)

                    status_before = _raw_status(layout.resume_store_path, sid)
                    self.assertEqual(status_before, TaskDeliveryStatus.PENDING_PUBLISH.value)
                    manifest_bytes_before = layout.manifest_path.read_bytes()
                    formal_before = _formal_stage_files(root, stage)
                    db_files_before = {
                        p.name: p.read_bytes()
                        for p in Path(str(layout.resume_store_path)).parent.glob(f"{Path(layout.resume_store_path).name}*")
                    }

                    ledger: list[dict] = []
                    for attempt in (1, 2):
                        sink = ledger.append if with_sink else None
                        with self.assertRaises(PublishIntentConflictError) as caught:
                            publish_resume_stage_delivery(
                                store=store,
                                runs=runs,
                                stage_results=repo,
                                stage_recorder=recorder,
                                archival_service=None,
                                stage=stage,
                                stage_task_id=sid,
                                ledger_sink=sink,
                            )
                        self.assertTrue(str(caught.exception.reason_code).strip())
                        entries = getattr(caught.exception, "ledger_entries", ())
                        self.assertTrue(entries, "archival_service=None 拒绝时异常必须携带非空 ledger_entries")
                        if with_sink:
                            self.assertTrue(ledger)
                        self.assertEqual(
                            _raw_status(layout.resume_store_path, sid), status_before
                        )
                        self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes_before)
                        self.assertEqual(_formal_stage_files(root, stage), formal_before)
                        self.assertEqual(
                            store.read_summary(sid).delivery_status,
                            TaskDeliveryStatus.PENDING_PUBLISH,
                        )
                        rows = store.read_publish_intents(sid)
                        if flavor == "pp_no_intent_identity_conflict" and attempt == 1:
                            self.assertTrue(any(r["status"] == "unresolved" for r in rows), "W7 首次拦截须落 unresolved")
                        if rows:
                            unres = [r["reason"] for r in rows if r["status"] == "unresolved"]
                            self.assertTrue(unres and all(unres), rows)
                    # 兄弟阶段完全未触碰

    def test_normal_w1_w5_and_clean_none_compatibility_paths_still_work(self):
        # (a) archival_service=None 干净首次兼容路径：停在 PENDING_PUBLISH、intent registered、返回非 None ref/plan。
        root, store, repo, runs, recorder, layout, generator = self._new_container("clean_none_ok")
        sid = _seed_golden_stage(store, root, STAGE_AMPLIFIER)
        ref, plan, arch_out = publish_resume_stage_delivery(
            store=store, runs=runs, stage_results=repo, stage_recorder=recorder,
            archival_service=None, stage=STAGE_AMPLIFIER, stage_task_id=sid,
        )
        self.assertIsNotNone(ref)
        self.assertIsNotNone(plan)
        self.assertIsNone(arch_out)
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertEqual(store.read_publish_intents(sid)[0]["status"], "registered")
        # 兼容路径下再次进入（W1：manifest result 已登记 + PENDING_PUBLISH，无产物）仍允许幂等补齐
        ref2, plan2, arch_out2 = publish_resume_stage_delivery(
            store=store, runs=runs, stage_results=repo, stage_recorder=recorder,
            archival_service=None, stage=STAGE_AMPLIFIER, stage_task_id=sid,
        )
        self.assertEqual(ref.measurement_id, ref2.measurement_id)
        self.assertIsNone(arch_out2)
        self.assertFalse(any(r["status"] == "unresolved" for r in store.read_publish_intents(sid)))

        # DELIVERY_FAILED 下无 failed 事实仍是 W7：经 archive 默认 retry_failed=False 应被阻断落 unresolved。
        r2d, s2d, repo2d, runs2d, rec2d, lay2d, gen2d = self._new_container("df_no_failed_default_archive")
        sid2d = _seed_golden_stage(s2d, r2d, STAGE_AMPLIFIER)
        publish_formal_result(s2d, repo2d, rec2d, STAGE_AMPLIFIER, sid2d, None, advance_delivery_status=False)
        self._set_raw_status(lay2d.resume_store_path, sid2d, "DELIVERY_FAILED")
        arch2d = ResultArchivalService(runs=runs2d, generator=gen2d, store=s2d)
        out2d = arch2d.archive(ArchivalRequest(RUN_ID, STAGE_AMPLIFIER))  # retry_failed 默认 False
        self.assertNotEqual(out2d.archive_status, ArchivalStatus.COMPLETED)
        self.assertEqual(s2d.read_summary(sid2d).delivery_status, TaskDeliveryStatus.DELIVERY_FAILED)
        self.assertTrue(any(r["status"] == "unresolved" for r in s2d.read_publish_intents(sid2d)))

        # 对照：正常 W2（DELIVERY_FAILED + 记录齐全 CSV failed / REPORT pending）分类器判 W2，
        # archive(retry_failed=True) 显式 retry 正常修复成功且不落 unresolved。
        r1, s1, repo1, runs1, rec1, lay1, gen1 = self._new_container("normal_w2_retry")
        sid1 = _seed_golden_stage(s1, r1, STAGE_AMPLIFIER)
        publish_formal_result(s1, repo1, rec1, STAGE_AMPLIFIER, sid1, None, advance_delivery_status=False)
        self._set_raw_status(lay1.resume_store_path, sid1, "PENDING_DELIVERY")
        runs1.mutate_manifest(
            RUN_ID,
            lambda m: m.with_artifact(
                ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.FAILED, source_result=AMPLIFIER_RESULT_PATH, error="x")
            ).with_artifact(
                ArtifactRecord(kind=ArtifactKind.REPORT, status=ArtifactStatus.PENDING, source_result=AMPLIFIER_RESULT_PATH)
            ),
            operation="w2-failed",
        )
        self._set_raw_status(lay1.resume_store_path, sid1, "DELIVERY_FAILED")
        intents_w2 = s1.read_publish_intents(sid1)
        chosen_w2 = next((r for r in intents_w2 if r["status"] in ("pending", "registered")), None)
        facts_w2 = formal_publish_intent._collect_reconciliation_facts(
            s1, repo1, rec1, formal_publish_intent.coerce_measurement_stage(STAGE_AMPLIFIER), sid1, chosen_w2
        )
        self.assertEqual(formal_publish_intent.classify_reconciliation_window(facts_w2).window, "W2")
        arch1 = ResultArchivalService(runs=runs1, generator=gen1, store=s1)
        out1 = arch1.archive(ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), retry_failed=True)
        self.assertEqual(out1.archive_status, ArchivalStatus.COMPLETED, out1)
        self.assertEqual(s1.read_summary(sid1).delivery_status, TaskDeliveryStatus.DELIVERED)
        self.assertFalse(any(r["status"] == "unresolved" for r in s1.read_publish_intents(sid1)))

        # W3：PENDING_DELIVERY 两记录全 completed 但 CSV 文件缺失 → 分类器判 W3，repair_artifacts 修复回 DELIVERED。
        r3, s3, repo3, runs3, rec3, lay3, gen3 = self._new_container("normal_w3_repair")
        sid3 = _seed_golden_stage(s3, r3, STAGE_AMPLIFIER)
        publish_formal_result(s3, repo3, rec3, STAGE_AMPLIFIER, sid3, None, advance_delivery_status=False)
        self._set_raw_status(lay3.resume_store_path, sid3, "PENDING_DELIVERY")
        bare3 = ResultArchivalService(runs=runs3, generator=gen3)
        bare3.archive(ArchivalRequest(RUN_ID, STAGE_AMPLIFIER))
        m3 = runs3.load_manifest(RUN_ID)
        csv3 = m3.find_artifact(ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH)
        (lay3.run_directory / csv3.path).unlink()
        facts_w3 = formal_publish_intent._collect_reconciliation_facts(
            s3, repo3, rec3, formal_publish_intent.coerce_measurement_stage(STAGE_AMPLIFIER), sid3, s3.read_publish_intents(sid3)[0]
        )
        self.assertEqual(formal_publish_intent.classify_reconciliation_window(facts_w3).window, "W3")
        arch3 = ResultArchivalService(runs=runs3, generator=gen3, store=s3)
        rep3 = arch3.repair_artifacts(RUN_ID, retry_failed=True)
        self.assertFalse(rep3.has_failures, rep3.failures)
        self.assertEqual(s3.read_summary(sid3).delivery_status, TaskDeliveryStatus.DELIVERED)
        self.assertFalse(any(r["status"] == "unresolved" for r in s3.read_publish_intents(sid3)))

        # W5：DELIVERED 先经 S1.1 explicit_repair 合法进入 REPAIRING 再删 CSV → 分类器判 W5，repair_artifacts 修复回 DELIVERED。
        manifest = runs1.load_manifest(RUN_ID)
        csv_rec = manifest.find_artifact(ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH)
        moved_w5 = s1.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid1,
                expected_current=TaskDeliveryStatus.DELIVERED,
                target=TaskDeliveryStatus.REPAIRING,
                facts=DeliveryFacts(
                    formal_result_registered=True,
                    completed_artifact_issue=True,
                    explicit_repair=True,
                ),
                delivery_reason="explicit-repair-w5",
            )
        )
        self.assertTrue(moved_w5.allowed, moved_w5)
        (lay1.run_directory / csv_rec.path).unlink()
        facts_w5 = formal_publish_intent._collect_reconciliation_facts(
            s1, repo1, rec1, formal_publish_intent.coerce_measurement_stage(STAGE_AMPLIFIER), sid1, s1.read_publish_intents(sid1)[0]
        )
        self.assertEqual(formal_publish_intent.classify_reconciliation_window(facts_w5).window, "W5")
        rep = arch1.repair_artifacts(RUN_ID, retry_failed=True)
        self.assertFalse(rep.has_failures, rep.failures)
        self.assertEqual(s1.read_summary(sid1).delivery_status, TaskDeliveryStatus.DELIVERED)
        self.assertFalse(any(r["status"] == "unresolved" for r in s1.read_publish_intents(sid1)))

        # (c) 修正原矛盾断言：PENDING_DELIVERY + 仅单条 CSV pending（缺 REPORT 记录）经 S4.1 分类器判 **W7**。
        # 直接调用 repair_artifacts / publish_and_archive / publish_resume_stage_delivery（不先 reconcile）均须阻断，
        # 保持 PENDING_DELIVERY、manifest 字节不变、CSV 文件不生成、intent 落 unresolved。
        for entry_kind in ("repair_artifacts", "publish_and_archive", "publish_resume_stage_delivery"):
            r2, s2, repo2, runs2, rec2, lay2, gen2 = self._new_container(f"w7_half_pending_{entry_kind}"[:60])
            sid2 = _seed_golden_stage(s2, r2, STAGE_AMPLIFIER)
            publish_formal_result(s2, repo2, rec2, STAGE_AMPLIFIER, sid2, None, advance_delivery_status=False)
            self._set_raw_status(lay2.resume_store_path, sid2, "PENDING_DELIVERY")
            runs2.mutate_manifest(
                RUN_ID,
                lambda m: m.with_artifact(
                    ArtifactRecord(kind=ArtifactKind.CSV, status=ArtifactStatus.PENDING, source_result=AMPLIFIER_RESULT_PATH)
                ),
                operation="half-pending",
            )
            facts_hp = formal_publish_intent._collect_reconciliation_facts(
                s2, repo2, rec2, formal_publish_intent.coerce_measurement_stage(STAGE_AMPLIFIER), sid2, s2.read_publish_intents(sid2)[0]
            )
            self.assertEqual(formal_publish_intent.classify_reconciliation_window(facts_hp).window, "W7")
            manifest_bytes_before = lay2.manifest_path.read_bytes()
            arch2 = ResultArchivalService(runs=runs2, generator=gen2, store=s2)
            if entry_kind == "repair_artifacts":
                out_hp = arch2.repair_artifacts(RUN_ID, retry_failed=True)
                self.assertTrue(out_hp.has_failures)
            elif entry_kind == "publish_and_archive":
                svc_hp = _make_service(runs2, repo2, rec2, s2, gen2, archival=arch2)
                out_hp = svc_hp.publish_and_archive(sid2, retry_failed=True)
                self.assertFalse(out_hp.success)
            else:
                with self.assertRaises(PublishIntentConflictError):
                    publish_resume_stage_delivery(
                        store=s2, runs=runs2, stage_results=repo2, stage_recorder=rec2,
                        archival_service=arch2, stage=STAGE_AMPLIFIER, stage_task_id=sid2,
                    )
            self.assertEqual(s2.read_summary(sid2).delivery_status, TaskDeliveryStatus.PENDING_DELIVERY)
            self.assertEqual(lay2.manifest_path.read_bytes(), manifest_bytes_before)
            self.assertFalse((lay2.run_directory / "artifacts" / "amplifier.csv").exists(), "W7 阻断不得补生成 CSV")
            self.assertTrue(any(r["status"] == "unresolved" for r in s2.read_publish_intents(sid2)))
            # 重复调用仍非成功且不改变 reason。
            reason_once = [r["reason"] for r in s2.read_publish_intents(sid2) if r["status"] == "unresolved"][0]
            arch2b = ResultArchivalService(runs=runs2, generator=gen2, store=_reopen_store(lay2))
            rep2b = arch2b.repair_artifacts(RUN_ID, retry_failed=True)
            self.assertTrue(rep2b.has_failures)
            self.assertEqual(
                [r["reason"] for r in arch2b._store_for_run(RUN_ID).read_publish_intents(sid2) if r["status"] == "unresolved"][0],
                reason_once,
            )


class W2DeliveryFailedContractTests(StageScopedS42TestCase):
    """阻断 2 契约：正常 W2 DELIVERY_FAILED 非 retry 路径返回 PARTIAL ArchivalOutcome 而不抛冲突。

    覆盖 ``cable_loss`` / ``driver_mapping`` / ``amplifier`` 三类型：
    1) 预置 W2（DELIVERY_FAILED + manifest failed 产物）首次调用与重复调用装配态
       ``publish_resume_stage_delivery``；
    2) 首次真实交付失败后第二次直接调用（不自动 retry、不隐式重生成）；
    3) ``retry_failed`` 仅经明确 retry API 生效并可修复回 ``DELIVERED``。
    """

    STAGES = (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER)

    def _legal_advance(self, store, sid: str, target: TaskDeliveryStatus):
        chain = {
            (TaskDeliveryStatus.PENDING_PUBLISH, TaskDeliveryStatus.PENDING_DELIVERY): [
                (TaskDeliveryStatus.PENDING_PUBLISH, TaskDeliveryStatus.PENDING_DELIVERY,
                 DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True)),
            ],
            (TaskDeliveryStatus.PENDING_DELIVERY, TaskDeliveryStatus.DELIVERY_FAILED): [
                (TaskDeliveryStatus.PENDING_DELIVERY, TaskDeliveryStatus.DELIVERY_FAILED,
                 DeliveryFacts(
                     manifest_failed_artifact=True,
                     delivery_failure=True,
                     delivery_reason="manifest_failed_artifact",
                 )),
            ],
        }[(store.read_summary(sid).delivery_status, target)]
        for frm, to, facts in chain:
            dec = store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=sid, expected_current=frm, target=to, facts=facts
                )
            )
            self.assertTrue(dec.allowed, (frm, to, dec))

    def _seed_preset_w2(self, name: str, stage: str):
        root, store, repo, runs, recorder, layout, generator = self._new_container(name)
        sid = _seed_golden_stage(store, root, stage)
        publish_formal_result(
            store, repo, recorder, stage, sid, None, advance_delivery_status=False
        )
        self._legal_advance(store, sid, TaskDeliveryStatus.PENDING_DELIVERY)

        from infrastructure.persistence.artifact_generator import CsvArtifactGenerator
        bare_arch = ResultArchivalService(runs=runs, generator=generator)
        with patch.object(
            CsvArtifactGenerator,
            "generate",
            side_effect=ArtifactGenerationError("预置CSV生成失败"),
        ):
            seeded = bare_arch.archive(ArchivalRequest(RUN_ID, stage))
        self.assertIs(seeded.csv.status, ArtifactStatus.FAILED)
        self.assertIs(seeded.report.status, ArtifactStatus.COMPLETED)
        self._legal_advance(store, sid, TaskDeliveryStatus.DELIVERY_FAILED)
        self._assert_is_w2(store, repo, recorder, stage, sid)
        return root, store, repo, runs, recorder, layout, generator, sid

    def _assert_is_w2(self, store, repo, recorder, stage: str, sid: str):
        self.assertEqual(
            store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERY_FAILED
        )
        intents = store.read_publish_intents(sid)
        self.assertTrue(intents and all(r["status"] == "registered" for r in intents), intents)
        chosen = next((r for r in intents if r["status"] in ("pending", "registered")), None)
        facts = formal_publish_intent._collect_reconciliation_facts(
            store, repo, recorder, formal_publish_intent.coerce_measurement_stage(stage), sid, chosen
        )
        decision = formal_publish_intent.classify_reconciliation_window(facts)
        self.assertEqual(decision.window, "W2", decision)
        self.assertEqual(decision.action, "keep_status", decision)

    def _assert_w2_arch_outcome(self, stage: str, expected_reason: str | None = None):
        def _check(ref, plan, arch_out):
            self.assertIsNotNone(ref)
            self.assertTrue(getattr(ref, "measurement_id", None))
            self.assertIsNotNone(plan)
            self.assertIsNotNone(arch_out)
            self.assertIs(arch_out.archive_status, ArchivalStatus.PARTIAL)
            self.assertIs(arch_out.csv.status, ArtifactStatus.FAILED)
            self.assertTrue(str(arch_out.csv.reason or "").strip(), arch_out.csv)
            self.assertIs(arch_out.report.status, ArtifactStatus.COMPLETED)
            if expected_reason is not None:
                self.assertEqual(arch_out.csv.reason, expected_reason)
        return _check

    def _snap_target_files(self, layout):
        return {
            p.name: p.read_bytes()
            for p in sorted((layout.run_directory / "artifacts").iterdir())
            if p.is_file()
        } if (layout.run_directory / "artifacts").is_dir() else {}

    def test_preset_w2_first_and_repeated_delivery_call_returns_partial_without_conflict(self):
        for stage in self.STAGES:
            for use_archival_store_binding in (True, False):
                with self.subTest(stage=stage, store_bound=use_archival_store_binding):
                    root, store, repo, runs, recorder, layout, generator, sid = self._seed_preset_w2(
                        f"preset_{stage}_{int(use_archival_store_binding)}", stage
                    )
                    arch = ResultArchivalService(
                        runs=runs,
                        generator=generator,
                        store=store if use_archival_store_binding else None,
                        stage_results=repo,
                        stage_recorder=recorder,
                    )
                    ledger: list[dict] = []
                    manifest_bytes0 = layout.manifest_path.read_bytes()
                    files0 = self._snap_target_files(layout)
                    intents0 = store.read_publish_intents(sid)
                    reason0 = runs.load_manifest(RUN_ID).find_artifact(
                        ArtifactKind.CSV, source_result=runs.load_manifest(RUN_ID).stage(stage).result
                    ).error

                    from infrastructure.persistence.artifact_generator import CsvArtifactGenerator
                    check = self._assert_w2_arch_outcome(stage, reason0)
                    csv_calls = []
                    real_csv_gen = CsvArtifactGenerator.generate

                    def spy_csv_gen(self_g, req, _c=csv_calls, _r=real_csv_gen):
                        _c.append(req)
                        return _r(self_g, req)

                    with patch.object(CsvArtifactGenerator, "generate", spy_csv_gen):
                        for attempt in (1, 2):
                            ref, plan, arch_out = publish_resume_stage_delivery(
                                store=store,
                                runs=runs,
                                stage_results=repo,
                                stage_recorder=recorder,
                                archival_service=arch,
                                stage=stage,
                                stage_task_id=sid,
                                ledger_sink=ledger.append,
                            )
                            check(ref, plan, arch_out)
                            self.assertEqual(
                                store.read_summary(sid).delivery_status,
                                TaskDeliveryStatus.DELIVERY_FAILED,
                            )
                            self._assert_is_w2(store, repo, recorder, stage, sid)
                        self.assertEqual(csv_calls, [], "非 retry 的 W2 不得隐式重试 CSV 生成")

                    self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes0)
                    self.assertEqual(self._snap_target_files(layout), files0)
                    intents_after = store.read_publish_intents(sid)
                    self.assertEqual(len(intents_after), len(intents0))
                    for b_row, a_row in zip(intents0, intents_after):
                        for col in b_row:
                            if col == "updated_at":
                                continue
                            self.assertEqual(
                                a_row[col], b_row[col], f"W2 非 retry 不得改动 intent 字段 {col}"
                            )

                    # StageFormalPublishService 自身非 retry 调用同样不抛错、不落 unresolved。
                    svc = _make_service(runs, repo, recorder, store, generator, archival=arch)
                    out_svc = svc.publish_and_archive(sid, retry_failed=False)
                    self.assertFalse(out_svc.success)
                    self.assertEqual(out_svc.window, "W2")
                    self.assertEqual(out_svc.delivery_status, TaskDeliveryStatus.DELIVERY_FAILED.value)
                    self.assertEqual(out_svc.reason_code, "manifest_failed_artifact")
                    self._assert_is_w2(store, repo, recorder, stage, sid)

                    # 显式 retry API（repair_artifacts retry_failed=True）可正常重试至 DELIVERED。
                    arch_retry = _make_archival(runs, generator, store)
                    rep = arch_retry.repair_artifacts(RUN_ID, retry_failed=True)
                    self.assertFalse(rep.has_failures, rep.failures)
                    self.assertIn(ArtifactKind.CSV, rep.repaired)
                    self.assertEqual(
                        store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED
                    )
                    self.assertFalse(any(r["status"] == "unresolved" for r in store.read_publish_intents(sid)))

    def test_first_delivery_failure_then_second_direct_call_returns_partial_without_conflict(self):
        from infrastructure.persistence.artifact_generator import CsvArtifactGenerator

        for stage in self.STAGES:
            with self.subTest(stage=stage):
                root, store, repo, runs, recorder, layout, generator = self._new_container(
                    f"fail_then_direct_{stage}"
                )
                sid = _seed_golden_stage(store, root, stage)
                arch = ResultArchivalService(
                    runs=runs, generator=generator, store=store, stage_results=repo
                )
                with patch.object(
                    CsvArtifactGenerator,
                    "generate",
                    side_effect=ArtifactGenerationError("首次交付CSV生成失败"),
                ):
                    ref1, plan1, arch_out1 = publish_resume_stage_delivery(
                        store=store,
                        runs=runs,
                        stage_results=repo,
                        stage_recorder=recorder,
                        archival_service=arch,
                        stage=stage,
                        stage_task_id=sid,
                    )
                self._assert_w2_arch_outcome(stage, "首次交付CSV生成失败")(ref1, plan1, arch_out1)
                self._assert_is_w2(store, repo, recorder, stage, sid)

                # 第二次直接调用：移除故障注入，但不得隐式重试，仍返回含首次 failed reason 的 PARTIAL。
                manifest_bytes1 = layout.manifest_path.read_bytes()
                files1 = self._snap_target_files(layout)
                csv_calls2 = []
                real_csv_gen2 = CsvArtifactGenerator.generate

                def spy_csv_gen2(self_g, req, _c=csv_calls2, _r=real_csv_gen2):
                    _c.append(req)
                    return _r(self_g, req)

                with patch.object(CsvArtifactGenerator, "generate", spy_csv_gen2):
                    ref2, plan2, arch_out2 = publish_resume_stage_delivery(
                        store=store,
                        runs=runs,
                        stage_results=repo,
                        stage_recorder=recorder,
                        archival_service=arch,
                        stage=stage,
                        stage_task_id=sid,
                    )
                    self.assertEqual(csv_calls2, [], "失败后第二次直接调用不得隐式重试")
                self._assert_w2_arch_outcome(stage, "首次交付CSV生成失败")(ref2, plan2, arch_out2)
                self.assertEqual(ref1.measurement_id, ref2.measurement_id)
                self._assert_is_w2(store, repo, recorder, stage, sid)
                self.assertEqual(layout.manifest_path.read_bytes(), manifest_bytes1)
                self.assertEqual(self._snap_target_files(layout), files1)

                # 显式 S4.2 retry API（publish_and_archive retry_failed=True）可重试成功。
                svc = _make_service(runs, repo, recorder, store, generator, archival=arch)
                out_retry = svc.publish_and_archive(sid, retry_failed=True)
                self.assertTrue(out_retry.success, out_retry.reason)
                self.assertEqual(
                    store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED
                )
                self.assertFalse(any(r["status"] == "unresolved" for r in store.read_publish_intents(sid)))


def archived_artifact_files(layout) -> dict[str, bytes]:
    directory = layout.run_directory / "artifacts"
    if not directory.is_dir():
        return {}
    return {
        p.relative_to(layout.run_directory).as_posix(): p.read_bytes()
        for p in sorted(directory.rglob("*")) if p.is_file()
    }
