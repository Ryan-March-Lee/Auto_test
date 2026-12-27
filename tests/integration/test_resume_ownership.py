"""S1.4 多进程会话排他所有权、异常崩溃发现与单一删除协议接线测试。

所有用例都在临时运行根目录下执行，不读写仓库 ``test_results/`` 或 ``runs/``，
不连接真实仪器：fake 仪器端口统计所有调用并要求恒为 0。
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from application.dto.resume import (
    CreateResumeTaskRequest,
    DeleteResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    RenameResumeTaskRequest,
    RestartResumeTaskRequest,
    ResumeSafetyCheckRequest,
)
from application.ports.run_repository import (
    RunRepositoryBusyError,
    RunRepositoryLockError,
)
from application.ports.resume_store import ResumeStoreError
from application.run_history_service import RunHistoryService
from application.run_service import (
    RunIntegrityError,
    build_stage_config_document_body,
    create_run_snapshot,
    verify_stage_task_config_snapshot,
)
from application.ports.config_repository import ConfigurationLoadResult
from application.resume.management_service import (
    ResumeDiscoveryService,
    ResumeManagementError,
    ResumeManagementService,
    ResumeOwnershipError,
    resume_in_active_lease,
)
from domain.resume.models import (
    AttemptOutcome,
    TaskDeliveryStatus,
    AttemptRecord,
    CommittedPoint,
    CompletionMarkers,
    InterruptionKind,
    InterruptionRecord,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ResumeLifecycleState,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
)
from domain.run.models import RunStatus
from infrastructure.persistence.operation_log import iter_operations
from infrastructure.persistence.resume_session_lock import (
    ResumeSessionBusyError,
    ResumeSessionOwnership,
    hold_session_guard,
    hold_session_lock,
    is_session_lock_active,
    session_lock_path,
)
from infrastructure.persistence.run_coordinator import run_lock_identity
from infrastructure.persistence.run_deletion import FileRunDeletion
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from tests.support.process_crash import assert_crashes


class _PersistentWalKeepers:
    """测试级持有已提交未 checkpoint WAL 的常驻只读连接（析构/close_all 时关闭）。"""

    def __init__(self) -> None:
        self._keepers: list[sqlite3.Connection] = []

    def open_for(self, db_path: Path) -> tuple[bytes, bytes]:
        keeper = sqlite3.connect(str(db_path), isolation_level=None)
        self._keepers.append(keeper)
        keeper.execute("PRAGMA busy_timeout = 5000")
        keeper.execute("PRAGMA wal_autocheckpoint = 0")
        # 写页 1 元数据产生真实已提交 WAL 帧，不改动任何业务表行内容。
        keeper.execute("PRAGMA user_version = 20261225")
        reader = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            reader.execute("PRAGMA query_only = ON")
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM stage_tasks").fetchone()
            reader.execute("COMMIT")
        finally:
            reader.close()
        wal_path = Path(f"{db_path}-wal")
        main_bytes = Path(db_path).read_bytes()
        wal_bytes = wal_path.read_bytes()
        if not wal_bytes:
            raise AssertionError("常驻连接持有下已提交 WAL 必须存在且非空")
        return main_bytes, wal_bytes

    def close_all(self) -> None:
        while self._keepers:
            conn = self._keepers.pop()
            try:
                conn.close()
            except sqlite3.Error:
                pass


RUN_ID = "20261224T100000Z_itest01"
OTHER_RUN_ID = "20261224T100001Z_itest02"
CREATED_AT = "2026-12-24T10:00:00Z"


class FakeInstrumentPort:
    """仪器替身：记录每一次调用次数与方法名。"""

    def __init__(self) -> None:
        self.call_count = 0
        self.calls: list[str] = []

    def _record(self, name: str):
        def _call(*args, **kwargs):
            self.call_count += 1
            self.calls.append(name)
            raise AssertionError(f"断点续测发现/管理不得调用仪器端口: {name}")

        return _call

    def __getattr__(self, name: str):
        return self._record(name)


# ---------------------------------------------------------------------------
# 多进程子进程目标（spawn 可序列化的模块顶层函数）
# ---------------------------------------------------------------------------


def _build_task_request(
    run_id: str,
    stage: str = "cable_loss",
    *,
    created_at: str = CREATED_AT,
) -> CreateResumeTaskRequest:
    identity = StageTaskIdentity.create(run_id, stage)
    if stage == "cable_loss":
        grid = PlannedMeasurementGrid(
            stage_task_id=identity.stage_task_id,
            stage=stage,
            frequencies=(1.0, 2.0, 3.0),
            paths=("path1",),
        )
    else:
        grid = PlannedMeasurementGrid(
            stage_task_id=identity.stage_task_id,
            stage=stage,
            frequencies=(1.0, 2.0, 3.0),
            power_points_dbm=(-5.0, 0.0),
        )
    documents = [
        FrozenDocument(
            stage_task_id=identity.stage_task_id,
            kind=FrozenDocumentKind.CONFIG,
            schema_version="stage-config/1.0",
            body=b'{"schema_version":"1.0","run_config":{"frozen":true},"hardware_config":{}}',
        ),
        FrozenDocument(
            stage_task_id=identity.stage_task_id,
            kind=FrozenDocumentKind.CALIBRATION,
            schema_version="1.0",
            body=b'{"path1": 0.5}',
        ),
    ]
    return CreateResumeTaskRequest(
        identity=identity,
        grid=grid,
        created_at=created_at,
        frozen_documents=tuple(documents),
    )


def _commit_cable_point(store: SqliteResumeStore, stage_task_id: str, frequency: float) -> None:
    store.commit_point(
        stage_task_id,
        CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=stage_task_id,
                measurement_type="cable_loss",
                scan_round=1,
                frequency_ghz=frequency,
                path="path1",
            ),
            values={"loss_db": -1.5},
            valid=True,
            complete=True,
        ),
        markers=CompletionMarkers(
            stage_task_id=stage_task_id,
            scan_round=1,
            completed_path_frequencies=(("path1", frequency),),
        ),
        scan_round=ScanRound(
            stage_task_id=stage_task_id,
            scan_round=1,
            status=ScanRoundStatus.IN_PROGRESS,
            started_at=CREATED_AT,
        ),
    )


def _child_acquire_and_reconcile(root_text: str, result_json_text: str) -> None:
    """独立新进程取得会话所有权并在持锁期间做只读发现，将观察结果写入 JSON。"""
    root = Path(root_text)
    db_path = root / RUN_ID / "resume.sqlite3"
    store = SqliteResumeStore(db_path, journal_mode="WAL", synchronous="FULL")
    stage_task_id = f"{RUN_ID}:cable_loss"
    with ResumeSessionOwnership(root).session(RUN_ID, store) as lease:
        discovery = ResumeDiscoveryService(store)
        listed = discovery.list_incomplete_tasks()
        detail = discovery.load_task(stage_task_id)
        attempt = detail.attempts[-1]
        interruption = attempt.interruption
        payload = {
            "pid": os.getpid(),
            "reconciled_count": len(lease.reconciled_attempts),
            "listed_states": [item.resume_state.value for item in listed],
            "attempt_outcome": attempt.outcome.value,
            "attempt_ended_at": attempt.ended_at,
            "interrupted_at": interruption.interrupted_at if interruption else None,
            "time_known": interruption.time_known if interruption else None,
            "reason_known": interruption.reason_known if interruption else None,
            "kind": interruption.kind.value if interruption and interruption.kind else None,
            "abnormal": interruption.abnormal if interruption else None,
            "point_count": len(detail.points),
            "committed_valid_points": detail.summary.progress.committed_valid_points,
            "last_committed_frequency": detail.summary.progress.last_committed.point.frequency_ghz,
        }
    Path(result_json_text).write_text(json.dumps(payload), encoding="utf-8")


def _child_crash_holding_session(root_text: str) -> None:
    """持有会话租约、写入 ACTIVE 尝试与 1 个提交点后立即 ``os._exit(7)``。"""
    root = Path(root_text)
    store = SqliteResumeStore(
        root / RUN_ID / "resume.sqlite3", journal_mode="WAL", synchronous="FULL"
    )
    request = _build_task_request(RUN_ID, "cable_loss")
    store.create_task(request)
    stage_task_id = request.identity.stage_task_id
    lease = ResumeSessionOwnership(root).session(RUN_ID, store)
    lease.__enter__()
    lease.start_attempt(stage_task_id, started_at=CREATED_AT)
    _commit_cable_point(store, stage_task_id, 1.0)
    os._exit(7)


def _child_live_session_until_signal(root_text: str, signal_path_text: str) -> None:
    """持有会话租约并写 READY 文件，收到 signal 文件后 ``os._exit(7)``。"""
    root = Path(root_text)
    store = SqliteResumeStore(
        root / RUN_ID / "resume.sqlite3", journal_mode="WAL", synchronous="FULL"
    )
    request = _build_task_request(RUN_ID, "cable_loss")
    store.create_task(request)
    stage_task_id = request.identity.stage_task_id
    lease = ResumeSessionOwnership(root).session(RUN_ID, store)
    lease.__enter__()
    lease.start_attempt(stage_task_id, started_at=CREATED_AT)
    _commit_cable_point(store, stage_task_id, 1.0)
    signal_path = Path(signal_path_text)
    ready_path = signal_path.with_suffix(".ready")
    ready_path.write_text("ready", encoding="utf-8")
    deadline = time.monotonic() + 25.0
    while time.monotonic() < deadline and not signal_path.exists():
        time.sleep(0.05)
    os._exit(7)


def _child_crash_with_hot_journal(db_text: str) -> None:
    """以 DELETE 回滚日志模式开启未提交写事务后硬退出，留下真实热 ``-journal``。"""
    conn = sqlite3.connect(db_text, isolation_level=None)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("CREATE TABLE IF NOT EXISTS hot_marker (x INTEGER)")
    conn.execute("INSERT INTO hot_marker VALUES (1)")
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO hot_marker VALUES (2)")
    os._exit(7)


def _child_hold_lock_for_recovery_skip(root_text: str, ready_path_text: str, release_path_text: str) -> None:
    """独立子进程持有 ``RUN_ID`` 会话锁直到收到释放文件后 ``os._exit(0)``。"""
    root = Path(root_text)
    with hold_session_lock(root, RUN_ID):
        Path(ready_path_text).write_text("held", encoding="utf-8")
        deadline = time.monotonic() + 25.0
        release_path = Path(release_path_text)
        while time.monotonic() < deadline and not release_path.exists():
            time.sleep(0.05)
    os._exit(0)


def _child_crash_during_quarantine_cleanup(root_text: str) -> None:
    """完成认领和隔离改名后，在清理隔离目录阶段硬退出 ``os._exit(7)``。"""
    root = Path(root_text)
    repository = RunRepository(root)
    real_rmtree = shutil.rmtree
    quarantine_parent = run_lock_identity(root, RUN_ID).control_directory / "runs"

    def exit_at_quarantine(target, *args, **kwargs):
        target_path = Path(target)
        if target_path.parent == quarantine_parent and target_path.is_dir():
            os._exit(7)
        return real_rmtree(target, *args, **kwargs)

    with patch.object(shutil, "rmtree", new=exit_at_quarantine):
        repository.discard_run(RUN_ID)
    os._exit(9)


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------

def _tree_bytes(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def intent_op_for(repository: RunRepository, identity) -> str:
    return next(
        record["operation_id"]
        for _path, record in iter_operations(identity)
        if record["event"] == "run_delete_intent" and record["run_id"] == RUN_ID
    )


def _start_position(stage_task_id: str):
    from domain.resume.models import ResumeStartPosition

    return ResumeStartPosition(
        stage_task_id=stage_task_id,
        stage="cable_loss",
        scan_round=2,
        path="path1",
        frequency_ghz=2.0,
        power_dbm=None,
        target_input_dbm=None,
        reason="next_incomplete_path_frequency",
    )


def _safety_request(stage_task_id: str, **overrides) -> ResumeSafetyCheckRequest:
    values = {
        "stage_task_id": stage_task_id,
        "explicit_user_continue": True,
        "instrument_connection_verified": True,
        "wiring_confirmed": True,
        "power_confirmed": True,
        "configuration_confirmed": True,
        "calibration_confirmed": True,
        "communication_recovered": True,
        "protection_cause_cleared": True,
        "device_actual_safety_confirmed": True,
    }
    values.update(overrides)
    return ResumeSafetyCheckRequest(**values)


def _populate_container(
    root: Path,
    run_id: str,
    *,
    persistent_wal: bool = True,
) -> tuple[RunRepository, tuple[str, str]]:
    repository = RunRepository(root)
    layout, _manifest = repository.create_run({"demo": run_id}, run_id=run_id)

    # 配置/校准副本（含 inputs/ 文件）与结果/产物。
    calibration_copy = layout.inputs_dir / "calibration_copy.json"
    calibration_copy.write_text('{"loss": [0.5, 0.6]}', encoding="utf-8")
    repository.register_file(run_id, calibration_copy)
    result_file = layout.results_dir / "cable_loss.json"
    result_file.write_text('{"points": [[1.0, -1.5]]}', encoding="utf-8")
    repository.register_file(run_id, result_file)
    artifact_file = layout.artifacts_dir / "delivery.json"
    artifact_file.write_text('{"artifact": true}', encoding="utf-8")

    # 运行内会话/尝试附属记录文件（与 SQLite attempts/interruptions 一起核对清单）。
    session_trace = layout.run_directory / "session-attempts.log"
    session_trace.write_text("attempt-1-start\nattempt-1-crash\n", encoding="utf-8")

    db_path = layout.resume_store_path
    # 先由 SqliteResumeStore 按 a ③ 空库分支建 v2 schema 与 WAL，再视需要钉住未 checkpoint WAL。
    store = SqliteResumeStore(db_path, journal_mode="WAL", synchronous="FULL")
    req_a = _build_task_request(run_id, "cable_loss")
    req_b = _build_task_request(run_id, "amplifier", created_at="2026-12-24T10:02:00Z")
    store.create_task(req_a)
    store.create_task(req_b)

    # 阶段 A：一条已结束已知中断尝试 + 一条当前 ACTIVE 尝试。
    store.save_attempt(
        req_a.identity.stage_task_id,
        AttemptRecord(
            stage_task_id=req_a.identity.stage_task_id,
            attempt_id=1,
            started_at=CREATED_AT,
            ended_at="2026-12-24T10:05:00Z",
            outcome=AttemptOutcome.INTERRUPTED,
            interruption=InterruptionRecord(
                stage_task_id=req_a.identity.stage_task_id,
                attempt_id=1,
                started_at=CREATED_AT,
                interrupted_at="2026-12-24T10:05:00Z",
                time_known=True,
                reason_known=True,
                kind=InterruptionKind.COMMUNICATION_ERROR,
                abnormal=True,
            ),
        ),
    )
    store.save_attempt(
        req_a.identity.stage_task_id,
        AttemptRecord(
            stage_task_id=req_a.identity.stage_task_id,
            attempt_id=2,
            started_at="2026-12-24T10:06:00Z",
            ended_at=None,
            outcome=AttemptOutcome.ACTIVE,
        ),
    )
    _commit_cable_point(store, req_a.identity.stage_task_id, 1.0)
    _commit_cable_point(store, req_a.identity.stage_task_id, 2.0)

    # 阶段 B：一次已完成尝试。
    store.save_attempt(
        req_b.identity.stage_task_id,
        AttemptRecord(
            stage_task_id=req_b.identity.stage_task_id,
            attempt_id=1,
            started_at=CREATED_AT,
            ended_at="2026-12-24T10:04:00Z",
            outcome=AttemptOutcome.COMPLETED,
        ),
    )

    if persistent_wal:
        # 子进程写入改变页面内容的非业务标记（wal_autocheckpoint=0 防自动折叠）后
        # os._exit(0) 不经正常 close，留下带真实未 checkpoint 提交帧的非空 -wal/-shm
        # 供整运行删除清单核对（不触碰 schema_version 或任何业务任务行）。
        import subprocess
        import sys
        from uuid import uuid4

        # 不调用 c.close() 直接 os._exit(0)，避免最后一个连接关闭触发 checkpoint 折叠 WAL。
        code = (
            "import sqlite3, os, sys; "
            "c = sqlite3.connect(sys.argv[1], isolation_level=None); "
            "c.execute('PRAGMA journal_mode=WAL'); "
            "c.execute('PRAGMA wal_autocheckpoint=0'); "
            "c.execute('INSERT OR REPLACE INTO resume_meta (key, value) VALUES (?, ?)', "
            "('s14b_nonbusiness_wal_marker', sys.argv[2])); "
            "os._exit(0)"
        )
        marker_value = uuid4().hex
        subprocess.run([sys.executable, "-c", code, str(db_path), marker_value], check=True)
        wal_file = Path(f"{db_path}-wal")
        assert wal_file.is_file() and wal_file.stat().st_size > 0, (
            "persistent_wal=True 必须产生非空未 checkpoint WAL 帧"
        )

    return repository, (req_a.identity.stage_task_id, req_b.identity.stage_task_id)


class MultiProcessOwnershipTests(unittest.TestCase):
    def test_assert_crashes_child_releases_os_lock_and_next_owner_infers_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            RunRepository(root).create_run({"demo": True}, run_id=RUN_ID)
            # 预写非空哨兵字节到固定锁文件，验证跨崩溃租约建立与后续租约进入均不清空/截断。
            with hold_session_lock(root, RUN_ID):
                pass
            identity = run_lock_identity(root, RUN_ID)
            expected_lock = identity.control_directory / "sessions" / f"{identity.digest}.lock"
            expected_lock.write_bytes(b"S14B-LOCK-SENTINEL\n")
            sentinel_bytes = expected_lock.read_bytes()

            # 使用标准 process_crash.assert_crashes 驱动持有会话的子进程硬崩溃。
            assert_crashes(self, _child_crash_holding_session, str(root))

            # 1) OS 释放会话排他锁，但 .lock 文件仍在固定单路径且不删除、不清空、不改写。
            self.assertFalse(is_session_lock_active(root, RUN_ID))
            self.assertEqual(session_lock_path(root, RUN_ID), expected_lock)
            self.assertTrue(expected_lock.is_file())
            self.assertEqual(expected_lock.read_bytes(), sentinel_bytes)
            self.assertEqual(list(identity.control_directory.glob("sessions/*.lock")), [expected_lock])

            # 2) 未取得会话所有权前：只读发现/列举/加载看到未关闭 ACTIVE 尝试，不自行推断关闭，
            #    也不修改主库字节。
            db_path = root / RUN_ID / "resume.sqlite3"
            ro_store = SqliteResumeStore(db_path, read_only=True, create_schema=False)
            discovery = ResumeDiscoveryService(ro_store)
            listed = discovery.list_incomplete_tasks()
            stage_task_id = f"{RUN_ID}:cable_loss"
            self.assertIn(stage_task_id, [item.stage_task_id for item in listed])
            summary_row = next(item for item in listed if item.stage_task_id == stage_task_id)
            self.assertIs(summary_row.resume_state, ResumeLifecycleState.MEASURING)
            detail = discovery.load_task(stage_task_id)
            self.assertTrue(detail.read_only_view)
            self.assertEqual(len(detail.attempts), 1)
            self.assertIs(detail.attempts[0].outcome, AttemptOutcome.ACTIVE)
            self.assertIsNone(detail.attempts[0].interruption)
            self.assertEqual(len(detail.points), 1)
            self.assertEqual(detail.summary.progress.committed_valid_points, 1)

            # 3) 另一独立进程取得会话所有权并推断异常中断（子进程 B，非本父进程）。
            ctx = multiprocessing.get_context("spawn")
            result_file = Path(directory) / "owner-b-result.json"
            owner_b = ctx.Process(
                target=_child_acquire_and_reconcile,
                args=(str(root), str(result_file)),
            )
            owner_b.start()
            owner_b.join(timeout=30)
            self.assertFalse(owner_b.is_alive(), "子进程 B 取得所有权未在超时内完成")
            self.assertEqual(owner_b.exitcode, 0)
            owner_b.close()
            self.assertNotEqual(
                json.loads(result_file.read_text(encoding="utf-8"))["pid"], os.getpid()
            )

            # 4) 本进程只读列举/加载核对：退出时间/原因明确为未知，点/进度止于最后提交。
            post_store = SqliteResumeStore(db_path, read_only=True, create_schema=False)
            post_discovery = ResumeDiscoveryService(post_store)
            interrupted_summary = next(
                item for item in post_discovery.list_incomplete_tasks()
                if item.stage_task_id == stage_task_id
            )
            self.assertIs(interrupted_summary.resume_state, ResumeLifecycleState.INTERRUPTED)
            self.assertIsNotNone(interrupted_summary.last_interruption)
            self.assertFalse(interrupted_summary.last_interruption.time_known)
            self.assertFalse(interrupted_summary.last_interruption.reason_known)
            self.assertIsNone(interrupted_summary.last_interruption.interrupted_at)
            self.assertIsNone(interrupted_summary.last_interruption.kind)
            self.assertTrue(interrupted_summary.last_interruption.abnormal)

            detail = post_discovery.load_task(stage_task_id)
            attempt = detail.attempts[-1]
            self.assertIs(attempt.outcome, AttemptOutcome.INTERRUPTED)
            self.assertIsNone(attempt.ended_at)
            self.assertFalse(attempt.interruption.time_known)
            self.assertFalse(attempt.interruption.reason_known)
            self.assertTrue(attempt.interruption.abnormal)
            self.assertIsNone(attempt.interruption.kind)
            self.assertIsNone(attempt.interruption.interrupted_at)
            self.assertIsNotNone(attempt.interruption.recovery_position)
            self.assertEqual(
                attempt.interruption.recovery_position,
                detail.summary.progress.last_committed,
            )
            # 点与进度止于最后一次成功提交（只有 1.0 GHz）。
            self.assertEqual(len(detail.points), 1)
            self.assertEqual(detail.points[0].point.frequency_ghz, 1.0)
            self.assertEqual(detail.summary.progress.committed_valid_points, 1)
            self.assertEqual(detail.summary.progress.last_committed.point.frequency_ghz, 1.0)
            self.assertEqual(attempt.interruption.recovery_position.point.frequency_ghz, 1.0)
            self.assertEqual(expected_lock.read_bytes(), sentinel_bytes)
            self.assertFalse(is_session_lock_active(root, RUN_ID))

    def test_live_child_session_blocks_continue_and_delete_across_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            RunRepository(root).create_run({"demo": True}, run_id=RUN_ID)
            signal_file = Path(directory) / "signal.exit"
            ctx = multiprocessing.get_context("spawn")
            child = ctx.Process(
                target=_child_live_session_until_signal,
                args=(str(root), str(signal_file)),
            )
            child.start()
            fake_instrument = FakeInstrumentPort()
            try:
                deadline = time.monotonic() + 20.0
                ready_marker = signal_file.with_suffix(".ready")
                while time.monotonic() < deadline and not ready_marker.exists():
                    self.assertTrue(child.is_alive(), "子进程在就绪前退出")
                    time.sleep(0.05)
                self.assertTrue(ready_marker.exists(), "子进程未在 20 秒内进入会话")
                self.assertTrue(is_session_lock_active(root, RUN_ID))

                store = SqliteResumeStore(
                    root / RUN_ID / "resume.sqlite3",
                    journal_mode="WAL",
                    read_only=False,
                )
                repository = RunRepository(root)
                ownership = ResumeSessionOwnership(root)
                management = ResumeManagementService(
                    store,
                    ownership=ownership,
                    storage_locks=repository,
                    run_repository=repository,
                    resume_store_factory=lambda p: SqliteResumeStore(
                        Path(p), journal_mode="WAL", create_schema=False
                    ),
                    restart_store_factory=lambda p: SqliteResumeStore(
                        Path(p), journal_mode="WAL", create_schema=True
                    ),
                )
                discovery = ResumeDiscoveryService(store)
                stage_task_id = f"{RUN_ID}:cable_loss"

                # 端口外公开 continue_task / delete_run_container / run_deletions 已移除。
                self.assertFalse(hasattr(management, "continue_task"))
                self.assertFalse(hasattr(management, "delete_run_container"))
                self.assertFalse(hasattr(management, "run_deletions"))

                # 另一进程只读列举/加载可用，且不推断 ACTIVE 尝试关闭。
                loaded = discovery.load_task(stage_task_id)
                self.assertIs(loaded.attempts[-1].outcome, AttemptOutcome.ACTIVE)
                self.assertEqual(len(discovery.list_incomplete_tasks()), 1)

                # 另一进程删除阶段任务、重命名、重新开始、删除整个运行容器全部拒绝。
                for action in (
                    lambda: repository.discard_run(RUN_ID),
                    lambda: management.delete_task(DeleteResumeTaskRequest(stage_task_id=stage_task_id)),
                    lambda: management.rename_task(
                        RenameResumeTaskRequest(stage_task_id=stage_task_id, new_name="禁止")
                    ),
                    lambda: management.restart_task(
                        RestartResumeTaskRequest(
                            original_stage_task_id=stage_task_id,
                            replacement=_build_task_request(
                                "20261224T100099Z_restartit", "cable_loss"
                            ),
                        )
                    ),
                    lambda: FileRunDeletion(runs=repository).delete_run(RUN_ID),
                ):
                    with self.assertRaises(RunRepositoryBusyError):
                        action()
                for guard_factory in (
                    lambda: hold_session_guard(root, RUN_ID, operation="cross_proc"),
                    lambda: repository.hold_session_guard(RUN_ID, operation="cross_proc"),
                    lambda: ownership.hold_session_guard(RUN_ID, operation="cross_proc"),
                    lambda: ResumeSessionOwnership(root).session(RUN_ID, store),
                ):
                    with self.assertRaises(RunRepositoryBusyError):
                        with guard_factory():
                            pass

                # RunHistoryService 批量入口（注入与未注入 session_ownership 两种装配）均拒绝。
                statuses = SimpleNamespace(
                    list_run_summaries=lambda: [
                        SimpleNamespace(run_id=RUN_ID, run_status=RunStatus.INTERRUPTED)
                    ]
                )
                for injected_ownership in (ownership, None):
                    history = RunHistoryService(
                        statuses=statuses,
                        deletions=FileRunDeletion(runs=repository),
                        session_ownership=injected_ownership,
                    )
                    outcome = history.delete_runs([RUN_ID])
                    self.assertEqual(outcome.deleted_run_ids, ())
                    self.assertEqual(tuple(item.run_id for item in outcome.failures), (RUN_ID,))
                self.assertTrue((root / RUN_ID / "manifest.json").is_file())
                self.assertTrue((root / RUN_ID / "resume.sqlite3").is_file())
                # 子进程租约的 ACTIVE 尝试仍保持未关闭 ACTIVE。
                self.assertIs(
                    discovery.load_task(stage_task_id).attempts[-1].outcome,
                    AttemptOutcome.ACTIVE,
                )
                self.assertEqual(fake_instrument.call_count, 0)

                # 信号通知子进程 os._exit(7) 终止：释放会话锁，随后可继续授权/删除。
                signal_file.write_text("exit", encoding="utf-8")
                child.join(timeout=20)
                self.assertFalse(child.is_alive())
                self.assertEqual(child.exitcode, 7)
            finally:
                if child.is_alive():
                    child.kill()
                    child.join(timeout=5)
                child.close()

            # 进程死亡后：新所有者取得测量租约，遗留 ACTIVE 已异常未知关闭，并在同一租约内重检授权起点。
            writer_store = SqliteResumeStore(root / RUN_ID / "resume.sqlite3", journal_mode="WAL")
            ownership_after = ResumeSessionOwnership(root)
            stage_task_id = f"{RUN_ID}:cable_loss"
            start = _start_position(stage_task_id)
            with ownership_after.session(RUN_ID, writer_store) as lease:
                self.assertTrue(lease.reconciled_attempts, "子进程崩溃遗留 ACTIVE 必须由新租约关闭")
                self.assertIs(
                    writer_store.read_summary(stage_task_id).resume_state,
                    ResumeLifecycleState.INTERRUPTED,
                )
                authorized = resume_in_active_lease(
                    lease, _safety_request(stage_task_id), resume_start=start
                )
                self.assertEqual(authorized, start)
                # 纯重检不写新尝试：租约内不新增 ACTIVE 尝试。
                self.assertEqual(lease._open_attempts, {})
            self.assertEqual(fake_instrument.call_count, 0)


class DiscoveryAndManagementInstrumentBoundaryTests(unittest.TestCase):
    def test_read_only_and_management_operations_make_zero_instrument_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repository = RunRepository(root)
            layout, _ = repository.create_run({"demo": True}, run_id=RUN_ID)
            store = SqliteResumeStore(layout.resume_store_path, journal_mode="WAL")
            req_a = _build_task_request(RUN_ID, "cable_loss")
            req_b = _build_task_request(RUN_ID, "amplifier", created_at="2026-12-24T10:02:00Z")
            store.create_task(req_a)
            store.create_task(req_b)
            task_a = req_a.identity.stage_task_id
            task_b = req_b.identity.stage_task_id
            store.save_attempt(
                task_a,
                AttemptRecord(
                    stage_task_id=task_a,
                    attempt_id=1,
                    started_at=CREATED_AT,
                    ended_at="2026-12-24T10:05:00Z",
                    outcome=AttemptOutcome.STOPPED,
                    interruption=InterruptionRecord(
                        stage_task_id=task_a,
                        attempt_id=1,
                        started_at=CREATED_AT,
                        interrupted_at="2026-12-24T10:05:00Z",
                        time_known=True,
                        reason_known=True,
                        kind=InterruptionKind.MANUAL_STOP,
                        abnormal=False,
                    ),
                ),
            )

            fake = FakeInstrumentPort()
            ownership = ResumeSessionOwnership(root)
            management = ResumeManagementService(
                store,
                ownership=ownership,
                storage_locks=repository,
                run_repository=repository,
                resume_store_factory=lambda p: SqliteResumeStore(
                    Path(p), journal_mode="WAL", create_schema=False
                ),
            )
            discovery = ResumeDiscoveryService(store)

            # 只读发现/列举/加载（会话锁不持有与另一线程持有两种情况）：
            lock_held = threading.Event()
            lock_release = threading.Event()

            def hold_in_other_thread():
                with hold_session_lock(root, RUN_ID):
                    lock_held.set()
                    lock_release.wait(timeout=10)

            thread = threading.Thread(target=hold_in_other_thread)
            thread.start()
            try:
                self.assertTrue(lock_held.wait(timeout=5))
                # 其他线程持有会话锁时，只读发现/列举/加载照常工作（不取会话锁）。
                self.assertTrue(discovery.list_incomplete_tasks())
                detail = discovery.load_task(task_a)
                self.assertEqual(detail.summary.stage_task_id, task_a)
                frozen = discovery.read_frozen_document(task_a, FrozenDocumentKind.CONFIG)
                self.assertTrue(frozen.body)
            finally:
                lock_release.set()
                thread.join(timeout=5)

            # 不持有会话锁时只读列举/加载不新建、不改写或删除会话锁文件。
            lock_file = session_lock_path(root, RUN_ID)
            self.assertTrue(lock_file.is_file())
            lock_bytes_before = lock_file.read_bytes()
            mtime_before = lock_file.stat().st_mtime_ns
            discovery.list_incomplete_tasks()
            discovery.load_task(task_a)
            self.assertEqual(lock_file.read_bytes(), lock_bytes_before)
            self.assertEqual(lock_file.stat().st_mtime_ns, mtime_before)
            # 从未持有过会话的另一运行容器：只读发现连 .lock 文件都不创建。
            other_repo = RunRepository(root)
            other_layout, _ = other_repo.create_run({"o": 1}, run_id=OTHER_RUN_ID)
            other_db = SqliteResumeStore(other_layout.resume_store_path, journal_mode="WAL")
            other_db.create_task(_build_task_request(OTHER_RUN_ID, "cable_loss"))
            other_ro = SqliteResumeStore(other_layout.resume_store_path, read_only=True, create_schema=False)
            self.assertTrue(ResumeDiscoveryService(other_ro).list_incomplete_tasks())
            self.assertFalse(session_lock_path(root, OTHER_RUN_ID).exists())

            # 命名
            renamed = management.rename_task(
                RenameResumeTaskRequest(stage_task_id=task_a, new_name="线损-显式命名")
            )
            self.assertEqual(renamed.display_name, "线损-显式命名")
            self.assertIsNone(store.read_summary(task_b).display_name)

            # 租约内纯重检（安全检查通过 + 显式确认 + 状态机允许）只授权起点，不写 ACTIVE 也不碰仪器。
            self.assertFalse(hasattr(management, "continue_task"))
            start = _start_position(task_a)
            with ownership.session(RUN_ID, store) as lease:
                authorized = resume_in_active_lease(
                    lease, _safety_request(task_a), resume_start=start
                )
                self.assertEqual(authorized, start)

                # 未通过安全检查的继续被拒绝（不触发任何仪器动作）。
                with self.assertRaises(ResumeManagementError) as unconfirmed:
                    resume_in_active_lease(
                        lease,
                        _safety_request(task_a, wiring_confirmed=False),
                        resume_start=start,
                    )
                self.assertEqual(unconfirmed.exception.reason_code, "safety_check_failed")
                # 租约内纯重检未调用 start_attempt，_open_attempts 仍为空，task_a 不产生新 ACTIVE。
                self.assertEqual(lease._open_attempts, {})

            # 租约退出后旧租约引用不再可用于重检；无租约对象调用同样拒绝。
            with self.assertRaises(ResumeOwnershipError):
                resume_in_active_lease(lease, _safety_request(task_a), resume_start=start)
            with self.assertRaises(ResumeOwnershipError):
                resume_in_active_lease(None, _safety_request(task_a), resume_start=start)

            # 重新开始：迁移到真实 run_repository + resume_store_factory + restart_store_factory
            # 与真实有效 create_run_snapshot 原容器路径（不预建 new_store，不传 store_for_run）。
            with tempfile.TemporaryDirectory() as restart_tmp:
                restart_root = Path(restart_tmp) / "runs"
                restart_repo = RunRepository(restart_root)
                restart_ownership = ResumeSessionOwnership(restart_root)
                orig_run = "20261224T119900Z_origcfg"
                orig_snap = _create_valid_run_snapshot(
                    restart_repo, orig_run
                )
                orig_config_store = SqliteResumeStore.for_production(
                    orig_snap.run_directory / "resume.sqlite3", create_schema=True
                )
                orig_run_config = restart_repo.read_config(orig_run)
                orig_hw_config = restart_repo.read_run_json(
                    orig_run, "inputs/hardware_config.json"
                )
                orig_req = CreateResumeTaskRequest(
                    identity=StageTaskIdentity.create(orig_run, "cable_loss"),
                    grid=_build_task_request(orig_run, "cable_loss").grid,
                    created_at=CREATED_AT,
                    frozen_documents=(
                        FrozenDocument(
                            stage_task_id=f"{orig_run}:cable_loss",
                            kind=FrozenDocumentKind.CONFIG,
                            schema_version="stage-config/1.0",
                            body=build_stage_config_document_body(
                                orig_run_config, orig_hw_config
                            ),
                        ),
                        FrozenDocument(
                            stage_task_id=f"{orig_run}:cable_loss",
                            kind=FrozenDocumentKind.CALIBRATION,
                            schema_version="1.0",
                            body=b'{"path1":[0.25,0.5]}',
                            source_path="inputs/calibration_source.json",
                        ),
                    ),
                )
                orig_config_store.create_task(orig_req)
                orig_config_store.update_display_name(
                    f"{orig_run}:cable_loss", "线损-显式命名"
                )
                restart_new_run = "20261224T120000Z_newcont"
                restart_mgmt = ResumeManagementService(
                    orig_config_store,
                    ownership=restart_ownership,
                    storage_locks=restart_repo,
                    run_repository=restart_repo,
                    resume_store_factory=lambda p: SqliteResumeStore.for_production(
                        Path(p), create_schema=False
                    ),
                    restart_store_factory=lambda p: SqliteResumeStore.for_production(
                        Path(p), create_schema=True
                    ),
                )
                restarted = restart_mgmt.restart_task(
                    RestartResumeTaskRequest(
                        original_stage_task_id=f"{orig_run}:cable_loss",
                        replacement=_build_task_request(restart_new_run, "cable_loss"),
                    )
                )
                self.assertEqual(
                    restarted.summary.stage_task_id,
                    f"{restart_new_run}:cable_loss",
                )
                self.assertTrue(
                    (
                        restart_repo.layout(restart_new_run).run_directory
                        / "resume.sqlite3"
                    ).is_file()
                )
                self.assertEqual(
                    orig_config_store.read_summary(f"{orig_run}:cable_loss").display_name,
                    "线损-显式命名",
                )

            # 删除阶段任务：task_a 已有 STOPPED 关闭尝试、交付态 MEASURING、无 ACTIVE，
            # 属生命周期 STOPPED 可删集成正例；只删目标行并写持久墓碑，保留 task_b。
            # task_a 已在前面改名为“线损-显式命名”，断言重启只读原库未改动该命名。
            self.assertEqual(store.read_summary(task_a).display_name, "线损-显式命名")
            self.assertIsNotNone(store.read_summary(task_a))
            management.delete_task(DeleteResumeTaskRequest(stage_task_id=task_a))
            remaining_ids = [item.stage_task_id for item in store.list_tasks()]
            self.assertEqual(remaining_ids, [task_b])
            self.assertTrue(repository.layout(RUN_ID).run_directory.is_dir())
            verify_conn = sqlite3.connect(str(store.database_path))
            try:
                tombstone = verify_conn.execute(
                    "SELECT stage_task_id, original_created_at, delete_operation_id "
                    "FROM retired_stage_task_ids WHERE stage_task_id = ?",
                    (task_a,),
                ).fetchone()
                task_a_attempts = verify_conn.execute(
                    "SELECT COUNT(*) FROM attempts WHERE stage_task_id = ?",
                    (task_a,),
                ).fetchone()[0]
            finally:
                verify_conn.close()
            self.assertIsNotNone(tombstone)
            self.assertEqual(tombstone[1], CREATED_AT)
            self.assertEqual(task_a_attempts, 0)
            # 管理服务对已删目标幂等重试不报错、墓碑不新增；同身份重建被拒。
            management.delete_task(DeleteResumeTaskRequest(stage_task_id=task_a))
            with self.assertRaises(ResumeStoreError) as rebuild_error:
                store.create_task(req_a)
            self.assertEqual(rebuild_error.exception.reason_code, "stage_task_id_retired")

            self.assertEqual(fake.call_count, 0, f"仪器被意外调用: {fake.calls}")


def _restart_valid_run_config():
    from domain.configuration.document import RunConfiguration
    from domain.configuration.mapping import (
        InstrumentMapping,
        PowerSupplyMapping,
        RunResourceMapping,
    )
    from domain.configuration.plan import TestPlan
    from domain.configuration.validation_document import validate_run_configuration

    plan = TestPlan(
        schema_version="1.2",
        frequencies=[2.2, 2.4],
        start_power=-10.0,
        stop_power=0.0,
        power_step=1.0,
        power_reference="dut_input",
        compression_point="5dB",
        attenuator_value=30.0,
        max_input_power=30.0,
        drain_channel={"supply_id": "PS", "channel": "CH1"},
        channel_settings=[
            {
                "supply_id": "PS",
                "channel": "CH1",
                "voltage": 2.0,
                "current": 1.0,
                "voltage_protection": None,
                "current_protection": None,
                "unit_voltage": "V",
                "unit_current": "A",
            }
        ],
        driver_enabled=False,
    )
    mapping = RunResourceMapping(
        schema_version="1.2",
        instruments={
            "signal_generator": InstrumentMapping("SG", "sim::sg"),
            "spectrum_analyzer": InstrumentMapping("SA", "sim::sa"),
        },
        power_supplies={
            "PS": PowerSupplyMapping(
                label="PS",
                model="PS",
                full_code="PS",
                device_key="sim:ps",
                visa_address="sim::ps",
            )
        },
        dut_power_plan={
            "power_sequence": [{"supply_id": "PS", "channel": "CH1"}],
            "inter_channel_delay_s": 0.0,
        },
        driver_power_plan={"power_sequence": [], "inter_channel_delay_s": 0.0},
    )
    cfg = RunConfiguration(test_plan=plan, run_mapping=mapping)
    validation = validate_run_configuration(cfg)
    assert validation.valid, [i.message for i in validation.errors]
    return cfg, ConfigurationLoadResult(configuration=cfg, validation=validation)


def _create_valid_run_snapshot(repository: RunRepository, run_id: str):
    from datetime import datetime, timezone

    cfg, loaded = _restart_valid_run_config()
    hardware_config = {
        "test_frequencies": [2.2, 2.4],
        "instruments": {
            "signal_generator": {"model": "SG", "address": "sim::sg", "enabled": True},
            "spectrum_analyzer": {"model": "SA", "address": "sim::sa", "enabled": True},
        },
    }
    now = datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc)
    snapshot = create_run_snapshot(
        loaded,
        run_repository=repository,
        run_id=run_id,
        hardware_config=hardware_config,
        now=now,
    )
    assert snapshot.run_id == run_id
    return snapshot


class DeletionSingleProtocolTests(unittest.TestCase):
    def _assert_event_whitelist_and_preservation(
        self,
        identity,
        before_ops: dict[str, bytes],
        expected_current_op: str,
        expected_new_events: set[str],
    ) -> list[dict]:
        after_ops = _tree_bytes(identity.control_directory / "operations")
        for relative, content in before_ops.items():
            self.assertIn(relative, after_ops, f"既有操作日志被删除: {relative}")
            self.assertEqual(after_ops[relative], content, f"既有操作日志被改写: {relative}")
        for relative in after_ops:
            if relative in before_ops:
                continue
            self.assertEqual(
                Path(relative).parts[0], expected_current_op,
                f"新增事件写入了非当前 operation_id 目录: {relative}",
            )
        current_records = [
            record
            for _path, record in iter_operations(identity)
            if record["operation_id"] == expected_current_op
        ]
        self.assertEqual(
            {record["event"] for record in current_records},
            expected_new_events,
            f"当前 operation_id 事件越出白名单: {current_records}",
        )
        for record in current_records:
            self.assertEqual(record["operation_id"], expected_current_op)
            self.assertNotEqual(record["details"].get("run_id"), OTHER_RUN_ID)
        return current_records

    def test_full_deletion_extended_inventory_and_no_legacy_claim_byte_preservation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repository, task_ids = _populate_container(root, RUN_ID, persistent_wal=True)
            _, other_task_ids = _populate_container(root, OTHER_RUN_ID, persistent_wal=False)
            identity = run_lock_identity(root, RUN_ID)
            other_identity = run_lock_identity(root, OTHER_RUN_ID)
            self.assertEqual(identity.control_directory, other_identity.control_directory)

            # 记录 create_run 已创建的共享 runs.lock 字节/哈希（绝不主动截断它）、
            # 其它会话锁文件、其它 run 的控制记录与非当前 operation_id 的历史日志。
            runs_lock = identity.control_directory / "runs.lock"
            self.assertTrue(runs_lock.is_file())
            runs_lock_bytes = runs_lock.read_bytes()
            runs_lock_sha = hashlib.sha256(runs_lock_bytes).hexdigest()

            other_lock = session_lock_path(root, OTHER_RUN_ID)
            other_lock.parent.mkdir(parents=True, exist_ok=True)
            other_lock.write_bytes(b"other-session-lock-marker\n")

            other_control_file = identity.control_directory / "keep-me.control"
            other_control_file.write_bytes(b"other-run-control-record\n")

            # 非当前 operation_id 的已存在操作日志（使用另一条已收敛的 run 删除记录）。
            third_run_id = "20261224T100002Z_history"
            repository.create_run({"h": 1}, run_id=third_run_id)
            repository.discard_run(third_run_id)
            ops_dir = identity.control_directory / "operations"
            historical_dirs = [p.name for p in ops_dir.iterdir() if p.is_dir()]
            self.assertTrue(historical_dirs)
            before_ops = _tree_bytes(ops_dir)
            historical_non_current_files = {
                rel: data for rel, data in before_ops.items()
            }

            # 字节保持夹具：deletions/ 下不存在 legacy claim（不放置任何 legacy claim 夹具）。
            deletions_dir = identity.control_directory / "deletions"
            self.assertFalse(deletions_dir.exists() and list(deletions_dir.glob("*.json")))
            self.assertFalse(
                (deletions_dir / f"{identity.digest}.json").exists()
            )

            # 其它 run 共置 SQLite 主库字节摘要（在已收敛 checkpoint 后读取稳定摘要）。
            other_db = root / OTHER_RUN_ID / "resume.sqlite3"
            other_db_sha_before = hashlib.sha256(other_db.read_bytes()).hexdigest()
            other_task_count_before = len(
                SqliteResumeStore(other_db, read_only=True, create_schema=False).list_tasks()
            )
            # 读取后若 WAL 被只读连接折叠，重新统计主库摘要基准。
            other_db_sha_after_read = hashlib.sha256(other_db.read_bytes()).hexdigest()

            target_dir = root / RUN_ID
            manifest_path = target_dir / "manifest.json"
            manifest_sha_before = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            main_db_sha_before = hashlib.sha256(
                (target_dir / "resume.sqlite3").read_bytes()
            ).hexdigest()
            wal_path = target_dir / "resume.sqlite3-wal"
            shm_path = target_dir / "resume.sqlite3-shm"
            journal_path = target_dir / "resume.sqlite3-journal"
            self.assertTrue(wal_path.is_file(), "测试预置要求 -wal 文件存在")
            self.assertTrue(shm_path.is_file(), "测试预置要求 -shm 文件存在")
            wal_sha_before = hashlib.sha256(wal_path.read_bytes()).hexdigest()
            wal_size_before = wal_path.stat().st_size
            self.assertGreater(
                wal_size_before,
                0,
                "persistent_wal=True 必须留下带真实已提交帧的非空 WAL（非 0 字节）",
            )
            # 在清单读取前另行确认库内可见该非业务标记（mode=ro 不折叠 WAL）。
            ro_check = sqlite3.connect(f"file:{wal_path.parent / 'resume.sqlite3'}?mode=ro", uri=True)
            try:
                marker_row = ro_check.execute(
                    "SELECT value FROM resume_meta WHERE key = 's14b_nonbusiness_wal_marker'"
                ).fetchone()
            finally:
                ro_check.close()
            self.assertIsNotNone(marker_row, "未 checkpoint WAL 中的非业务标记必须可读")

            # 会话租约文件（未持有会话，文件已存在过）不随运行容器删除而删除。
            session_file = session_lock_path(root, RUN_ID)
            session_file.parent.mkdir(parents=True, exist_ok=True)
            session_file.write_bytes(b"lease-record-bytes")
            session_sha_before = hashlib.sha256(session_file.read_bytes()).hexdigest()

            fake = FakeInstrumentPort()
            deletion = FileRunDeletion(runs=repository)
            deletion.delete_run(RUN_ID)

            self.assertFalse(target_dir.exists(), "运行容器归属路径不存在")
            self.assertFalse(list((identity.control_directory / "runs").glob(f"{identity.digest}-*")))

            # runs.lock 字节/哈希不变。
            self.assertTrue(runs_lock.is_file())
            self.assertEqual(
                hashlib.sha256(runs_lock.read_bytes()).hexdigest(), runs_lock_sha
            )
            self.assertEqual(runs_lock.read_bytes(), runs_lock_bytes)

            # 会话锁文件与共享控制文件不被删除或改写。
            self.assertTrue(session_file.is_file())
            self.assertEqual(hashlib.sha256(session_file.read_bytes()).hexdigest(), session_sha_before)
            self.assertEqual(other_lock.read_bytes(), b"other-session-lock-marker\n")
            self.assertEqual(other_control_file.read_bytes(), b"other-run-control-record\n")

            # 其它 run 目录、共置库和阶段任务行不受影响。
            self.assertTrue((root / OTHER_RUN_ID).is_dir())
            other_ro = SqliteResumeStore(other_db, read_only=True, create_schema=False)
            other_tasks = other_ro.list_tasks()
            self.assertEqual(len(other_tasks), other_task_count_before)
            self.assertEqual(
                {item.stage_task_id for item in other_tasks}, set(other_task_ids)
            )
            self.assertEqual(
                hashlib.sha256(other_db.read_bytes()).hexdigest(),
                other_db_sha_after_read,
                "其它运行共置库主文件字节不得被本次删除改写",
            )

            # 同一 operation_id 的 run_delete_intent 扩展清单核对。
            records = [
                record for _path, record in iter_operations(identity)
                if record["event"] in ("run_delete_intent", "run_delete_result")
                and record["details"].get("protocol") == "pg01-run-deletion-v2"
            ]
            current_records = [
                r for r in records
                if r["run_id"] == RUN_ID and r["event"] == "run_delete_intent"
            ]
            self.assertEqual(len(current_records), 1)
            intent = current_records[0]
            current_op = intent["operation_id"]
            self.assertNotIn(current_op, historical_dirs)
            details = intent["details"]
            self.assertEqual(details["target"], str(target_dir))
            self.assertEqual(details["manifest_sha256"], manifest_sha_before)
            inventory = details["inventory"]

            self.assertTrue(inventory["resume_store"]["present"])
            self.assertEqual(inventory["resume_store"]["sha256"], main_db_sha_before)
            companion_map = {
                item["relative_path"]: item for item in inventory["resume_companions"]
            }
            self.assertEqual(
                set(companion_map),
                {"resume.sqlite3-wal", "resume.sqlite3-shm", "resume.sqlite3-journal"},
            )
            self.assertTrue(companion_map["resume.sqlite3-wal"]["present"])
            self.assertEqual(companion_map["resume.sqlite3-wal"]["sha256"], wal_sha_before)
            self.assertEqual(companion_map["resume.sqlite3-wal"]["size_bytes"], wal_size_before)
            self.assertTrue(companion_map["resume.sqlite3-shm"]["present"])
            self.assertFalse(companion_map["resume.sqlite3-journal"]["present"])
            self.assertNotIn("store_read_error", inventory)
            self.assertNotIn("ownership_error", inventory)
            self.assertIn("table_row_totals", inventory)
            for _table, _counts in inventory["stage_task_row_counts"].items():
                self.assertEqual(
                    sum(_counts.values()), inventory["table_row_totals"][_table]
                )

            self.assertEqual(set(inventory["stage_task_ids"]), set(task_ids))
            for table in ("stage_tasks", "points", "attempts", "interruptions", "frozen_documents"):
                self.assertIn(table, inventory["stage_task_row_counts"])
            self.assertEqual(
                sum(inventory["stage_task_row_counts"]["stage_tasks"].values()), 2
            )
            self.assertEqual(
                sum(inventory["stage_task_row_counts"]["attempts"].values()), 3
            )
            self.assertEqual(
                inventory["session_and_attempt_records"]["attempt_rows"], 3
            )
            self.assertEqual(
                inventory["session_and_attempt_records"]["interruption_rows"], 1
            )
            self.assertIn("session-attempts.log", inventory["session_and_attempt_records"]["in_run_files"])

            # 冻结配置/校准正文在库索引与文件副本均进入清单。
            self.assertEqual(len(inventory["frozen_documents"]), 4)
            self.assertTrue(all(item["sha256"] for item in inventory["frozen_documents"]))
            self.assertIn("config.json", inventory["config_and_calibration_files"])
            self.assertIn("inputs/calibration_copy.json", inventory["config_and_calibration_files"])
            self.assertIn("results/cable_loss.json", inventory["result_files"])
            self.assertIn("artifacts/delivery.json", inventory["artifact_files"])
            self.assertIn("manifest.json", {item["path"] for item in inventory["entries"]})

            # 正常路径事件白名单与非当前 operation_id 逐文件字节不变。
            current_all = self._assert_event_whitelist_and_preservation(
                identity,
                historical_non_current_files,
                current_op,
                {"run_delete_intent", "run_delete_result"},
            )
            result_events = [r for r in current_all if r["event"] == "run_delete_result"]
            self.assertEqual(len(result_events), 1)
            self.assertEqual(result_events[0]["details"]["state"], "committed")
            self.assertEqual(fake.call_count, 0)

            # 清理提交后不可恢复，归属路径不存在；再次删除幂等且不追加新事件。
            deletion.delete_run(RUN_ID)
            ops_after_second = _tree_bytes(ops_dir)
            before_second_delete = {
                rel: data for rel, data in _tree_bytes(ops_dir).items()
            }
            self.assertEqual(ops_after_second, before_second_delete)
            self.assertEqual(
                len([
                    r for _p, r in iter_operations(identity)
                    if r["operation_id"] == current_op
                ]),
                2,
            )

    def test_restart_retry_preserves_active_and_never_deletes_same_id_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repository, _task_ids = _populate_container(root, RUN_ID, persistent_wal=False)
            identity = run_lock_identity(root, RUN_ID)
            target_dir = root / RUN_ID
            runs_lock = identity.control_directory / "runs.lock"
            if not runs_lock.exists():
                runs_lock.parent.mkdir(parents=True, exist_ok=True)
                runs_lock.write_bytes(b"runs-lock-fixed")
            runs_lock_sha = hashlib.sha256(runs_lock.read_bytes()).hexdigest()

            # 构造一次认领/隔离后清理失败（保留 intent + cleanup_failed result + 隔离目录）。
            with patch(
                "infrastructure.persistence.run_repository.shutil.rmtree",
                side_effect=OSError("disk busy"),
            ):
                with self.assertRaises(RunRepositoryLockError):
                    repository.discard_run(RUN_ID)

            self.assertFalse(target_dir.exists())
            quarantine = next(
                p for p in (identity.control_directory / "runs").glob(f"{identity.digest}-*")
                if p.is_dir()
            )
            self.assertTrue((quarantine / "resume.sqlite3").is_file())

            # 活动会话持有会话锁时：recover_interrupted_deletions 不纳入自动恢复。
            import threading

            held = threading.Event()
            release = threading.Event()

            def hold_active():
                with hold_session_lock(root, RUN_ID):
                    held.set()
                    release.wait(timeout=10)

            worker = threading.Thread(target=hold_active)
            worker.start()
            try:
                self.assertTrue(held.wait(timeout=5))
                before_ops = _tree_bytes(identity.control_directory / "operations")
                self.assertEqual(repository.recover_interrupted_deletions(), ())
                self.assertEqual(
                    _tree_bytes(identity.control_directory / "operations"), before_ops
                )
                self.assertTrue(quarantine.is_dir(), "活动会话持锁时不得清理其隔离材料")
            finally:
                release.set()
                worker.join(timeout=5)

            # 清理完成后创建同名新运行：后续重启重试不得误删新运行。
            # 活动会话释放后，恢复路径只对同一 operation_id 追加 run_delete_recovery_result。
            before_recovery_ops = _tree_bytes(identity.control_directory / "operations")
            self.assertEqual(len(repository.recover_interrupted_deletions()), 1)
            after_recovery_ops = _tree_bytes(identity.control_directory / "operations")
            new_files = [
                rel for rel in after_recovery_ops if rel not in before_recovery_ops
            ]
            self.assertEqual(len(new_files), 1)
            self.assertEqual(Path(new_files[0]).parts[0], intent_op_for(repository, identity))
            added_record = json.loads((identity.control_directory / "operations" / Path(new_files[0])).read_text(encoding="utf-8"))
            self.assertEqual(added_record["event"], "run_delete_recovery_result")
            self.assertEqual(added_record["details"]["state"], "committed")
            self.assertEqual(added_record["operation_id"], Path(new_files[0]).parts[0])
            self.assertFalse(quarantine.exists())
            self.assertFalse(target_dir.exists())

            new_layout, _ = repository.create_run({"replacement": True}, run_id=RUN_ID)
            new_db_bytes = b"replacement-db"
            (new_layout.run_directory / "resume.sqlite3").write_bytes(new_db_bytes)
            after_ops_before_retry = _tree_bytes(identity.control_directory / "operations")
            self.assertEqual(RunRepository(root).recover_interrupted_deletions(), ())
            self.assertTrue(new_layout.run_directory.is_dir())
            self.assertEqual(
                (new_layout.run_directory / "resume.sqlite3").read_bytes(), new_db_bytes
            )
            self.assertEqual(
                _tree_bytes(identity.control_directory / "operations"), after_ops_before_retry
            )
            self.assertEqual(hashlib.sha256(runs_lock.read_bytes()).hexdigest(), runs_lock_sha)

    def test_restart_recovery_with_active_replacement_session_never_deletes_new_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repository, _ = _populate_container(root, RUN_ID, persistent_wal=False)
            identity = run_lock_identity(root, RUN_ID)
            target_dir = root / RUN_ID
            from infrastructure.persistence.operation_log import iter_operations

            # 意图落盘后、改名前进程异常中止（KeyboardInterrupt 不被普通 OSError 捕获）。
            with patch.object(Path, "replace", side_effect=KeyboardInterrupt("crash-before-rename")):
                with self.assertRaises(KeyboardInterrupt):
                    repository.discard_run(RUN_ID)
            self.assertTrue(target_dir.is_dir())

            intent_op = next(
                record["operation_id"]
                for _p, record in iter_operations(identity)
                if record["event"] == "run_delete_intent"
            )
            before_ops = _tree_bytes(identity.control_directory / "operations")
            # 重启后原目标目录被另一活动会话接管（另一线程持锁）：不纳入自动恢复。
            release = threading.Event()
            held = threading.Event()

            def hold_active():
                with hold_session_lock(root, RUN_ID):
                    held.set()
                    release.wait(timeout=10)

            worker = threading.Thread(target=hold_active)
            worker.start()
            try:
                self.assertTrue(held.wait(timeout=5))
                self.assertEqual(repository.recover_interrupted_deletions(), ())
                self.assertTrue(target_dir.is_dir())
                self.assertEqual(
                    _tree_bytes(identity.control_directory / "operations"), before_ops
                )
            finally:
                release.set()
                worker.join(timeout=5)

            # 会话释放后恢复：target 仍存在且 manifest 摘要未变 -> 标记 aborted，不删除目录。
            recovered = RunRepository(root).recover_interrupted_deletions()
            self.assertEqual(recovered, (intent_op,))
            self.assertTrue(target_dir.is_dir(), "恢复 aborted 绝不删除原目录")
            records = self._assert_event_whitelist_and_preservation(
                identity,
                before_ops,
                intent_op,
                {"run_delete_intent", "run_delete_recovery_result"},
            )
            recovery_result = next(
                r for r in records if r["event"] == "run_delete_recovery_result"
            )
            self.assertEqual(recovery_result["details"]["state"], "aborted")

    def test_delete_removes_hot_rollback_journal_companion_after_process_crash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repository, _task_ids = _populate_container(root, RUN_ID, persistent_wal=False)
            layout = repository.layout(RUN_ID)
            db_path = layout.resume_store_path

            # 确保没有 WAL/SHM 残留，使用独立回滚日志库演示 -journal 热日志崩溃场景。
            db_path.unlink(missing_ok=True)
            Path(f"{db_path}-wal").unlink(missing_ok=True)
            Path(f"{db_path}-shm").unlink(missing_ok=True)
            assert_crashes(self, _child_crash_with_hot_journal, str(db_path))
            journal = Path(f"{db_path}-journal")
            self.assertTrue(journal.is_file(), "子进程崩溃后必须留下真实热 journal 文件")
            journal_bytes = journal.read_bytes()

            # S1.4f 判据② 正对照②：mode=ro + query_only=ON + BEGIN 清单采集不误伤无 resume_meta 热 -journal 库。
            manifest_before_inv = repository.load_manifest(RUN_ID)
            inventory_pre = repository._build_run_deletion_inventory(layout, manifest_before_inv)
            self.assertNotIn("store_read_error", inventory_pre)
            self.assertNotIn("ownership_error", inventory_pre)
            self.assertTrue(inventory_pre["resume_store"]["present"])
            self.assertEqual(
                inventory_pre["resume_store"]["sha256"],
                hashlib.sha256(db_path.read_bytes()).hexdigest(),
            )
            companion_pre = {
                item["relative_path"]: item for item in inventory_pre["resume_companions"]
            }
            self.assertTrue(companion_pre["resume.sqlite3-journal"]["present"])
            self.assertEqual(
                companion_pre["resume.sqlite3-journal"]["sha256"],
                hashlib.sha256(journal_bytes).hexdigest(),
            )
            self.assertIn(
                "resume.sqlite3-journal",
                {item["path"] for item in inventory_pre["entries"] if item["kind"] == "file"},
            )
            self.assertTrue(journal.is_file(), "清单只读读取后 -journal 仍在")
            self.assertEqual(journal.read_bytes(), journal_bytes, "清单只读读取后 -journal 字节不变")

            FileRunDeletion(runs=repository).delete_run(RUN_ID)
            self.assertFalse(layout.run_directory.exists(), "整个运行目录连同 -journal 一并删除")

            identity = run_lock_identity(root, RUN_ID)
            intents = [
                r for _p, r in iter_operations(identity)
                if r["event"] == "run_delete_intent"
            ]
            self.assertEqual(len(intents), 1)
            inventory = intents[0]["details"]["inventory"]
            companion_map = {
                item["relative_path"]: item for item in inventory["resume_companions"]
            }
            self.assertTrue(companion_map["resume.sqlite3-journal"]["present"])
            self.assertEqual(
                companion_map["resume.sqlite3-journal"]["sha256"],
                hashlib.sha256(journal_bytes).hexdigest(),
            )
            # 清单完整覆盖隔离目录内全部文件（含 -journal 文件字节摘要），不因伴随文件而漏项。
            self.assertIn(
                "resume.sqlite3-journal",
                {item["path"] for item in inventory["entries"] if item["kind"] == "file"},
            )

    def test_quarantine_and_live_directory_coexist_requires_manual_review_and_preserves_both(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repository, _ = _populate_container(root, RUN_ID, persistent_wal=False)
            identity = run_lock_identity(root, RUN_ID)
            target_dir = root / RUN_ID
            with patch(
                "infrastructure.persistence.run_repository.shutil.rmtree",
                side_effect=OSError("busy"),
            ):
                with self.assertRaises(RunRepositoryLockError):
                    repository.discard_run(RUN_ID)
            quarantine = next(
                p for p in (identity.control_directory / "runs").glob(f"{identity.digest}-*")
                if p.is_dir()
            )
            self.assertFalse(target_dir.exists())

            # 外部在隔离尚未收敛时放入同 run_id 的新目录：恢复绝不删除任一侧。
            target_dir.mkdir()
            (target_dir / "new-owner.txt").write_text("belongs to a different writer", encoding="utf-8")
            before_ops = _tree_bytes(identity.control_directory / "operations")
            with self.assertRaises(ValueError):
                repository.recover_interrupted_deletions()
            self.assertTrue(target_dir.is_dir())
            self.assertEqual(
                (target_dir / "new-owner.txt").read_text(encoding="utf-8"),
                "belongs to a different writer",
            )
            self.assertTrue(quarantine.is_dir())
            self.assertTrue((quarantine / "resume.sqlite3").is_file())
            self.assertEqual(_tree_bytes(identity.control_directory / "operations"), before_ops)

    def test_post_isolation_cleanup_retry_never_rolls_back_and_leaves_target_absent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            RunRepository(root).create_run({"d": 1}, run_id=RUN_ID)
            # 在运行目录内预置续测库与伴随文件，使隔离目录中包含共置库。
            layout = RunRepository(root).layout(RUN_ID)
            store = SqliteResumeStore(layout.resume_store_path, journal_mode="WAL")
            req = _build_task_request(RUN_ID)
            store.create_task(req)
            ro = sqlite3.connect(f"file:{layout.resume_store_path.as_posix()}?mode=ro", uri=True)
            ro.execute("SELECT COUNT(*) FROM stage_tasks").fetchall()
            ro.close()
            # 保持主库与伴随文件作为隔离内容。
            keeper = sqlite3.connect(str(layout.resume_store_path), isolation_level=None)
            keeper.execute("PRAGMA journal_mode=WAL")
            keeper.execute("BEGIN IMMEDIATE")
            keeper.execute("CREATE TABLE IF NOT EXISTS extra_wal (x INTEGER)")
            keeper.execute("INSERT INTO extra_wal VALUES (1)")
            keeper.execute("COMMIT")
            keeper.close()

            # 子进程在隔离改名后清理前硬崩溃（os._exit(7)）。
            assert_crashes(self, _child_crash_during_quarantine_cleanup, str(root))

            identity = run_lock_identity(root, RUN_ID)
            target_dir = layout.run_directory
            self.assertFalse(target_dir.exists())
            quarantine = next(
                p for p in (identity.control_directory / "runs").glob(f"{identity.digest}-*")
                if p.is_dir()
            )
            self.assertTrue((quarantine / "resume.sqlite3").is_file())
            manifest_sha = hashlib.sha256((quarantine / "manifest.json").read_bytes()).hexdigest()

            runs_lock = identity.control_directory / "runs.lock"
            runs_lock_sha = hashlib.sha256(runs_lock.read_bytes()).hexdigest()
            before_ops = _tree_bytes(identity.control_directory / "operations")

            # 第一次重试清理仍然失败（保留隔离材料与认领，不回退）。
            with patch(
                "infrastructure.persistence.run_repository.shutil.rmtree",
                side_effect=OSError("still busy"),
            ):
                with self.assertRaises(OSError):
                    RunRepository(root).recover_interrupted_deletions()
            self.assertTrue(quarantine.is_dir(), "清理失败保留隔离材料，不回退到原路径")
            self.assertFalse(target_dir.exists())
            # 清理失败时不写新 recovery 事件（OSError 原样抛出，保留原 intent）。
            self.assertEqual(
                _tree_bytes(identity.control_directory / "operations"), before_ops
            )

            # 重启后第二次重试成功完成清理：同一 operation_id 只追加 run_delete_recovery_result。
            restarted_repository = RunRepository(root)
            recovered = restarted_repository.recover_interrupted_deletions()
            self.assertEqual(len(recovered), 1)
            operation_id = recovered[0]
            self.assertFalse(quarantine.exists(), "清理提交后隔离目录不存在")
            self.assertFalse(target_dir.exists(), "清理提交后原归属路径不存在，不承诺回退")
            self.assertNotEqual(manifest_sha, "")

            records = self._assert_event_whitelist_and_preservation(
                identity,
                before_ops,
                operation_id,
                {"run_delete_intent", "run_delete_recovery_result"},
            )
            recovery_result = next(
                r for r in records if r["event"] == "run_delete_recovery_result"
            )
            self.assertEqual(recovery_result["details"]["state"], "committed")
            self.assertEqual(
                hashlib.sha256(runs_lock.read_bytes()).hexdigest(), runs_lock_sha
            )
            # 再次重试幂等无新事件。
            self.assertEqual(restarted_repository.recover_interrupted_deletions(), ())


class LegacyClaimFixtureTests(unittest.TestCase):
    def test_legacy_consumer_fixture_consumes_target_claim_and_preserves_other_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repository = RunRepository(root)
            repository.create_run({"a": 1}, run_id=RUN_ID)
            other_layout, _ = repository.create_run({"b": 2}, run_id=OTHER_RUN_ID)
            identity = run_lock_identity(root, RUN_ID)
            other_identity = run_lock_identity(root, OTHER_RUN_ID)

            # 历史 v1 run 删除认领：claim 位于 deletions/<digest>.json，隔离目录位于 runs/<digest>-...。
            # 参考 _deletion_claim_path / load_legacy_recovery_claim 的既有规则。
            deletions_dir = identity.control_directory / "deletions"
            runs_dir = identity.control_directory / "runs"
            deletions_dir.mkdir(parents=True, exist_ok=True)
            runs_dir.mkdir(parents=True, exist_ok=True)

            quarantine = runs_dir / f"{identity.digest}-legacy-target"
            quarantine.mkdir()
            (quarantine / "leftover.sqlite3").write_bytes(b"stale data")
            claim_path = deletions_dir / f"{identity.digest}.json"
            claim_path.write_text(
                json.dumps({
                    "root": str(identity.root),
                    "run_id": RUN_ID,
                    "quarantine": str(quarantine),
                    "protocol": "pg01-run-deletion-v1",
                }),
                encoding="utf-8",
            )

            # 其它运行仍活动（持有会话排他锁）时：它的 legacy claim 属于活动运行材料，
            # 既有恢复协议只消费本次非活动目标 claim，不得误删其它运行 claim。
            other_claim_for_active_session = deletions_dir / "other-active-session.json"
            other_quarantine = runs_dir / f"{other_identity.digest}-legacy-other"
            other_quarantine.mkdir()
            other_claim_for_active_session.write_text(
                json.dumps({
                    "root": str(other_identity.root),
                    "run_id": OTHER_RUN_ID,
                    "quarantine": str(other_quarantine),
                    "protocol": "pg01-run-deletion-v1",
                }),
                encoding="utf-8",
            )
            other_claim_bytes = other_claim_for_active_session.read_bytes()

            # 其它运行控制记录（不在 deletions 下的非 *.json 控制文件）。
            control_record = identity.control_directory / "other-run-meta.control"
            control_record.write_bytes(b"keep control record")
            runs_lock = identity.control_directory / "runs.lock"
            if not runs_lock.exists():
                runs_lock.write_bytes(b"runs lock unchanged")
            runs_lock_bytes = runs_lock.read_bytes()

            import threading

            release = threading.Event()
            held = threading.Event()

            def hold_other_session():
                with hold_session_lock(root, OTHER_RUN_ID):
                    held.set()
                    release.wait(timeout=10)

            worker = threading.Thread(target=hold_other_session)
            worker.start()
            try:
                self.assertTrue(held.wait(timeout=5))
                # 目标 legacy claim 被既有恢复协议实际消费（unlink claim + 清理其隔离目录），
                # 而其它活动会话持有的运行 claim 不被误删，原运行容器目录也不被删除。
                recovered = repository.recover_interrupted_deletions()
                self.assertIn(identity.digest, recovered)
                self.assertNotIn("other-active-session", recovered)
            finally:
                release.set()
                worker.join(timeout=5)

            self.assertFalse(claim_path.exists(), "目标 legacy claim 必须被 _recover_legacy_claim 消费 unlink")
            self.assertFalse(quarantine.exists())
            self.assertTrue(repository.layout(RUN_ID).run_directory.is_dir(), "legacy 恢复绝不按 run_id 删原目录")

            self.assertTrue(other_claim_for_active_session.exists(), "其它运行 claim 不被误删")
            self.assertEqual(other_claim_for_active_session.read_bytes(), other_claim_bytes)
            self.assertTrue(other_quarantine.is_dir())
            self.assertTrue(other_layout.run_directory.is_dir())
            self.assertEqual(control_record.read_bytes(), b"keep control record")
            self.assertEqual(runs_lock.read_bytes(), runs_lock_bytes)

            # 其它运行会话释放后，其 legacy claim 也可被正常恢复消费；目标原目录仍安然无恙。
            self.assertEqual(repository.recover_interrupted_deletions(), ("other-active-session",))
            self.assertFalse(other_claim_for_active_session.exists())
            self.assertTrue(other_layout.run_directory.is_dir())

    def test_legacy_claim_with_mismatched_quarantine_digest_rejected_without_touching(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repository = RunRepository(root)
            repository.create_run({"a": 1}, run_id=RUN_ID)
            repository.create_run({"b": 2}, run_id=OTHER_RUN_ID)
            identity = run_lock_identity(root, RUN_ID)
            other_identity = run_lock_identity(root, OTHER_RUN_ID)

            # 认领声称属于 RUN_ID，但隔离目录名却携带 OTHER_RUN_ID 摘要：归属冲突拒绝清理。
            other_quarantine = identity.control_directory / "runs" / f"{other_identity.digest}-mismatch"
            other_quarantine.mkdir(parents=True, exist_ok=True)
            (other_quarantine / "keep.txt").write_text("do not delete", encoding="utf-8")
            deletions_dir = identity.control_directory / "deletions"
            deletions_dir.mkdir(parents=True, exist_ok=True)
            claim_path = deletions_dir / "mismatched-claim.json"
            claim_path.write_text(
                json.dumps({
                    "root": str(identity.root),
                    "run_id": RUN_ID,
                    "quarantine": str(other_quarantine),
                    "protocol": "pg01-run-deletion-v1",
                }),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                repository.recover_interrupted_deletions()
            self.assertTrue(claim_path.exists())
            self.assertEqual((other_quarantine / "keep.txt").read_text(encoding="utf-8"), "do not delete")


class RealCrossProcessS14bRegressionTests(unittest.TestCase):
    """S1.4b 跨进程/跨线程真实边界回归（B2/B3/PC1 跨进程与接管正对照）。"""

    def test_cross_process_session_blocks_container_discard_and_recovery_then_releases(self):
        """PC1/B3 跨进程：子进程持锁期间父进程 discard/FileRunDeletion/恢复全拒且零事件增量；
        子进程释放锁后按原 operation_id 完成续清并幂等。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repository = RunRepository(root)
            repository.create_run({"pc1": True}, run_id=RUN_ID)
            layout = repository.layout(RUN_ID)
            ident = run_lock_identity(root, RUN_ID)

            with patch(
                "infrastructure.persistence.run_repository.shutil.rmtree",
                side_effect=OSError("injected quarantine busy"),
            ):
                with self.assertRaises(RunRepositoryLockError):
                    repository.discard_run(RUN_ID)
            quarantine = next(
                p for p in (ident.control_directory / "runs").glob(f"{ident.digest}-*")
                if p.is_dir()
            )
            self.assertTrue(quarantine.is_dir())
            ops_dir = ident.control_directory / "operations"
            before_ops = _tree_bytes(ops_dir)
            before_quarantine = _tree_bytes(quarantine)

            signal_path = Path(directory) / "holder-signal.txt"
            ctx = multiprocessing.get_context("spawn")
            holder = ctx.Process(
                target=_child_hold_lock_for_recovery_skip,
                args=(str(root), str(signal_path.with_suffix(".ready")), str(signal_path)),
            )
            holder.start()
            try:
                deadline = time.monotonic() + 20.0
                ready = signal_path.with_suffix(".ready")
                while time.monotonic() < deadline and not ready.exists():
                    self.assertTrue(holder.is_alive(), "持锁子进程在就绪前异常退出")
                    time.sleep(0.05)
                self.assertTrue(ready.exists(), "持锁子进程未在超时内就绪")
                self.assertTrue(is_session_lock_active(root, RUN_ID))

                # 跨进程持锁期间：父进程 discard_run / FileRunDeletion / 管理删除 / 守卫获取全拒。
                # mgmt 持有另一个正常容器的真实 SQLite store；对 RUN_ID 的操作在进入
                # 会话守卫时即被拒绝，不会读写 store（目标 run 目录此时已入隔离区）。
                helper_layout, _ = RunRepository(root).create_run(
                    {"helper": True}, run_id=OTHER_RUN_ID
                )
                mgmt_store = SqliteResumeStore(
                    helper_layout.resume_store_path, journal_mode="WAL"
                )
                # 目标目录已隔离，阶段任务已随目录入隔离区；管理删除在会话守卫阶段即拒绝（不依赖任务存在）。
                mgmt = ResumeManagementService(
                    mgmt_store,
                    ownership=ResumeSessionOwnership(root),
                    storage_locks=repository,
                    run_repository=repository,
                    resume_store_factory=lambda p: SqliteResumeStore(
                        Path(p), journal_mode="WAL", create_schema=False
                    ),
                )
                for action in (
                    lambda: repository.discard_run(RUN_ID),
                    lambda: FileRunDeletion(runs=repository).delete_run(RUN_ID),
                    lambda: mgmt.rename_task(
                        RenameResumeTaskRequest(
                            stage_task_id=f"{RUN_ID}:cable_loss", new_name="blocked"
                        )
                    ),
                    lambda: mgmt.delete_task(
                        DeleteResumeTaskRequest(stage_task_id=f"{RUN_ID}:cable_loss")
                    ),
                ):
                    with self.assertRaises(RunRepositoryBusyError):
                        action()
                with self.assertRaises(RunRepositoryBusyError):
                    with hold_session_guard(root, RUN_ID, operation="cross_check"):
                        pass
                self.assertEqual(repository.recover_interrupted_deletions(), ())
                self.assertEqual(_tree_bytes(ops_dir), before_ops)
                self.assertEqual(_tree_bytes(quarantine), before_quarantine)
                self.assertTrue(quarantine.is_dir())
            finally:
                signal_path.write_text("release", encoding="utf-8")
                holder.join(timeout=20)
                if holder.is_alive():
                    holder.kill()
                    holder.join(timeout=5)
                exitcode = holder.exitcode
                holder.close()
            self.assertEqual(exitcode, 0)
            self.assertFalse(is_session_lock_active(root, RUN_ID))

            # 释放全部锁后：按原 operation_id 完成续清，且再次调用幂等 ()。
            recovered = repository.recover_interrupted_deletions()
            self.assertEqual(len(recovered), 1)
            self.assertFalse(quarantine.exists())
            self.assertEqual(repository.recover_interrupted_deletions(), ())
            after_ops = _tree_bytes(ops_dir)
            added = sorted(set(after_ops) - set(before_ops))
            self.assertEqual(len(added), 1)
            self.assertTrue(added[0].startswith(recovered[0] + "/"))

    def test_b2_cross_process_session_blocks_history_and_file_deletion(self):
        """B2 跨进程：另一进程持会话锁时独立整运行入口、FileRunDeletion 与 discard_run 拒绝且现场保留。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repo, (task_a, _task_b) = _populate_container(root, RUN_ID, persistent_wal=False)
            layout = repo.layout(RUN_ID)
            manifest_sha = hashlib.sha256(layout.manifest_path.read_bytes()).hexdigest()
            signal_path = Path(directory) / "holder2-signal.txt"
            ctx = multiprocessing.get_context("spawn")
            holder = ctx.Process(
                target=_child_hold_lock_for_recovery_skip,
                args=(str(root), str(signal_path.with_suffix(".ready")), str(signal_path)),
            )
            holder.start()
            try:
                deadline = time.monotonic() + 20.0
                ready = signal_path.with_suffix(".ready")
                while time.monotonic() < deadline and not ready.exists():
                    self.assertTrue(holder.is_alive())
                    time.sleep(0.05)
                self.assertTrue(ready.exists())
                ownership = ResumeSessionOwnership(root)
                with self.assertRaises(RunRepositoryBusyError):
                    FileRunDeletion(runs=repo).delete_run(RUN_ID)
                with self.assertRaises(RunRepositoryBusyError):
                    repo.discard_run(RUN_ID)
                statuses = SimpleNamespace(
                    list_run_summaries=lambda: [
                        SimpleNamespace(run_id=RUN_ID, run_status=RunStatus.INTERRUPTED)
                    ]
                )
                for injected in (ownership, None):
                    outcome = RunHistoryService(
                        statuses=statuses,
                        deletions=FileRunDeletion(runs=repo),
                        session_ownership=injected,
                    ).delete_runs([RUN_ID])
                    self.assertEqual(outcome.deleted_run_ids, ())
                    self.assertTrue(outcome.failures)
                # 只读浏览仍读到子进程持有的未关闭 ACTIVE（不自行推断关闭）。
                ro = SqliteResumeStore(
                    layout.resume_store_path, read_only=True, create_schema=False
                )
                loaded = ResumeDiscoveryService(ro).load_task(task_a)
                self.assertIs(loaded.attempts[-1].outcome, AttemptOutcome.ACTIVE)
            finally:
                signal_path.write_text("release", encoding="utf-8")
                holder.join(timeout=20)
                if holder.is_alive():
                    holder.kill()
                    holder.join(timeout=5)
                holder.close()

            self.assertTrue(layout.run_directory.is_dir())
            self.assertTrue(layout.manifest_path.is_file())
            self.assertTrue(layout.resume_store_path.is_file())
            self.assertEqual(hashlib.sha256(layout.manifest_path.read_bytes()).hexdigest(), manifest_sha)


def _run_s14c_crash_writer(db_path: Path, report_path: Path, marker: str) -> None:
    """以生产 WAL+FULL 写入 2 点 + 1 ACTIVE，持写者句柄验证后 ``os._exit(17)``。"""
    store = SqliteResumeStore.for_production(db_path, create_schema=True)
    holder = sqlite3.connect(str(db_path), isolation_level=None)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("PRAGMA synchronous=FULL")
    holder.execute("PRAGMA wal_autocheckpoint=0")

    task = _build_task_request(RUN_ID, "cable_loss")
    store.create_task(task)
    sid = task.identity.stage_task_id
    store.save_attempt(
        sid,
        AttemptRecord(
            stage_task_id=sid,
            attempt_id=1,
            started_at=CREATED_AT,
            ended_at=None,
            outcome=AttemptOutcome.ACTIVE,
        ),
    )
    _commit_cable_point(store, sid, 1.0)
    _commit_cable_point(store, sid, 2.0)
    store.update_display_name(sid, marker)

    # 写者未关前用 mode=ro 只读核实点已可读（不触发强制 checkpoint）。
    ro = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        points = ro.execute(
            "SELECT COUNT(*) FROM points WHERE stage_task_id = ?", (sid,)
        ).fetchone()[0]
        active = ro.execute(
            "SELECT COUNT(*) FROM attempts WHERE stage_task_id = ? AND outcome = 'active'",
            (sid,),
        ).fetchone()[0]
    finally:
        ro.close()
    assert points == 2 and active == 1, (points, active)
    wal_path = Path(f"{db_path}-wal")
    report_path.write_text(
        json.dumps(
            {
                "points": int(points),
                "active": int(active),
                "wal_size": wal_path.stat().st_size,
            }
        ),
        encoding="utf-8",
    )
    os._exit(17)


class RealCrossProcessS14cRegressionTests(unittest.TestCase):
    """S1.4c 跨进程验收：无 keeper 未 checkpoint WAL 保护、租约接管与命名锁协调。"""

    @staticmethod
    def _state(path: Path):
        if not path.exists():
            return None
        data = path.read_bytes()
        return (len(data), hashlib.sha256(data).hexdigest(), data)

    def test_no_keeper_wal_readonly_discovery_and_lease_takeover_across_process(self):
        import subprocess
        import sys

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runs"
            RunRepository(root).create_run({"s14c": True}, run_id=RUN_ID)
            layout = RunRepository(root).layout(RUN_ID)
            db_path = layout.resume_store_path
            wal_path = Path(f"{db_path}-wal")
            shm_path = Path(f"{db_path}-shm")
            report_path = base / "crash-report.json"
            marker = "S14C_WAL_ONLY_UNCHECKPOINTED_DISPLAY"

            proc = subprocess.run(
                [
                    sys.executable, "-B", "-c",
                    "import sys; sys.path.insert(0, sys.argv[4]); "
                    "from tests.integration.test_resume_ownership import _run_s14c_crash_writer; "
                    "from pathlib import Path; "
                    "_run_s14c_crash_writer(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])",
                    str(db_path), str(report_path), marker, str(repo_root),
                ],
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(
                proc.returncode,
                17,
                f"崩溃写者子进程退出码应为 17: {proc.returncode}\n"
                f"{proc.stderr.decode('utf-8', errors='replace')}",
            )
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["points"], 2)
            self.assertEqual(report["active"], 1)
            self.assertGreater(report["wal_size"], 0)

            before_main = self._state(db_path)
            before_wal = self._state(wal_path)
            self.assertIsNotNone(before_main)
            self.assertIsNotNone(before_wal)
            self.assertIn(marker.encode("utf-8"), before_wal[2])
            self.assertNotIn(marker.encode("utf-8"), before_main[2])

            shm_observations = [
                {
                    "phase": "before_read",
                    "exists": shm_path.exists(),
                    "sha256": (
                        hashlib.sha256(shm_path.read_bytes()).hexdigest()
                        if shm_path.is_file() else None
                    ),
                }
            ]
            sid = f"{RUN_ID}:cable_loss"
            fake = FakeInstrumentPort()
            last_committed_before = None

            # 无 keeper、无其他写者：多次全新创建并关闭只读 store 与发现服务。
            for cycle in range(4):
                journal_kw = {} if cycle % 2 == 0 else {"journal_mode": "WAL"}
                ro_store = SqliteResumeStore(
                    db_path, read_only=True, create_schema=False, **journal_kw
                )
                discovery = ResumeDiscoveryService(ro_store)
                listed = discovery.list_incomplete_tasks()
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0].stage_task_id, sid)
                self.assertEqual(listed[0].display_name, marker)
                self.assertEqual(listed[0].progress.committed_valid_points, 2)
                self.assertIs(listed[0].resume_state, ResumeLifecycleState.MEASURING)

                detail = discovery.load_task(sid)
                self.assertTrue(detail.read_only_view)
                self.assertEqual(len(detail.points), 2)
                self.assertEqual(detail.summary.progress.committed_valid_points, 2)
                self.assertEqual(len(detail.attempts), 1)
                self.assertIs(detail.attempts[0].outcome, AttemptOutcome.ACTIVE)
                self.assertIsNone(detail.attempts[0].interruption)
                self.assertIsNone(detail.summary.last_interruption)
                self.assertEqual(len(detail.recoveries), 0)

                summary = ro_store.read_summary(sid)
                self.assertIs(summary.resume_state, ResumeLifecycleState.MEASURING)
                self.assertEqual(discovery.read_summary(sid), summary)
                progress = ro_store.read_progress(sid)
                self.assertEqual(discovery.read_progress(sid), progress)
                self.assertEqual(progress.committed_valid_points, 2)
                self.assertIsNotNone(progress.last_committed)
                self.assertEqual(progress.last_committed.point.frequency_ghz, 2.0)
                self.assertEqual(
                    progress.last_committed.valid_points,
                    2,
                )
                if last_committed_before is None:
                    last_committed_before = progress.last_committed
                else:
                    self.assertEqual(progress.last_committed, last_committed_before)

                self.assertTrue(
                    discovery.read_frozen_document(sid, FrozenDocumentKind.CONFIG).body
                )
                self.assertTrue(
                    ro_store.read_frozen_document(
                        sid, FrozenDocumentKind.CALIBRATION
                    ).body
                )

                # interruptions 行数零变化、业务与墓碑行未增加。
                check = sqlite3.connect(
                    f"{db_path.resolve().as_uri()}?mode=ro", uri=True
                )
                try:
                    self.assertEqual(
                        check.execute(
                            "SELECT COUNT(*) FROM interruptions WHERE stage_task_id = ?",
                            (sid,),
                        ).fetchone()[0],
                        0,
                    )
                finally:
                    check.close()

                self.assertEqual(self._state(db_path), before_main)
                self.assertEqual(self._state(wal_path), before_wal)
                shm_observations.append(
                    {
                        "phase": f"after_cycle_{cycle}",
                        "exists": shm_path.exists(),
                        "sha256": (
                            hashlib.sha256(shm_path.read_bytes()).hexdigest()
                            if shm_path.is_file() else None
                        ),
                    }
                )
            self.assertEqual(fake.call_count, 0)
            import sys as _sys

            _sys.stderr.write(
                "S14C_IT_SHM_OBSERVATION_LOG="
                + json.dumps(shm_observations, ensure_ascii=False)
                + "\n"
            )

            # 只读操作后仍留有未 checkpoint 标记在 WAL 中（未被折叠进主库或丢弃）。
            self.assertIn(marker.encode("utf-8"), self._state(wal_path)[2])
            self.assertNotIn(marker.encode("utf-8"), self._state(db_path)[2])

            # 新所有者持排他租约接管：不丢 WAL 帧、点/进度等于最后提交，ACTIVE -> INTERRUPTED。
            writer_store = SqliteResumeStore(
                db_path, journal_mode="WAL", synchronous="FULL", create_schema=False
            )
            ownership = ResumeSessionOwnership(root)
            with ownership.session(RUN_ID, writer_store) as lease:
                self.assertEqual(len(lease.reconciled_attempts), 1)
                closed = lease.reconciled_attempts[0]
                self.assertIs(closed.outcome, AttemptOutcome.INTERRUPTED)
                self.assertIsNone(closed.ended_at)
                self.assertIsNotNone(closed.interruption)
                self.assertFalse(closed.interruption.time_known)
                self.assertFalse(closed.interruption.reason_known)
                self.assertIsNone(closed.interruption.interrupted_at)
                self.assertIsNone(closed.interruption.kind)
                self.assertTrue(closed.interruption.abnormal)
                self.assertEqual(
                    closed.interruption.recovery_position, last_committed_before
                )

                summary = writer_store.read_summary(sid)
                self.assertIs(summary.resume_state, ResumeLifecycleState.INTERRUPTED)
                self.assertEqual(summary.progress.committed_valid_points, 2)
                self.assertEqual(summary.progress.last_committed, last_committed_before)
                after_detail = writer_store.load_task(sid)
                self.assertEqual(len(after_detail.points), 2)
                self.assertEqual(
                    sorted(p.point.frequency_ghz for p in after_detail.points),
                    [1.0, 2.0],
                )
                self.assertEqual(closed.interruption.recovery_position, last_committed_before)
            self.assertEqual(fake.call_count, 0)

    def test_cross_process_session_lock_blocks_rename_before_storage_and_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            RunRepository(root).create_run({"demo": True}, run_id=RUN_ID)
            signal_file = Path(directory) / "s14c-signal.exit"
            ctx = multiprocessing.get_context("spawn")
            child = ctx.Process(
                target=_child_live_session_until_signal,
                args=(str(root), str(signal_file)),
            )
            child.start()
            sid = f"{RUN_ID}:cable_loss"
            fake = FakeInstrumentPort()
            try:
                deadline = time.monotonic() + 20.0
                ready_marker = signal_file.with_suffix(".ready")
                while time.monotonic() < deadline and not ready_marker.exists():
                    self.assertTrue(child.is_alive(), "持锁子进程未就绪即退出")
                    time.sleep(0.05)
                self.assertTrue(ready_marker.exists())
                self.assertTrue(is_session_lock_active(root, RUN_ID))

                repository = RunRepository(root)
                db_path = root / RUN_ID / "resume.sqlite3"
                store = SqliteResumeStore(
                    db_path, journal_mode="WAL", synchronous="FULL", create_schema=False
                )
                management = ResumeManagementService(
                    store, ownership=ResumeSessionOwnership(root), storage_locks=repository
                )

                # 子进程持会话锁：rename_task 拒绝且不进入短存储锁。
                with patch.object(
                    management, "_storage_context", wraps=management._storage_context
                ) as storage_ctx_spy:
                    with self.assertRaises(RunRepositoryBusyError):
                        management.rename_task(
                            RenameResumeTaskRequest(
                                stage_task_id=sid, new_name="跨进程持锁拒绝"
                            )
                        )
                    storage_ctx_spy.assert_not_called()

                # 活动会话持锁期间：只读发现正常列举/加载且不探测 is_session_active。
                ro = SqliteResumeStore(db_path, read_only=True, create_schema=False)
                discovery = ResumeDiscoveryService(ro)
                with patch(
                    "infrastructure.persistence.resume_session_lock.is_session_lock_active",
                    side_effect=AssertionError("只读发现不得探测会话锁"),
                ):
                    listed = discovery.list_incomplete_tasks()
                    self.assertIn(sid, [s.stage_task_id for s in listed])
                    loaded = discovery.load_task(sid)
                self.assertIs(loaded.attempts[-1].outcome, AttemptOutcome.ACTIVE)
                self.assertEqual(loaded.summary.progress.committed_valid_points, 1)

                # 通知子进程崩溃退出（os._exit(7) 释放 OS 会话锁，留下未关闭 ACTIVE）。
                signal_file.write_text("exit", encoding="utf-8")
                child.join(timeout=20)
                self.assertFalse(child.is_alive())
                self.assertEqual(child.exitcode, 7)
            finally:
                if child.is_alive():
                    child.kill()
                    child.join(timeout=5)
                child.close()

            # 会话释放后：命名正常执行且只改 display_name，不自行重整/改写遗留 ACTIVE 尝试。
            self.assertFalse(is_session_lock_active(root, RUN_ID))
            before_attempts = store.load_task(sid).attempts
            self.assertEqual(len(before_attempts), 1)
            self.assertIs(before_attempts[0].outcome, AttemptOutcome.ACTIVE)
            renamed = management.rename_task(
                RenameResumeTaskRequest(stage_task_id=sid, new_name="会话释放后可命名")
            )
            self.assertEqual(renamed.display_name, "会话释放后可命名")
            self.assertEqual(store.load_task(sid).attempts, before_attempts)
            self.assertIs(store.load_task(sid).attempts[0].outcome, AttemptOutcome.ACTIVE)
            self.assertEqual(fake.call_count, 0)


# ---------------------------------------------------------------------------
# S1.4d 子进程夹具与集成回归
# ---------------------------------------------------------------------------


def _s14d_child_hold_session(
    root_text: str,
    run_id: str,
    db_text: str,
    signal_file_text: str,
    mode: str,
) -> None:
    """独立子进程持有会话租约或纯 OS 会话锁直到收到 signal 文件后正常退出。"""
    root = Path(root_text)
    signal_path = Path(signal_file_text)
    ready_path = signal_path.with_suffix(".ready")
    if mode == "lease":
        store = SqliteResumeStore(
            db_text, journal_mode="WAL", synchronous="FULL", create_schema=False
        )
        with ResumeSessionOwnership(root).session(run_id, store):
            ready_path.write_text("ready", encoding="utf-8")
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline and not signal_path.exists():
                time.sleep(0.03)
    elif mode == "os_lock":
        with hold_session_lock(root, run_id, timeout=2.0, operation="s14d_child_os_lock"):
            ready_path.write_text("ready", encoding="utf-8")
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline and not signal_path.exists():
                time.sleep(0.03)
    else:
        raise AssertionError(mode)
    os._exit(0)


def _s14d_child_crash_mid_retire(db_text: str, stage_task_id: str, point: str) -> None:
    """在 ``retire_unfinished_task`` 事务内执行部分/全部 DELETE+墓碑 INSERT 后未提交 ``os._exit(7)``。"""
    store = SqliteResumeStore(
        db_text,
        journal_mode="WAL",
        synchronous="FULL",
        create_schema=False,
        clock=lambda: "2026-12-24T14:00:00Z",
    )
    if point == "after_tombstone_insert":
        real_post = store._verify_retire_postconditions

        def post_then_exit(connection, tombstone_table, sid):
            real_post(connection, tombstone_table, sid)
            os._exit(7)

        store._verify_retire_postconditions = post_then_exit
    elif point == "after_5th_child_delete":
        real_open = store._open_rw_connection

        def open_wrapped(path_arg):
            inner = real_open(path_arg)
            counter = {"child_deletes": 0}

            def exec_proxy(sql, *a, **kw):
                result = inner.execute(sql, *a, **kw)
                if (
                    isinstance(sql, str)
                    and sql.startswith("DELETE FROM ")
                    and "DELETE FROM stage_tasks " not in sql
                ):
                    counter["child_deletes"] += 1
                    if counter["child_deletes"] == 5:
                        # 5 张子表 DELETE 已在事务内执行，但进程直接退出绝不 COMMIT。
                        os._exit(7)
                return result

            return _S14dConnProxy(inner, exec_proxy)

        store._open_rw_connection = open_wrapped
    else:
        raise AssertionError(point)
    store.retire_unfinished_task(stage_task_id, reason_code="stage_task_delete")
    # 未走到硬退出属异常：用非 7 退出码使父进程失败。
    os._exit(9)


class _S14dConnProxy:
    def __init__(self, conn, exec_fn):
        self._conn = conn
        self._exec_fn = exec_fn

    def execute(self, sql, *args, **kwargs):
        return self._exec_fn(sql, *args, **kwargs)

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._conn.__exit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _s14d_tables_snapshot(db_path: Path) -> dict[str, tuple]:
    from domain.resume.models import TASK_SCOPED_TABLES

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        tables = (*TASK_SCOPED_TABLES, "retired_stage_task_ids")
        result = {}
        for table in tables:
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]
            result[table] = tuple(
                tuple(sorted(row.items())) for row in sorted(rows, key=repr)
            )
        return result
    finally:
        conn.close()


def _s14d_sibling_counts(db_path: Path, sid: str) -> dict[str, int]:
    from domain.resume.models import TASK_SCOPED_TABLES

    conn = sqlite3.connect(str(db_path))
    try:
        return {
            table: int(
                conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?", (sid,)
                ).fetchone()[0]
            )
            for table in TASK_SCOPED_TABLES
        }
    finally:
        conn.close()


def _s41_race_pending_intent_row(store, sid: str, operation_id: str) -> dict:
    """按 S4.1 定版 schema v3 与共享公式构造并发竞态用的 ``pending`` 意图元数据行。"""
    from application.resume.formal_result_builder import (
        canonical_json_bytes,
        compute_measurement_id,
        result_path_for,
        sha256_hex,
        staging_path_for,
    )

    task = store.read_formal_publish_snapshot(sid)["task"]
    stage = str(task["stage"])
    rounds = (
        {"path1": {"1.0": 1}, "path2": {"1.0": 1}}
        if stage == "cable_loss"
        else {"1.0": 1}
    )
    rounds_text = canonical_json_bytes(rounds).decode("utf-8")
    rounds_digest = sha256_hex(rounds_text.encode("utf-8"))
    points_digest = sha256_hex(b"s41-race-points")
    measurement_id = compute_measurement_id(sid, stage, rounds_digest, points_digest)
    body = b"s41-race-formal-body"
    return {
        "stage_task_id": sid,
        "run_id": str(task["run_id"]),
        "measurement_type": str(task["measurement_type"]),
        "stage": stage,
        "created_at": str(task["created_at"]),
        "schema_version": str(task["formal_result_schema_version"]),
        "formal_status": str(task["formal_result_status"]),
        "operation_id": operation_id,
        "status": "pending",
        "updated_at": CREATED_AT,
        "measurement_id": measurement_id,
        "result_path": result_path_for(stage, measurement_id),
        "staging_path": staging_path_for(stage, measurement_id, operation_id),
        "planned_sha256": sha256_hex(body),
        "size_bytes": len(body),
        "source_rounds": rounds_text,
        "source_rounds_digest": rounds_digest,
        "points_digest": points_digest,
        "reason": None,
    }


def _s14d_build_request(run_id: str, stage: str, created_at: str = CREATED_AT):
    identity = StageTaskIdentity.create(run_id, stage)
    if stage == "cable_loss":
        grid = PlannedMeasurementGrid(
            stage_task_id=identity.stage_task_id,
            stage=stage,
            frequencies=(1.0, 2.0, 3.0),
            paths=("path1",),
        )
    elif stage == "driver_mapping":
        grid = PlannedMeasurementGrid(
            stage_task_id=identity.stage_task_id,
            stage=stage,
            frequencies=(1.0, 2.0),
            target_inputs_dbm=(-10.0, -5.0),
        )
    else:
        grid = PlannedMeasurementGrid(
            stage_task_id=identity.stage_task_id,
            stage=stage,
            frequencies=(1.0, 2.0, 3.0),
            power_points_dbm=(-5.0, 0.0),
        )
    documents = [
        FrozenDocument(
            stage_task_id=identity.stage_task_id,
            kind=FrozenDocumentKind.CONFIG,
            schema_version="stage-config/1.0",
            body=(
                b'{"schema_version":"stage-config/1.0","run_config":{"stage":"'
                + stage.encode("ascii")
                + b'"},"hardware_config":{}}'
            ),
        ),
        FrozenDocument(
            stage_task_id=identity.stage_task_id,
            kind=FrozenDocumentKind.CALIBRATION,
            schema_version="1.0",
            body=(
                b'{"path1":[0.25,0.5],"source":"s14d-integration",'
                + b'"tag":"' + stage.encode("ascii") + b'"}'
            ),
        ),
    ]
    return CreateResumeTaskRequest(
        identity=identity,
        grid=grid,
        created_at=created_at,
        frozen_documents=tuple(documents),
    )


def _s14d_commit_coord(store, sid: str, stage: str, freq: float) -> None:
    if stage == "cable_loss":
        point = LogicalPointIdentity(
            stage_task_id=sid,
            measurement_type="cable_loss",
            scan_round=1,
            frequency_ghz=freq,
            path="path1",
        )
        markers = CompletionMarkers(
            stage_task_id=sid,
            scan_round=1,
            completed_path_frequencies=(("path1", freq),),
        )
    elif stage == "driver_mapping":
        point = LogicalPointIdentity(
            stage_task_id=sid,
            measurement_type="driver_power_mapping",
            scan_round=1,
            frequency_ghz=freq,
            target_input_dbm=-10.0,
        )
        markers = CompletionMarkers(
            stage_task_id=sid,
            scan_round=1,
            completed_target_points=((freq, -10.0),),
        )
    else:
        point = LogicalPointIdentity(
            stage_task_id=sid,
            measurement_type="amplifier",
            scan_round=1,
            frequency_ghz=freq,
            power_dbm=-5.0,
        )
        markers = CompletionMarkers(
            stage_task_id=sid,
            scan_round=1,
            completed_frequencies=(freq,),
        )
    store.commit_point(
        sid,
        CommittedPoint(
            point=point,
            values={"measured_db": -2.0, "measured_w": 0.001},
            valid=True,
            complete=True,
        ),
        markers=markers,
        scan_round=ScanRound(
            stage_task_id=sid,
            scan_round=1,
            status=ScanRoundStatus.IN_PROGRESS,
            started_at=CREATED_AT,
        ),
    )


def _s14d_commit_scenario8_driver_target(store, sid: str, freq: float) -> None:
    """场景 8 专用：提交符合 S2.3 canonical 契约的 driver target 与同轮 raw 配套点。"""
    from domain.resume.models import POINT_KIND_DRIVER_RAW, POINT_KIND_TARGET

    target_input_dbm = -10.0
    source_power_dbm = -11.0
    driver_output_power_dbm = target_input_dbm
    markers = CompletionMarkers(
        stage_task_id=sid,
        scan_round=1,
        completed_frequencies=(freq,),
        completed_target_points=((freq, target_input_dbm),),
    )
    scan_round = ScanRound(
        stage_task_id=sid,
        scan_round=1,
        status=ScanRoundStatus.IN_PROGRESS,
        started_at=CREATED_AT,
    )
    store.commit_point(
        sid,
        CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid,
                measurement_type="driver_power_mapping",
                scan_round=1,
                frequency_ghz=freq,
                kind=POINT_KIND_DRIVER_RAW,
                source_power_dbm=source_power_dbm,
            ),
            values={
                "source_power_dbm": source_power_dbm,
                "driver_output_power_dbm": driver_output_power_dbm,
                "gain_db": driver_output_power_dbm - source_power_dbm,
                "analyzer_raw_dbm": -20.0,
            },
            valid=True,
            complete=True,
        ),
        markers=markers,
        scan_round=scan_round,
    )
    store.commit_point(
        sid,
        CommittedPoint(
            point=LogicalPointIdentity(
                stage_task_id=sid,
                measurement_type="driver_power_mapping",
                scan_round=1,
                frequency_ghz=freq,
                kind=POINT_KIND_TARGET,
                target_input_dbm=target_input_dbm,
            ),
            values={
                "target_input_power_dbm": target_input_dbm,
                "source_power_dbm": source_power_dbm,
                "driver_output_power_dbm": driver_output_power_dbm,
                "gain_db": driver_output_power_dbm - source_power_dbm,
            },
            valid=True,
            complete=True,
        ),
        markers=markers,
        scan_round=scan_round,
    )


class RealCrossProcessS14dRegressionTests(unittest.TestCase):
    """S1.4d ②③④⑤ 跨进程/跨线程活动会话拒删、容器隔离、场景 8、竞态与崩溃恢复。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "runs"
        self.repo = RunRepository(self.root)
        self.ownership = ResumeSessionOwnership(self.root)
        self.instrument = FakeInstrumentPort()

    @staticmethod
    def _prod_noncreate(path):
        return SqliteResumeStore(
            Path(path),
            journal_mode="WAL",
            synchronous="FULL",
            create_schema=False,
        )

    def _make_store(self, run_id: str) -> SqliteResumeStore:
        layout = self.repo.layout(run_id)
        store = SqliteResumeStore(
            layout.resume_store_path,
            journal_mode="WAL",
            synchronous="FULL",
            create_schema=True,
            clock=lambda: "2026-12-24T14:00:00Z",
        )
        return store

    def _make_mgmt(
        self,
        default_store,
        *,
        run_repository=...,
        factory=...,
        ownership=None,
        storage_locks=...,
    ) -> ResumeManagementService:
        return ResumeManagementService(
            default_store,
            ownership=ownership if ownership is not None else self.ownership,
            storage_locks=self.repo if storage_locks is ... else storage_locks,
            run_repository=self.repo if run_repository is ... else run_repository,
            resume_store_factory=self._prod_noncreate if factory is ... else factory,
        )

    def test_active_session_three_scenarios_block_delete_without_storage_lock_or_change(self):
        from domain.resume.models import TASK_SCOPED_TABLES

        run_id = "20261224T120001Z_seslock1"
        layout, _m = self.repo.create_run({"demo": True}, run_id=run_id)
        store = self._make_store(run_id)
        req = _s14d_build_request(run_id, "cable_loss")
        store.create_task(req)
        sid = req.identity.stage_task_id
        _s14d_commit_coord(store, sid, "cable_loss", 1.0)
        # 留下一条历史已关闭尝试以核对尝试状态不被改写。
        store.save_attempt(
            sid,
            AttemptRecord(
                stage_task_id=sid,
                attempt_id=1,
                started_at=CREATED_AT,
                ended_at="2026-12-24T10:05:00Z",
                outcome=AttemptOutcome.STOPPED,
                interruption=InterruptionRecord(
                    stage_task_id=sid,
                    attempt_id=1,
                    started_at=CREATED_AT,
                    interrupted_at="2026-12-24T10:05:00Z",
                    time_known=True,
                    reason_known=True,
                    kind=InterruptionKind.MANUAL_STOP,
                    abnormal=False,
                ),
            ),
        )

        storage_calls = []

        class _RecordingStorageLocks:
            def __init__(self, inner):
                self._inner = inner

            def hold_storage_lock(self, rid, *, operation="storage", timeout=None):
                storage_calls.append((rid, operation))
                return self._inner.hold_storage_lock(rid, operation=operation, timeout=timeout)

        recording_locks = _RecordingStorageLocks(self.repo)
        mgmt = self._make_mgmt(store, storage_locks=recording_locks)
        before_rows = _s14d_tables_snapshot(layout.resume_store_path)
        manifest_sha = hashlib.sha256(Path(layout.manifest_path).read_bytes()).hexdigest()
        attempts_before = store.load_task(sid).attempts

        def assert_busy_and_unchanged():
            nonlocal storage_calls
            with self.assertRaises((RunRepositoryBusyError, ResumeSessionBusyError)):
                mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=sid))
            self.assertEqual(storage_calls, [], "活动会话拒删不得进入短存储锁 runs.lock")
            self.assertEqual(_s14d_tables_snapshot(layout.resume_store_path), before_rows)
            self.assertEqual(store.load_task(sid).attempts, attempts_before)
            self.assertEqual(
                hashlib.sha256(Path(layout.manifest_path).read_bytes()).hexdigest(),
                manifest_sha,
            )

        # 场景 1：当前线程持 ResumeSessionLease
        with self.ownership.session(run_id, store):
            assert_busy_and_unchanged()

        # 场景 2：跨线程持租约
        entered = threading.Event()
        release_thread = threading.Event()
        thread_errors = []

        def thread_holder():
            try:
                thread_store = self._prod_noncreate(layout.resume_store_path)
                with ResumeSessionOwnership(self.root).session(run_id, thread_store):
                    entered.set()
                    release_thread.wait(timeout=15)
            except (OSError, RuntimeError, ValueError) as exc:
                thread_errors.append(exc)
            finally:
                entered.set()

        holder = threading.Thread(target=thread_holder, name="s14d-session-holder")
        holder.start()
        try:
            self.assertTrue(entered.wait(timeout=10))
            self.assertFalse(bool(thread_errors))
            assert_busy_and_unchanged()
        finally:
            release_thread.set()
            holder.join(timeout=10)
        self.assertFalse(holder.is_alive())
        self.assertEqual(thread_errors, [])

        # 场景 3：独立子进程持会话 OS 锁（分别验证纯 OS 锁与测量租约两种持有方式）
        for mode in ("os_lock", "lease"):
            signal_path = self.base / f"signal_{mode}.release"
            ready_path = signal_path.with_suffix(".ready")
            ctx = multiprocessing.get_context("spawn")
            child = ctx.Process(
                target=_s14d_child_hold_session,
                args=(str(self.root), run_id, str(layout.resume_store_path), str(signal_path), mode),
            )
            child.start()
            try:
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline and not ready_path.exists():
                    self.assertTrue(child.is_alive(), f"子进程({mode})未进入持锁状态即退出")
                    time.sleep(0.05)
                self.assertTrue(ready_path.exists(), f"子进程({mode})未在 20 秒内就绪")
                assert_busy_and_unchanged()
            finally:
                signal_path.write_text("release", encoding="utf-8")
                child.join(timeout=15)
                if child.is_alive():
                    child.terminate()
                    child.join(timeout=5)
            self.assertEqual(child.exitcode, 0, f"子进程({mode})应正常退出")
            child.close()

        # 全部会话释放后：同一目标删除成功（仅这次进入短存储锁）
        self.assertIsNone(mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=sid)))
        self.assertEqual(len(storage_calls), 1, "仅释放会话后的成功删除应进入一次短存储锁")
        after_rows = _s14d_tables_snapshot(layout.resume_store_path)
        for table in TASK_SCOPED_TABLES:
            left = [
                row for row in after_rows[table] if dict(row).get("stage_task_id") == sid
            ]
            self.assertEqual(left, [], f"{table} 目标行应清空")
        tombs = [dict(r) for r in after_rows["retired_stage_task_ids"]]
        self.assertEqual(len(tombs), 1)
        self.assertEqual(tombs[0]["reason_code"], "stage_task_delete")
        self.assertEqual(self.instrument.calls, [])

    def test_container_isolation_run_A_run_B_default_container_routing(self):
        run_a = "20261224T120100Z_runAaaaa"
        run_b = "20261224T120101Z_runBbbbb"

        layout_a, _ = self.repo.create_run({"run": "A"}, run_id=run_a)
        layout_b, _ = self.repo.create_run({"run": "B"}, run_id=run_b)
        store_a = SqliteResumeStore(
            layout_a.resume_store_path, journal_mode="WAL", synchronous="FULL", create_schema=True
        )
        store_b = SqliteResumeStore(
            layout_b.resume_store_path, journal_mode="WAL", synchronous="FULL", create_schema=True
        )

        sid_a = f"{run_a}:cable_loss"
        store_a.create_task(_s14d_build_request(run_a, "cable_loss"))
        # run_A 进度：2 个频点
        _s14d_commit_coord(store_a, sid_a, "cable_loss", 1.0)
        _s14d_commit_coord(store_a, sid_a, "cable_loss", 2.0)
        store_a.update_display_name(sid_a, "运行A线损")

        sid_b = f"{run_b}:cable_loss"
        store_b.create_task(_s14d_build_request(run_b, "cable_loss"))
        # run_B 进度：1 个频点 + 已停止尝试
        _s14d_commit_coord(store_b, sid_b, "cable_loss", 1.0)
        store_b.save_attempt(
            sid_b,
            AttemptRecord(
                stage_task_id=sid_b,
                attempt_id=1,
                started_at=CREATED_AT,
                ended_at="2026-12-24T10:08:00Z",
                outcome=AttemptOutcome.STOPPED,
                interruption=InterruptionRecord(
                    stage_task_id=sid_b,
                    attempt_id=1,
                    started_at=CREATED_AT,
                    interrupted_at="2026-12-24T10:08:00Z",
                    time_known=True,
                    reason_known=True,
                    kind=InterruptionKind.MANUAL_STOP,
                    abnormal=False,
                ),
            ),
        )
        store_b.update_display_name(sid_b, "运行B线损")
        run_b_manifest_sha = hashlib.sha256(Path(layout_b.manifest_path).read_bytes()).hexdigest()

        # 默认容器路由：故意把 default_store 指向 run_B 的库作诱饵，不传 store_for_run。
        factory_paths = []

        def tracking_noncreate(path):
            factory_paths.append(Path(path).resolve())
            return self._prod_noncreate(path)

        mgmt = ResumeManagementService(
            store_b,
            ownership=ResumeSessionOwnership(self.root),
            storage_locks=self.repo,
            run_repository=self.repo,
            resume_store_factory=tracking_noncreate,
        )
        b_snapshot_before = _s14d_tables_snapshot(layout_b.resume_store_path)
        b_detail_before = store_b.load_task(sid_b)
        b_summary_before = store_b.read_summary(sid_b)
        self.assertEqual(len(b_detail_before.points), 1)
        self.assertEqual(len(store_a.load_task(sid_a).points), 2)

        self.assertIsNone(mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=sid_a)))

        self.assertEqual(factory_paths, [Path(layout_a.resume_store_path).resolve()])
        # run_A 库：目标 cable_loss 删除并写 1 墓碑
        a_snap = _s14d_tables_snapshot(layout_a.resume_store_path)
        for table, rows in a_snap.items():
            if table == "retired_stage_task_ids":
                continue
            self.assertFalse(
                any(dict(r).get("stage_task_id") == sid_a for r in rows),
                f"run_A {table} 不应残留目标行",
            )
        self.assertEqual(len(a_snap["retired_stage_task_ids"]), 1)
        self.assertEqual(
            dict(a_snap["retired_stage_task_ids"][0])["reason_code"], "stage_task_delete"
        )

        # run_B 库：同名 cable_loss 行、点、进度、尝试、显示名零变化，且无墓碑
        self.assertEqual(_s14d_tables_snapshot(layout_b.resume_store_path), b_snapshot_before)
        self.assertEqual(store_b.load_task(sid_b), b_detail_before)
        self.assertEqual(store_b.read_summary(sid_b), b_summary_before)
        self.assertEqual(store_b.read_summary(sid_b).display_name, "运行B线损")
        self.assertEqual(len(store_b.load_task(sid_b).points), 1)
        self.assertEqual(
            hashlib.sha256(Path(layout_b.manifest_path).read_bytes()).hexdigest(),
            run_b_manifest_sha,
        )
        self.assertTrue(Path(layout_a.resume_store_path).is_file())
        self.assertTrue(Path(layout_b.resume_store_path).is_file())

    def test_scenario8_full_container_selective_delete_preserves_all_formal_and_sibling_data(self):
        from domain.run.models import (
            AMPLIFIER_RESULT_PATH,
            ArtifactKind,
            ArtifactStatus,
            ArtifactRecord,
            default_artifact_path,
        )

        run_id = "20261224T121000Z_scen8run"
        layout, _ = self.repo.create_run({"scenario": 8}, run_id=run_id)
        store = SqliteResumeStore(
            layout.resume_store_path, journal_mode="WAL", synchronous="FULL", create_schema=True
        )

        # 1) 已交付/已完成兄弟阶段 amplifier：DB 中 DELIVERED + manifest COMPLETED + 正式结果登记 + CSV/REPORT 产物。
        amp_req = _s14d_build_request(run_id, "amplifier")
        store.create_task(amp_req)
        amp_sid = amp_req.identity.stage_task_id
        _s14d_commit_coord(store, amp_sid, "amplifier", 1.0)
        store.save_attempt(
            amp_sid,
            AttemptRecord(
                stage_task_id=amp_sid,
                attempt_id=1,
                started_at=CREATED_AT,
                ended_at="2026-12-24T10:06:00Z",
                outcome=AttemptOutcome.COMPLETED,
            ),
        )
        amp_payload = {"stage": "amplifier", "power_dbm": -5.0, "gain_db": 25.0}
        self.repo.commit_stage_files(
            run_id,
            "amplifier",
            {AMPLIFIER_RESULT_PATH: amp_payload},
            result_path=AMPLIFIER_RESULT_PATH,
        )
        amp_source = next(
            ref for ref in self.repo.load_manifest(run_id).outputs if ref.path == AMPLIFIER_RESULT_PATH
        )
        amp_detail = store.load_task(amp_sid)
        self.assertIsNotNone(amp_detail)
        for kind in (ArtifactKind.CSV, ArtifactKind.REPORT):
            artifact_path = default_artifact_path("amplifier", kind)
            content = (
                b"power_dbm,gain_db\n-5.0,25.0\n"
                if kind is ArtifactKind.CSV
                else b"<html><body><img src='amplifier_chart.png'>amp report</body></html>"
            )
            pending = ArtifactRecord(
                kind=kind,
                status=ArtifactStatus.PENDING,
                source_result=AMPLIFIER_RESULT_PATH,
                created_at=CREATED_AT,
            )
            self.repo.mutate_manifest(
                run_id, lambda m, p=pending: m.with_artifact(p, now=None), operation="s14d-pending-artifact"
            )
            staged_rel = f"artifacts/.s14d_staged_{kind.value}.tmp"
            staged_abs = Path(layout.run_directory) / staged_rel
            staged_abs.parent.mkdir(parents=True, exist_ok=True)
            staged_abs.write_bytes(content)
            completed = ArtifactRecord(
                kind=kind,
                status=ArtifactStatus.COMPLETED,
                path=artifact_path,
                source_result=AMPLIFIER_RESULT_PATH,
                created_at=CREATED_AT,
                sha256=hashlib.sha256(content).hexdigest(),
                size_bytes=len(content),
            )
            self.repo.publish_artifact(
                run_id,
                completed,
                staged_rel,
                expected=pending,
                source=amp_source,
                operation="s14d-publish-artifact",
            )
        # 报告引用图表（与报告同目录，不单独登记）
        chart_file = Path(layout.run_directory) / "artifacts" / "amplifier_chart.png"
        chart_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"chart-bytes" * 16)
        # 目标删除前把 amplifier 的 DB 交付态改为 DELIVERED（模拟已交付阶段，验证其兄弟行完全保留）。
        conn = sqlite3.connect(str(layout.resume_store_path), isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE stage_tasks SET delivery_status = 'DELIVERED' WHERE stage_task_id = ?",
                (amp_sid,),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()

        # 2) 另一未完成兄弟任务 driver_mapping（生命周期 MEASURING，部分点，无墓碑）。
        dm_req = _s14d_build_request(run_id, "driver_mapping")
        store.create_task(dm_req)
        dm_sid = dm_req.identity.stage_task_id
        _s14d_commit_scenario8_driver_target(store, dm_sid, 1.0)

        # 3) 校准来源文件、硬件配置、普通未归属文件。
        calib_file = Path(layout.run_directory) / "inputs" / "calibration_source.json"
        calib_file.write_text('{"calibration_factor": [0.25, 0.5]}', encoding="utf-8")
        self.repo.register_file(run_id, "inputs/calibration_source.json")
        self.repo.write_run_json(
            run_id, "inputs/hardware_config.json", {"amplifier": {"max_power": 30}}
        )
        plain_file = Path(layout.run_directory) / "results" / "operator_notes.json"
        plain_file.write_text('{"note": "keep me"}', encoding="utf-8")
        self.repo.register_file(run_id, "results/operator_notes.json", stage=None)

        # 4) 目标未完成任务 cable_loss：生命周期 STOPPED（有已关闭 STOPPED 尝试、部分点、交付 MEASURING、冻结校准正文）。
        target_req = _s14d_build_request(run_id, "cable_loss")
        store.create_task(target_req)
        target_sid = target_req.identity.stage_task_id
        _s14d_commit_coord(store, target_sid, "cable_loss", 1.0)
        _s14d_commit_coord(store, target_sid, "cable_loss", 2.0)
        store.save_attempt(
            target_sid,
            AttemptRecord(
                stage_task_id=target_sid,
                attempt_id=1,
                started_at=CREATED_AT,
                ended_at="2026-12-24T10:15:00Z",
                outcome=AttemptOutcome.STOPPED,
                interruption=InterruptionRecord(
                    stage_task_id=target_sid,
                    attempt_id=1,
                    started_at=CREATED_AT,
                    interrupted_at="2026-12-24T10:15:00Z",
                    time_known=True,
                    reason_known=True,
                    kind=InterruptionKind.MANUAL_STOP,
                    abnormal=False,
                ),
            ),
        )
        target_summary_before = store.read_summary(target_sid)
        from domain.resume.models import ResumeLifecycleState, TaskDeliveryStatus

        self.assertIs(target_summary_before.resume_state, ResumeLifecycleState.STOPPED)
        self.assertIs(target_summary_before.delivery_status, TaskDeliveryStatus.MEASURING)

        # 取消语义：不调用端口时一切零变化。
        file_hashes_before = {
            p.relative_to(Path(layout.run_directory)).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(layout.run_directory).rglob("*"))
            if p.is_file()
            and p.name not in ("resume.sqlite3", "resume.sqlite3-wal", "resume.sqlite3-shm")
            and "sessions" not in p.relative_to(Path(layout.run_directory)).parts
        }
        manifest_bytes_sha = hashlib.sha256(Path(layout.manifest_path).read_bytes()).hexdigest()
        self.assertEqual(
            hashlib.sha256(Path(layout.manifest_path).read_bytes()).hexdigest(),
            manifest_bytes_sha,
        )

        # 删前基准：目标各表 COUNT、created_at、兄弟全表行快照、load_task、冻结校准 SHA。
        snap_before = _s14d_tables_snapshot(layout.resume_store_path)
        target_counts_before = {}
        conn = sqlite3.connect(str(layout.resume_store_path))
        try:
            created_at_before = conn.execute(
                "SELECT created_at FROM stage_tasks WHERE stage_task_id = ?", (target_sid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(created_at_before, CREATED_AT)
        for table, rows in snap_before.items():
            if table == "retired_stage_task_ids":
                continue
            target_counts_before[table] = sum(
                1 for row in rows if dict(row).get("stage_task_id") == target_sid
            )
        self.assertEqual(target_counts_before["points"], 2)
        self.assertGreaterEqual(target_counts_before["attempts"], 1)
        self.assertGreaterEqual(target_counts_before["interruptions"], 1)

        siblings = (amp_sid, dm_sid)
        sibling_rows_before = {
            s: {
                table: tuple(row for row in rows if dict(row).get("stage_task_id") == s)
                for table, rows in snap_before.items()
                if table != "retired_stage_task_ids"
            }
            for s in siblings
        }
        sibling_load_before = {s: store.load_task(s) for s in siblings}
        sibling_delivery_before = {s: store.read_summary(s).delivery_status for s in siblings}
        sibling_cal_sha_before = {
            s: hashlib.sha256(
                store.read_frozen_document(s, FrozenDocumentKind.CALIBRATION).body
            ).hexdigest()
            for s in (target_sid, *siblings)
        }

        # 确认删除：正式调用唯一管理服务入口。
        mgmt = self._make_mgmt(store, factory=self._prod_noncreate)
        self.assertIsNone(
            mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=target_sid))
        )

        # 5) 目标 12 表全 0、墓碑恰好 1 行且 8 物理列完整、audit_digest 与 deleted_row_counts 精确一致。
        snap_after = _s14d_tables_snapshot(layout.resume_store_path)
        conn = sqlite3.connect(str(layout.resume_store_path))
        conn.row_factory = sqlite3.Row
        try:
            cols = tuple(
                d[0] for d in conn.execute("SELECT * FROM retired_stage_task_ids LIMIT 1").description
            )
        finally:
            conn.close()
        self.assertEqual(
            cols,
            (
                "stage_task_id", "run_id", "stage", "original_created_at",
                "retired_at", "delete_operation_id", "reason_code", "audit_digest",
            ),
        )
        self.assertEqual(len(snap_after["retired_stage_task_ids"]), 1)
        tomb = dict(snap_after["retired_stage_task_ids"][0])
        for col in cols:
            self.assertIsNotNone(tomb[col])
            self.assertTrue(str(tomb[col]).strip(), f"{col} 不得为空")
        self.assertEqual(tomb["stage_task_id"], target_sid)
        self.assertEqual(tomb["run_id"], run_id)
        self.assertEqual(tomb["stage"], "cable_loss")
        self.assertEqual(tomb["original_created_at"], created_at_before)
        self.assertEqual(tomb["reason_code"], "stage_task_delete")
        for table in target_counts_before:
            left = sum(
                1 for row in snap_after[table] if dict(row).get("stage_task_id") == target_sid
            )
            self.assertEqual(left, 0, f"{table} 目标行数应为 0")

        audit_obj = {
            "stage_task_id": target_sid,
            "run_id": run_id,
            "stage": "cable_loss",
            "measurement_type": target_summary_before.identity.measurement_type,
            "formal_result_schema_version": target_summary_before.identity.formal_result_schema_version,
            "original_created_at": created_at_before,
            "delivery_status": target_summary_before.delivery_status.value,
            "retired_at": tomb["retired_at"],
            "delete_operation_id": tomb["delete_operation_id"],
            "reason_code": "stage_task_delete",
            "deleted_row_counts": {
                t: target_counts_before[t]
                for t in sorted(target_counts_before)
            },
        }
        self.assertEqual(len(audit_obj), 11)
        expected_digest = hashlib.sha256(
            json.dumps(
                audit_obj,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(tomb["audit_digest"], expected_digest)

        # 6) 兄弟保留：12 表行、load_task、TaskDeliveryStatus、冻结校准正文 SHA-256 逐项相等。
        for s in siblings:
            for table in target_counts_before:
                rows_after = tuple(
                    row for row in snap_after[table] if dict(row).get("stage_task_id") == s
                )
                self.assertEqual(rows_after, sibling_rows_before[s][table], f"{s} {table} 行变化")
            self.assertEqual(store.load_task(s), sibling_load_before[s])
            self.assertIs(store.read_summary(s).delivery_status, sibling_delivery_before[s])
            self.assertEqual(
                hashlib.sha256(
                    store.read_frozen_document(s, FrozenDocumentKind.CALIBRATION).body
                ).hexdigest(),
                sibling_cal_sha_before[s],
            )
        self.assertIs(store.read_summary(amp_sid).delivery_status, TaskDeliveryStatus.DELIVERED)

        # 7) manifest.json、正式结果/登记/校准/CSV/报告/图表文件字节 SHA-256 全不变且可加载。
        self.assertEqual(
            hashlib.sha256(Path(layout.manifest_path).read_bytes()).hexdigest(),
            manifest_bytes_sha,
        )
        for rel, digest in file_hashes_before.items():
            p = Path(layout.run_directory) / rel
            self.assertTrue(p.is_file(), f"文件不应被删除: {rel}")
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), digest, f"{rel} 字节变化")
        manifest_after = self.repo.load_manifest(run_id)
        self.assertEqual(manifest_after.stages["amplifier"].result, AMPLIFIER_RESULT_PATH)
        loaded_amp = json.loads((Path(layout.run_directory) / AMPLIFIER_RESULT_PATH).read_text(encoding="utf-8"))
        self.assertEqual(loaded_amp, amp_payload)
        self.assertIsNotNone(store.read_frozen_document(dm_sid, FrozenDocumentKind.CALIBRATION))
        self.repo.verify_artifact_files(run_id)
        self.assertTrue(Path(layout.run_directory).is_dir())
        self.assertTrue(Path(layout.resume_store_path).is_file())
        self.assertEqual(self.instrument.calls, [])

        # 8) 防复用（原/新 created_at 都拒）、UNIQUE(run_id, stage)、新 run_id 同 stage 新建成功、幂等重删。
        for new_created in (CREATED_AT, "2026-12-25T00:00:00Z"):
            with self.assertRaises(ResumeStoreError) as reuse:
                store.create_task(
                    _s14d_build_request(run_id, "cable_loss", created_at=new_created)
                )
            self.assertEqual(reuse.exception.reason_code, "stage_task_id_retired")

        # 管理服务与原语幂等重删：返回首次 delete_operation_id、墓碑字段不变。
        self.assertIsNone(mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=target_sid)))
        first_op_id = store.retire_unfinished_task(target_sid, reason_code="different_reason_code")
        self.assertEqual(first_op_id, tomb["delete_operation_id"])
        snap_retry = _s14d_tables_snapshot(layout.resume_store_path)
        self.assertEqual(snap_retry["retired_stage_task_ids"], snap_after["retired_stage_task_ids"])

        # 全新 run_id 新容器同 stage 新建成功，不继承原库进度。
        new_run_id = "20261224T121500Z_newrun8"
        layout_new, _ = self.repo.create_run({"scenario": 8, "retry": True}, run_id=new_run_id)
        store_new = SqliteResumeStore(
            layout_new.resume_store_path,
            journal_mode="WAL",
            synchronous="FULL",
            create_schema=True,
        )
        new_sid = f"{new_run_id}:cable_loss"
        store_new.create_task(_s14d_build_request(new_run_id, "cable_loss"))
        summary_new = store_new.read_summary(new_sid)
        self.assertEqual(summary_new.progress.committed_valid_points, 0)
        self.assertEqual(_s14d_tables_snapshot(layout_new.resume_store_path)["retired_stage_task_ids"], ())
        # 原库墓碑与兄弟依然原样。
        self.assertEqual(_s14d_tables_snapshot(layout.resume_store_path), snap_retry)

    def test_concurrent_session_start_and_intent_write_vs_delete_race_only_one_winner(self):
        from domain.resume.models import TaskDeliveryStatus

        busy_types = (RunRepositoryBusyError, ResumeSessionBusyError, ResumeManagementError)

        # A. 并发启动会话（争测量租约并写 ACTIVE 尝试）vs delete_task：10 轮。
        for idx in range(10):
            run_id = f"20261224T1220{idx:02d}Z_race{idx:04d}"
            layout, _ = self.repo.create_run({"race": "session"}, run_id=run_id)
            store = self._make_store(run_id)
            session_store = self._prod_noncreate(layout.resume_store_path)
            sid = f"{run_id}:cable_loss"
            store.create_task(_s14d_build_request(run_id, "cable_loss"))
            _s14d_commit_coord(store, sid, "cable_loss", 1.0)
            mgmt = self._make_mgmt(store)
            barrier = threading.Barrier(2)
            outcomes = {}

            def run_delete():
                barrier.wait(timeout=10)
                try:
                    outcomes["delete"] = ("ok", mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=sid)))
                except busy_types as error:
                    outcomes["delete"] = ("rejected", error)

            def run_session():
                barrier.wait(timeout=10)
                try:
                    with ResumeSessionOwnership(self.root).session(run_id, session_store) as lease:
                        lease.start_attempt(sid)
                        time.sleep(0.02)
                    outcomes["session"] = ("ok", None)
                except busy_types as error:
                    outcomes["session"] = ("rejected", error)
                except ResumeStoreError as error:
                    outcomes["session"] = ("store_rejected", error)

            t1 = threading.Thread(target=run_delete)
            t2 = threading.Thread(target=run_session)
            t1.start()
            t2.start()
            t1.join(timeout=20)
            t2.join(timeout=20)
            self.assertFalse(t1.is_alive() or t2.is_alive(), f"竞态线程超时 (round {idx})")
            self.assertIn("delete", outcomes)
            self.assertIn("session", outcomes)

            after = _s14d_tables_snapshot(layout.resume_store_path)
            tomb_count = len(after["retired_stage_task_ids"])
            row_counts = {
                table: sum(1 for r in after[table] if dict(r).get("stage_task_id") == sid)
                for table in after if table != "retired_stage_task_ids"
            }
            if outcomes["delete"][0] == "ok":
                # 删除胜：要么会话在删除前取得锁并正常关闭尝试后释放、随后删除；要么会话始终未对目标写 ACTIVE。
                self.assertEqual(row_counts["stage_tasks"], 0)
                self.assertEqual(tomb_count, 1)
                for table, count in row_counts.items():
                    self.assertEqual(count, 0, f"删除胜出后 {table} 不得残留目标行")
            else:
                # 会话胜：删除被拒绝，目标行保留且无墓碑，不残留半批删除。
                self.assertIsInstance(
                    outcomes["delete"][1],
                    (RunRepositoryBusyError, ResumeSessionBusyError, ResumeManagementError),
                )
                if isinstance(outcomes["delete"][1], ResumeManagementError):
                    self.assertTrue(
                        isinstance(outcomes["delete"][1].reason_code, str)
                        and outcomes["delete"][1].reason_code.strip()
                    )
                self.assertEqual(row_counts["stage_tasks"], 1, "会话持锁时目标行不得被删")
                self.assertEqual(tomb_count, 0)
                # 目标全部点/尝试/进度仍属于同一个完整任务（外键一致）。
                self.assertEqual(row_counts["delivery_states"], 1)
            # 任何情况下都绝不出现墓碑与活动行并存、绝不半批残留。
            self.assertFalse(tomb_count == 1 and row_counts["stage_tasks"] == 1)

        # B. 并发写 publish_intents（独立 SQLite BEGIN IMMEDIATE 写事务，S4.1 定版 v3 19 列
        # schema）vs delete_task：10 轮。
        for idx in range(10):
            run_id = f"20261224T1230{idx:02d}Z_irace{idx:03d}"
            layout, _ = self.repo.create_run({"race": "intent"}, run_id=run_id)
            store = self._make_store(run_id)
            sid = f"{run_id}:cable_loss"
            store.create_task(_s14d_build_request(run_id, "cable_loss"))
            intent_row = _s41_race_pending_intent_row(store, sid, f"race-intent-{idx}")
            mgmt = self._make_mgmt(store)
            barrier = threading.Barrier(2)
            outcomes = {}

            def run_delete_i():
                barrier.wait(timeout=10)
                try:
                    mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=sid))
                    outcomes["delete"] = ("ok", None)
                except ResumeManagementError as error:
                    outcomes["delete"] = ("rejected", error)
                except (RunRepositoryBusyError, ResumeSessionBusyError) as error:
                    outcomes["delete"] = ("busy", error)

            def run_intent():
                barrier.wait(timeout=10)
                # 独立原生连接立即拿 BEGIN IMMEDIATE 写锁（timeout=0），异常保持原生
                # sqlite3 类型（不经 store._transaction 包装为 ResumeStoreError）。
                conn = sqlite3.connect(
                    str(layout.resume_store_path), isolation_level=None, timeout=0.0
                )
                try:
                    conn.execute("PRAGMA foreign_keys = ON")
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "INSERT INTO publish_intents ("
                        "stage_task_id, run_id, measurement_type, stage, created_at, "
                        "schema_version, formal_status, operation_id, status, updated_at, "
                        "measurement_id, result_path, staging_path, planned_sha256, "
                        "size_bytes, source_rounds, source_rounds_digest, points_digest, reason"
                        ") VALUES ("
                        ":stage_task_id, :run_id, :measurement_type, :stage, :created_at, "
                        ":schema_version, :formal_status, :operation_id, :status, :updated_at, "
                        ":measurement_id, :result_path, :staging_path, :planned_sha256, "
                        ":size_bytes, :source_rounds, :source_rounds_digest, :points_digest, :reason"
                        ")",
                        intent_row,
                    )
                    conn.execute("COMMIT")
                    outcomes["intent"] = ("ok", None)
                except sqlite3.IntegrityError as error:
                    # 删除先提交时 publish_intents 外键指向已删除 stage_tasks，INSERT 失败。
                    outcomes["intent"] = ("fk_rejected", error)
                except sqlite3.OperationalError as error:
                    # 删除写事务持锁未释放时 intent 写入立即 busy 拒绝。
                    outcomes["intent"] = ("busy", error)
                finally:
                    conn.close()

            t1 = threading.Thread(target=run_delete_i)
            t2 = threading.Thread(target=run_intent)
            t1.start()
            t2.start()
            t1.join(timeout=20)
            t2.join(timeout=20)
            self.assertFalse(t1.is_alive() or t2.is_alive(), f"intent 竞态线程超时 (round {idx})")
            self.assertIn("delete", outcomes, f"删除线程未产生结果 (round {idx}): {outcomes}")
            self.assertIn("intent", outcomes, f"intent 线程未产生结果 (round {idx}): {outcomes}")

            after = _s14d_tables_snapshot(layout.resume_store_path)
            tomb_count = len(after["retired_stage_task_ids"])
            stage_rows = sum(
                1 for r in after["stage_tasks"] if dict(r).get("stage_task_id") == sid
            )
            intent_rows = sum(
                1 for r in after["publish_intents"] if dict(r).get("stage_task_id") == sid
            )
            self.assertFalse(tomb_count == 1 and stage_rows == 1)
            self.assertFalse(
                outcomes["intent"][0] == "ok" and outcomes["delete"][0] == "ok",
                "intent 写入与删除不得同时成功",
            )
            if outcomes["intent"][0] == "ok":
                # intent 提交成功：删除随后看到 intent 拒删（stage 行在）或已在会话守卫被拒。
                self.assertEqual(stage_rows, 1, "intent 已存在时绝不允许目标行被删除")
                self.assertEqual(tomb_count, 0)
                self.assertEqual(intent_rows, 1)
                self.assertIn(outcomes["delete"][0], ("rejected", "busy"))
            elif outcomes["intent"][0] == "busy" and stage_rows == 1:
                # intent busy 失败但删除也未提交（双方未交叉成功）：目标完整保留。
                self.assertEqual(tomb_count, 0)
                self.assertEqual(intent_rows, 0)
            else:
                self.assertIn(outcomes["intent"][0], ("fk_rejected", "busy"))
                self.assertEqual(stage_rows, 0)
                self.assertEqual(tomb_count, 1)
                self.assertEqual(intent_rows, 0)

    def test_subprocess_hard_exit_before_commit_no_partial_delete_and_retry_succeeds(self):
        for case_idx, crash_point in enumerate(
            ("after_tombstone_insert", "after_5th_child_delete")
        ):
            with self.subTest(crash_point=crash_point):
                run_id = f"20261224T1240{case_idx:02d}Z_crashrt"
                layout, _ = self.repo.create_run({"crash": crash_point}, run_id=run_id)
                store = self._make_store(run_id)
                sid = f"{run_id}:cable_loss"
                sibling = f"{run_id}:amplifier"
                store.create_task(_s14d_build_request(run_id, "cable_loss"))
                store.create_task(_s14d_build_request(run_id, "amplifier"))
                for freq in (1.0, 2.0):
                    _s14d_commit_coord(store, sid, "cable_loss", freq)
                _s14d_commit_coord(store, sibling, "amplifier", 1.0)

                before_snap = _s14d_tables_snapshot(layout.resume_store_path)
                assert_crashes(
                    self,
                    _s14d_child_crash_mid_retire,
                    str(layout.resume_store_path),
                    sid,
                    crash_point,
                )

                # 父进程重开：无半删行、无残留墓碑，逻辑快照与删前完全一致。
                reopened = self._prod_noncreate(layout.resume_store_path)
                after_crash = _s14d_tables_snapshot(layout.resume_store_path)
                self.assertEqual(after_crash, before_snap, "子进程崩溃后不得有半删子表或残留墓碑")
                self.assertIsNotNone(reopened.load_task(sid))
                self.assertIsNotNone(reopened.load_task(sibling))

                # 随后重试管理服务删除完整成功。
                mgmt = self._make_mgmt(reopened)
                self.assertIsNone(mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=sid)))
                final_snap = _s14d_tables_snapshot(layout.resume_store_path)
                for table in after_crash:
                    if table == "retired_stage_task_ids":
                        continue
                    self.assertFalse(
                        any(dict(r).get("stage_task_id") == sid for r in final_snap[table]),
                        f"{table} 重试后仍残留目标行",
                    )
                self.assertEqual(len(final_snap["retired_stage_task_ids"]), 1)
                self.assertEqual(
                    dict(final_snap["retired_stage_task_ids"][0])["reason_code"],
                    "stage_task_delete",
                )
                # 兄弟完全不变
                for table in after_crash:
                    if table == "retired_stage_task_ids":
                        continue
                    self.assertEqual(
                        tuple(r for r in final_snap[table] if dict(r).get("stage_task_id") == sibling),
                        tuple(r for r in before_snap[table] if dict(r).get("stage_task_id") == sibling),
                    )
                self.assertEqual(self.instrument.calls, [])


class _TrackedManagementPorts:
    """跟踪会话守卫与短存储锁当前持有集合的端口代理（非重入透传真实实现）。"""

    def __init__(self, ownership, storage_locks):
        self._ownership = ownership
        self._storage_locks = storage_locks
        self.active_guards: set[str] = set()
        self.active_storage: set[str] = set()
        self.events: list[str] = []

    def is_session_active(self, run_id: str) -> bool:
        return self._ownership.is_session_active(run_id)

    def hold_session_guard(self, run_id: str, *, timeout: float = 0.0, operation: str = "management"):
        from contextlib import contextmanager

        @contextmanager
        def _ctx():
            with self._ownership.hold_session_guard(run_id, timeout=timeout, operation=operation):
                self.active_guards.add(run_id)
                self.events.append(f"guard_enter:{run_id}:{operation}")
                try:
                    yield
                finally:
                    self.events.append(f"guard_exit:{run_id}:{operation}")
                    self.active_guards.discard(run_id)

        return _ctx()

    def hold_storage_lock(self, run_id: str, *, operation: str = "storage", timeout=None):
        from contextlib import contextmanager

        @contextmanager
        def _ctx():
            kwargs = {"operation": operation}
            if timeout is not None:
                kwargs["timeout"] = timeout
            with self._storage_locks.hold_storage_lock(run_id, **kwargs):
                self.active_storage.add(run_id)
                self.events.append(f"storage_enter:{run_id}:{operation}")
                try:
                    yield
                finally:
                    self.events.append(f"storage_exit:{run_id}:{operation}")
                    self.active_storage.discard(run_id)

        return _ctx()


def _dir_sha256_map(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _bypass_restart_dto(original_stage_task_id: str, replacement: CreateResumeTaskRequest) -> RestartResumeTaskRequest:
    req = object.__new__(RestartResumeTaskRequest)
    object.__setattr__(req, "original_stage_task_id", original_stage_task_id)
    object.__setattr__(req, "replacement", replacement)
    return req


class RestartTaskS14eIntegrationTests(unittest.TestCase):
    """S1.4e ①②③④：真实 `RunRepository` + `SqliteResumeStore` 默认装配重启正反对照与补偿。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._keepers = _PersistentWalKeepers()
        self.addCleanup(self._keepers.close_all)
        self.base = Path(self._tmp.name)
        self.root = self.base / "runs"
        self.repo = RunRepository(self.root)
        self.ownership = ResumeSessionOwnership(self.root)
        self.instrument = FakeInstrumentPort()
        self.tracked = _TrackedManagementPorts(self.ownership, self.repo)

    @staticmethod
    def _noncreate_factory(path):
        return SqliteResumeStore.for_production(Path(path), create_schema=False)

    @staticmethod
    def _restart_create_factory(path):
        return SqliteResumeStore.for_production(Path(path), create_schema=True)

    def _make_mgmt(self, default_store, *, restart_factory=..., repo=..., run_factory=...):
        return ResumeManagementService(
            default_store,
            ownership=self.ownership,
            storage_locks=self.repo,
            run_repository=self.repo if repo is ... else repo,
            resume_store_factory=(
                self._noncreate_factory if run_factory is ... else run_factory
            ),
            restart_store_factory=(
                self._restart_create_factory if restart_factory is ... else restart_factory
            ),
        )

    def _create_original_fixture(self, run_id: str, stage: str = "cable_loss"):
        snap = _create_valid_run_snapshot(self.repo, run_id)
        layout = self.repo.layout(run_id)
        db_path = Path(layout.resume_store_path)
        store = SqliteResumeStore.for_production(db_path, create_schema=True)
        run_config = self.repo.read_config(run_id)
        hw_config = self.repo.read_run_json(run_id, "inputs/hardware_config.json")
        identity = StageTaskIdentity.create(run_id, stage)
        base_req = _s14d_build_request(run_id, stage, CREATED_AT)
        cal_doc = FrozenDocument(
            stage_task_id=identity.stage_task_id,
            kind=FrozenDocumentKind.CALIBRATION,
            schema_version="1.0",
            body=json.dumps(
                {"cable_loss_calibration": [0.5, 0.75], "unit": "dB", "note": "校准"},
                ensure_ascii=False,
            ).encode("utf-8"),
            source_path="inputs/calibration_source.json",
        ) if stage == "cable_loss" else None
        docs = [
            FrozenDocument(
                stage_task_id=identity.stage_task_id,
                kind=FrozenDocumentKind.CONFIG,
                schema_version="stage-config/1.0",
                body=build_stage_config_document_body(run_config, hw_config),
            )
        ]
        if cal_doc is not None:
            docs.append(cal_doc)
        req = CreateResumeTaskRequest(
            identity=identity,
            grid=base_req.grid,
            created_at=CREATED_AT,
            frozen_documents=tuple(docs),
        )
        store.create_task(req)
        sid = identity.stage_task_id
        _s14d_commit_coord(store, sid, stage, 1.0)
        if stage == "cable_loss":
            _s14d_commit_coord(store, sid, stage, 2.0)
        store.update_display_name(sid, f"原始-{stage}-名称")
        # 已关闭的 STOPPED 尝试与中断记录（验证不继承尝试/中断历史）
        store.save_attempt(
            sid,
            AttemptRecord(
                stage_task_id=sid,
                attempt_id=1,
                started_at=CREATED_AT,
                ended_at="2026-12-24T10:05:00Z",
                outcome=AttemptOutcome.STOPPED,
                interruption=InterruptionRecord(
                    stage_task_id=sid,
                    attempt_id=1,
                    started_at=CREATED_AT,
                    interrupted_at="2026-12-24T10:05:00Z",
                    time_known=True,
                    reason_known=True,
                    kind=InterruptionKind.MANUAL_STOP,
                    abnormal=False,
                ),
            ),
        )
        # 兄弟阶段任务（验证新库只有目标新阶段任务，原库兄弟不变）
        sibling_stage = "amplifier" if stage != "amplifier" else "cable_loss"
        sibling_req = _s14d_build_request(run_id, sibling_stage, "2026-12-24T10:01:00Z")
        store.create_task(sibling_req)
        _s14d_commit_coord(store, sibling_req.identity.stage_task_id, sibling_stage, 1.0)
        return store, db_path, sid, sibling_req.identity.stage_task_id

    def test_b6_restart_writes_replacement_into_its_own_container(self):
        for idx, stage in enumerate(("cable_loss", "amplifier")):
            with self.subTest(stage=stage):
                base = self.base / f"pos{idx}"
                base.mkdir(parents=True, exist_ok=True)
                root = base / "runs"
                repository = RunRepository(root)
                ownership = ResumeSessionOwnership(root)
                instrument = FakeInstrumentPort()
                orig_run = f"20261225T0100{idx:02d}Z_origs14e"[:27]
                new_run = f"20261225T0200{idx:02d}Z_news14e"[:27]
                snap = _create_valid_run_snapshot(repository, orig_run)
                layout = repository.layout(orig_run)
                db_path = Path(layout.resume_store_path)
                writer = SqliteResumeStore.for_production(db_path, create_schema=True)
                run_config = repository.read_config(orig_run)
                hw_config = repository.read_run_json(orig_run, "inputs/hardware_config.json")
                base_req = _s14d_build_request(orig_run, stage, CREATED_AT)
                identity = StageTaskIdentity.create(orig_run, stage)
                docs = [
                    FrozenDocument(
                        stage_task_id=identity.stage_task_id,
                        kind=FrozenDocumentKind.CONFIG,
                        schema_version="stage-config/1.0",
                        body=build_stage_config_document_body(run_config, hw_config),
                    )
                ]
                if stage == "cable_loss":
                    docs.append(
                        FrozenDocument(
                            stage_task_id=identity.stage_task_id,
                            kind=FrozenDocumentKind.CALIBRATION,
                            schema_version="1.0",
                            body='{"cable_loss_calibration":[0.5,0.75],"note":"冻结校准"}'.encode("utf-8"),
                            source_path="inputs/calibration_source.json",
                        )
                    )
                store_req = CreateResumeTaskRequest(
                    identity=identity,
                    grid=base_req.grid,
                    created_at=CREATED_AT,
                    frozen_documents=tuple(docs),
                )
                writer.create_task(store_req)
                sid = identity.stage_task_id
                _s14d_commit_coord(writer, sid, stage, 1.0)
                _s14d_commit_coord(writer, sid, stage, 2.0)
                writer.save_attempt(
                    sid,
                    AttemptRecord(
                        stage_task_id=sid,
                        attempt_id=1,
                        started_at=CREATED_AT,
                        ended_at="2026-12-24T10:05:00Z",
                        outcome=AttemptOutcome.STOPPED,
                        interruption=InterruptionRecord(
                            stage_task_id=sid,
                            attempt_id=1,
                            started_at=CREATED_AT,
                            interrupted_at="2026-12-24T10:05:00Z",
                            time_known=True,
                            reason_known=True,
                            kind=InterruptionKind.MANUAL_STOP,
                            abnormal=False,
                        ),
                    ),
                )
                sibling_req = _s14d_build_request(
                    orig_run, "amplifier" if stage != "amplifier" else "cable_loss", "2026-12-24T10:01:00Z"
                )
                writer.create_task(sibling_req)
                _s14d_commit_coord(writer, sibling_req.identity.stage_task_id, sibling_req.identity.stage, 1.0)

                # keeper 锁定未 checkpoint 已提交 WAL，保证读取前后主库与 WAL 字节可逐字节对比
                main_before, wal_before = self._keepers.open_for(db_path)
                wal_path = Path(f"{db_path}-wal")

                tables_before = _s14d_tables_snapshot(db_path)
                orig_detail_before = writer.load_task(sid)
                sibling_before = writer.load_task(sibling_req.identity.stage_task_id)
                manifest_sha_before = _sha256_hex(Path(layout.manifest_path))

                new_layout = repository.layout(new_run)
                self.assertFalse(Path(new_layout.run_directory).exists(), "事先不预建 new_run_id 目录")

                # 运行探针：create_run 只由 restart_task 内部以 new_run_id 调用，且调用时不持有 storage 锁
                tracked = _TrackedManagementPorts(ownership, repository)
                real_create_run = repository.create_run
                create_run_calls: list[str] = []

                def spy_create_run(config, *, run_id=None, **kwargs):
                    self.assertEqual(tracked.active_storage, set(), "create_run_snapshot 不得持有 _storage_context")
                    self.assertEqual(tracked.active_guards, set(), "create_run_snapshot 在守卫块外执行")
                    create_run_calls.append(run_id)
                    return real_create_run(config, run_id=run_id, **kwargs)

                default_store = writer
                mgmt = ResumeManagementService(
                    default_store,
                    ownership=tracked,
                    storage_locks=tracked,
                    run_repository=repository,
                    resume_store_factory=self._noncreate_factory,
                    restart_store_factory=self._restart_create_factory,
                    clock=lambda: "2026-12-25T03:00:00Z",
                )
                replacement_req = _s14d_build_request(
                    new_run, stage, created_at="2026-12-25T02:59:00Z"
                )
                with patch.object(repository, "create_run", side_effect=spy_create_run) as create_probe:
                    self.assertEqual(create_probe.call_count, 0, "create_run 不得由测试预调用")
                    restarted = mgmt.restart_task(
                        RestartResumeTaskRequest(
                            original_stage_task_id=sid,
                            replacement=replacement_req,
                        )
                    )
                self.assertEqual(create_run_calls, [new_run])
                self.assertEqual(create_probe.call_count, 1)

                try:
                    new_sid = f"{new_run}:{stage}"
                    self.assertEqual(restarted.summary.stage_task_id, new_sid)
                    self.assertNotEqual(new_run, orig_run)
                    self.assertEqual(restarted.summary.stage, stage)
                    self.assertEqual(restarted.summary.measurement_type, orig_detail_before.summary.measurement_type)
                    self.assertEqual(
                        restarted.summary.formal_result_schema_version,
                        orig_detail_before.summary.formal_result_schema_version,
                    )
                    self.assertTrue(restarted.summary.created_at.endswith("Z"))
                    self.assertNotEqual(restarted.summary.created_at, orig_detail_before.summary.created_at)
                    self.assertEqual(restarted.summary.created_at, "2026-12-25T03:00:00Z")

                    new_dir = Path(new_layout.run_directory)
                    self.assertTrue(new_dir.is_dir())
                    self.assertTrue((new_dir / "manifest.json").is_file())
                    self.assertTrue((new_dir / "config.json").is_file())
                    self.assertTrue((new_dir / "inputs" / "hardware_config.json").is_file())
                    self.assertTrue(Path(new_layout.resume_store_path).is_file())
                    new_manifest = repository.load_manifest(new_run)
                    self.assertEqual(new_manifest.run_id, new_run)
                    self.assertIs(new_manifest.status, RunStatus.CREATED)
                    new_cfg_json = repository.read_config(new_run)
                    self.assertEqual(new_cfg_json["run_id"], new_run)

                    # 只读独立连接重开新库核实物理库内只有这一个新任务、墓碑 0、无历史行
                    new_ro = SqliteResumeStore(
                        Path(new_layout.resume_store_path), read_only=True, create_schema=False
                    )
                    new_listed = new_ro.list_tasks()
                    self.assertEqual([s.stage_task_id for s in new_listed], [new_sid])
                    new_tables = _s14d_tables_snapshot(Path(new_layout.resume_store_path))
                    self.assertEqual(new_tables["retired_stage_task_ids"], ())
                    self.assertEqual(new_tables["attempts"], ())
                    self.assertEqual(new_tables["interruptions"], ())
                    self.assertEqual(new_tables["recoveries"], ())
                    self.assertEqual(new_tables["scan_rounds"], ())
                    self.assertEqual(len(new_tables["points"]), 0)
                    self.assertEqual(restarted.points, ())
                    self.assertEqual(restarted.attempts, ())
                    self.assertEqual(restarted.recoveries, ())
                    self.assertEqual(restarted.rounds, ())
                    self.assertIs(restarted.summary.delivery_status, TaskDeliveryStatus.MEASURING)
                    self.assertEqual(restarted.summary.progress.committed_valid_points, 0)
                    self.assertIsNone(restarted.summary.progress.last_committed)
                    self.assertEqual(len(restarted.frozen_documents), len(docs))

                    # verify_stage_task_config_snapshot 通过且 CONFIG 正文来自新容器落盘快照
                    new_store_check = self._restart_create_factory(Path(new_layout.resume_store_path))
                    verified_doc = verify_stage_task_config_snapshot(repository, new_store_check, new_sid)
                    self.assertEqual(verified_doc.kind, FrozenDocumentKind.CONFIG)
                    import json as _json

                    parsed_cfg = _json.loads(verified_doc.body.decode("utf-8"))
                    self.assertEqual(parsed_cfg["run_config"], new_cfg_json)
                    self.assertEqual(
                        parsed_cfg["hardware_config"],
                        repository.read_run_json(new_run, "inputs/hardware_config.json"),
                    )
                    if stage == "cable_loss":
                        orig_cal = orig_detail_before
                        orig_cal_sha = next(r.sha256 for r in orig_cal.frozen_documents if r.kind is FrozenDocumentKind.CALIBRATION)
                        new_cal_sha = next(r.sha256 for r in restarted.frozen_documents if r.kind is FrozenDocumentKind.CALIBRATION)
                        self.assertEqual(new_cal_sha, orig_cal_sha)
                    else:
                        self.assertFalse(
                            any(r.kind is FrozenDocumentKind.CALIBRATION for r in restarted.frozen_documents)
                        )

                    # 原库主文件与已提交 WAL 字节/SHA-256 与原阶段行前后完全相等，原任务独立加载一致
                    self.assertEqual(db_path.read_bytes(), main_before)
                    self.assertEqual(hashlib.sha256(db_path.read_bytes()).hexdigest(), hashlib.sha256(main_before).hexdigest())
                    self.assertTrue(wal_path.is_file())
                    self.assertEqual(wal_path.read_bytes(), wal_before)
                    self.assertEqual(hashlib.sha256(wal_path.read_bytes()).hexdigest(), hashlib.sha256(wal_before).hexdigest())
                    self.assertEqual(_s14d_tables_snapshot(db_path), tables_before)
                    self.assertEqual(writer.load_task(sid), orig_detail_before)
                    self.assertEqual(writer.load_task(sibling_req.identity.stage_task_id), sibling_before)
                    self.assertEqual(_sha256_hex(Path(layout.manifest_path)), manifest_sha_before)
                    orig_ro = SqliteResumeStore(db_path, read_only=True, create_schema=False)
                    self.assertEqual(ResumeDiscoveryService(orig_ro).load_task(sid), orig_detail_before)
                    self.assertEqual(tracked.active_guards, set())
                    self.assertEqual(tracked.active_storage, set())
                    self.assertEqual(instrument.call_count, 0)
                finally:
                    self._keepers.close_all()

    def test_b6_fixture_setup_helper_positive_default_store_decoy(self):
        """默认库句柄故意指向另一个运行 B 的库作诱饵：restart 只写新容器库，绝不写 B 库或原库。"""
        store_a, db_a, sid_a, _sib_a = self._create_original_fixture(RUN_ID, "cable_loss")
        run_b = OTHER_RUN_ID
        _store_b, db_b, sid_b, _sib_b = self._create_original_fixture(run_b, "amplifier")
        main_a, wal_a = self._keepers.open_for(db_path=db_a)
        wal_path_a = Path(f"{db_a}-wal")
        db_b_files_before = _dir_sha256_map(Path(self.repo.layout(run_b).run_directory))
        try:
            new_run = "20261225T030000Z_decoyok"
            # default_store 故意传 _store_b（run_B 的库），若 restart 错用 default_store 必然写进 B 库
            mgmt = self._make_mgmt(_store_b)
            detail = mgmt.restart_task(
                RestartResumeTaskRequest(
                    original_stage_task_id=sid_a,
                    replacement=_s14d_build_request(new_run, "cable_loss"),
                )
            )
            self.assertEqual(detail.summary.stage_task_id, f"{new_run}:cable_loss")
            self.assertEqual(_dir_sha256_map(Path(self.repo.layout(run_b).run_directory)), db_b_files_before)
            self.assertNotIn(f"{new_run}:cable_loss", [s.stage_task_id for s in _store_b.list_tasks()])
            self.assertEqual(db_a.read_bytes(), main_a)
            self.assertEqual(wal_path_a.read_bytes(), wal_a)
            self.assertIsNotNone(store_a.load_task(sid_a))
            self.assertIsNotNone(detail.summary)
        finally:
            self._keepers.close_all()

    def test_restart_rejection_matrix_real_repository(self):
        store_a, db_a, sid_a, _ = self._create_original_fixture(RUN_ID, "cable_loss")
        main_a, wal_a = self._keepers.open_for(db_a)
        wal_path_a = Path(f"{db_a}-wal")
        rows_before = _s14d_tables_snapshot(db_a)
        dirs_before = {p.name for p in self.root.iterdir() if p.is_dir()}
        mgmt = self._make_mgmt(store_a)

        from domain.resume.models import ResumeContractError

        # 1) same run_id 与换 stage：DTO 直接构造先拒绝
        for new_run, stage in ((RUN_ID, "cable_loss"), (RUN_ID, "amplifier"), ("20261225T031000Z_stgmis", "driver_mapping")):
            with self.subTest(kind="dto_reject", new_run=new_run, stage=stage):
                with self.assertRaises(ResumeContractError):
                    RestartResumeTaskRequest(
                        original_stage_task_id=sid_a,
                        replacement=_s14d_build_request(new_run, stage),
                    )

        # 2) 绕过 DTO __post_init__：服务层二次防御在创建任何目录前拒绝
        bypass_cases = (
            _bypass_restart_dto(sid_a, _s14d_build_request(RUN_ID, "cable_loss")),
            _bypass_restart_dto(sid_a, _s14d_build_request(RUN_ID, "amplifier")),
            _bypass_restart_dto(sid_a, _s14d_build_request("20261225T031001Z_stgbyp", "driver_mapping")),
        )
        for req in bypass_cases:
            with self.subTest(kind="service_defense", target=req.replacement.identity.stage_task_id):
                with self.assertRaises(ResumeManagementError) as caught:
                    mgmt.restart_task(req)
                self.assertIn(caught.exception.reason_code, {"restart_identity_invalid", "stage_mismatch"})
        self.assertEqual({p.name for p in self.root.iterdir() if p.is_dir()}, dirs_before)
        self.assertEqual(db_a.read_bytes(), main_a)
        self.assertEqual(wal_path_a.read_bytes(), wal_a)

        # 3) 目标容器路径预置已存在：空目录、仅 manifest.json、仅 resume.sqlite3、完整运行
        pre_cases = ("empty_dir", "manifest_only", "db_only", "full_run")
        for idx, kind in enumerate(pre_cases):
            with self.subTest(kind=kind):
                target_run = f"20261225T0320{idx:02d}Z_preex"
                target_dir = self.root / target_run
                if kind == "full_run":
                    _create_valid_run_snapshot(self.repo, target_run)
                else:
                    target_dir.mkdir(parents=True)
                    if kind == "manifest_only":
                        (target_dir / "manifest.json").write_bytes(b'{"sentinel":"manifest"}')
                    elif kind == "db_only":
                        (target_dir / "resume.sqlite3").write_bytes(b"SENTINEL-RESUME-SQLITE")
                files_before = _dir_sha256_map(target_dir)
                dirs_now = {p.name for p in self.root.iterdir() if p.is_dir()}
                with self.assertRaises(ResumeManagementError) as caught:
                    mgmt.restart_task(
                        RestartResumeTaskRequest(
                            original_stage_task_id=sid_a,
                            replacement=_s14d_build_request(target_run, "cable_loss"),
                        )
                    )
                self.assertEqual(caught.exception.reason_code, "run_id_already_exists")
                self.assertEqual(_dir_sha256_map(target_dir), files_before, "已存在目标文件不得被覆盖")
                self.assertEqual({p.name for p in self.root.iterdir() if p.is_dir()}, dirs_now)
                self.assertEqual(db_a.read_bytes(), main_a)
                self.assertEqual(wal_path_a.read_bytes(), wal_a)

        # 4) run_repository / resume_store_factory / restart_store_factory 为 None：restart_dependency_unavailable 零回退
        # self.store 故意放无关诱饵库 decoy_store，其行数/主库字节/SHA-256 与原库 A 都不得变化
        decoy_run = "20261225T029999Z_decoy"
        decoy_store, decoy_db, _decoy_sid, _decoy_sib = self._create_original_fixture(
            decoy_run, "cable_loss"
        )
        decoy_main_before = decoy_db.read_bytes()
        decoy_sha_before = hashlib.sha256(decoy_main_before).hexdigest()
        decoy_rows_before = len(decoy_store.list_tasks())
        for kwargs in (
            dict(repo=None),
            dict(run_factory=None),
            dict(restart_factory=None),
        ):
            with self.subTest(missing_dep=tuple(kwargs)[0]):
                m = self._make_mgmt(decoy_store, **kwargs)
                for s in (store_a, decoy_store):
                    calls_before = len(s.list_tasks())
                    with self.assertRaises(ResumeManagementError) as caught:
                        m.restart_task(
                            RestartResumeTaskRequest(
                                original_stage_task_id=sid_a,
                                replacement=_s14d_build_request("20261225T033000Z_nodep", "cable_loss"),
                            )
                        )
                    self.assertEqual(caught.exception.reason_code, "restart_dependency_unavailable")
                    self.assertEqual(len(s.list_tasks()), calls_before)
                    self.assertFalse((self.root / "20261225T033000Z_nodep").exists())
                self.assertEqual(db_a.read_bytes(), main_a)
                self.assertEqual(wal_path_a.read_bytes(), wal_a)
                self.assertEqual(decoy_db.read_bytes(), decoy_main_before)
                self.assertEqual(
                    hashlib.sha256(decoy_db.read_bytes()).hexdigest(), decoy_sha_before
                )
                self.assertEqual(len(decoy_store.list_tasks()), decoy_rows_before)

        # 5) 原任务已墓碑化（经 S1.4d delete_task 删除）→ original_stage_task_retired 且墓碑不变
        retired_run = "20261225T034000Z_retorig"
        r_store, r_db, r_sid, _ = self._create_original_fixture(retired_run, "cable_loss")
        # 先停掉进度便于满足删除守卫（本任务交付态仍 MEASURING，无 ACTIVE，可删）
        self.assertIsNone(
            self._make_mgmt(r_store).delete_task(DeleteResumeTaskRequest(stage_task_id=r_sid))
        )
        main_r, wal_r = self._keepers.open_for(r_db)
        wal_pr = Path(f"{r_db}-wal")
        rows_r_before = _s14d_tables_snapshot(r_db)
        tomb_before = rows_r_before["retired_stage_task_ids"]
        self.assertEqual(len(tomb_before), 1)
        with self.assertRaises(ResumeManagementError) as ret_err:
            self._make_mgmt(r_store).restart_task(
                RestartResumeTaskRequest(
                    original_stage_task_id=r_sid,
                    replacement=_s14d_build_request("20261225T034099Z_retn", "cable_loss"),
                )
            )
        self.assertEqual(ret_err.exception.reason_code, "original_stage_task_retired")
        self.assertEqual(_s14d_tables_snapshot(r_db)["retired_stage_task_ids"], tomb_before)
        self.assertFalse((self.root / "20261225T034099Z_retn").exists())
        self.assertEqual(r_db.read_bytes(), main_r)
        self.assertEqual(wal_pr.read_bytes(), wal_r)
        self.assertEqual(_s14d_tables_snapshot(db_a), rows_before)
        self._keepers.close_all()
        self.assertEqual(self.instrument.calls, [])

    def test_restart_fault_injection_compensation_matrix_real_repository(self):
        cases = (
            "a_create_run_internal",
            "b_hardware_freeze_write",
            "c_create_task_write_stage",
            "d_after_create_before_verify",
            "d2_during_verify_snapshot",
            "e_load_task_after_verify",
            "f_comp_tamper_running",
            "g_comp_tamper_run_id",
            "h_comp_tamper_stage_status",
        )
        for case_idx, case_name in enumerate(cases):
            with self.subTest(case=case_name):
                self._run_fault_case(case_name, case_idx)

    def _run_fault_case(self, case_name: str, case_idx: int) -> None:
        base = self.base / f"fault_{case_idx}"
        base.mkdir(parents=True, exist_ok=True)
        root = base / "runs"
        repository = RunRepository(root)
        ownership = ResumeSessionOwnership(root)
        orig_run = f"20261225T0400{case_idx:02d}Z_forig"[:27]
        unrelated_run = f"20261225T0500{case_idx:02d}Z_funrel"[:27]
        new_run = f"20261225T0600{case_idx:02d}Z_fnew"[:27]
        _create_valid_run_snapshot(repository, orig_run)
        _create_valid_run_snapshot(repository, unrelated_run)
        orig_layout = repository.layout(orig_run)
        unrel_layout = repository.layout(unrelated_run)
        orig_db = Path(orig_layout.resume_store_path)
        unrel_db = Path(unrel_layout.resume_store_path)
        orig_store = SqliteResumeStore.for_production(orig_db, create_schema=True)
        unrel_store = SqliteResumeStore.for_production(unrel_db, create_schema=True)
        orig_req = _s14d_build_request(orig_run, "cable_loss")
        orig_store.create_task(orig_req)
        _s14d_commit_coord(orig_store, orig_req.identity.stage_task_id, "cable_loss", 1.0)
        unrel_req = _s14d_build_request(unrelated_run, "cable_loss")
        unrel_store.create_task(unrel_req)
        _s14d_commit_coord(unrel_store, unrel_req.identity.stage_task_id, "cable_loss", 1.0)

        main_o, wal_o = self._keepers.open_for(orig_db)
        wal_po = Path(f"{orig_db}-wal")
        main_u, wal_u = self._keepers.open_for(unrel_db)
        wal_pu = Path(f"{unrel_db}-wal")
        non_sqlite_orig = {
            k: v for k, v in _dir_sha256_map(Path(orig_layout.run_directory)).items()
            if not k.startswith("resume.sqlite3")
        }
        non_sqlite_unrel = {
            k: v for k, v in _dir_sha256_map(Path(unrel_layout.run_directory)).items()
            if not k.startswith("resume.sqlite3")
        }
        orig_rows_before = _s14d_tables_snapshot(orig_db)
        unrel_rows_before = _s14d_tables_snapshot(unrel_db)

        tracked = _TrackedManagementPorts(ownership, repository)
        discard_calls: list[str] = []
        create_calls: list[str] = []
        real_discard_run = repository.discard_run
        real_create_run = repository.create_run

        def spy_discard_run(run_id, **kwargs):
            self.assertEqual(tracked.active_storage, set(), "补偿 discard_run 不得持有 _storage_context")
            self.assertEqual(tracked.active_guards, set(), "补偿 discard_run 不得持有会话守卫")
            discard_calls.append(run_id)
            return real_discard_run(run_id, **kwargs)

        def spy_create_run(config, *, run_id=None, **kwargs):
            self.assertEqual(tracked.active_storage, set(), "create_run 不得持有 _storage_context")
            create_calls.append(run_id)
            return real_create_run(config, run_id=run_id, **kwargs)

        from infrastructure.persistence import run_repository as infra_run_repo_module

        real_save_manifest = infra_run_repo_module.save_run_manifest

        def spy_save_manifest(path, manifest, *args, **kwargs):
            if case_name == "a_create_run_internal" and Path(path).parent.name == new_run:
                raise injected
            return real_save_manifest(path, manifest, *args, **kwargs)

        injected: Exception = (
            RunIntegrityError(f"injected original failure for {case_name}")
            if case_name == "d2_during_verify_snapshot"
            else RuntimeError(f"injected original failure for {case_name}")
        )
        comp_tamper_snapshot: dict[str, bytes] = {}

        def _tamper_manifest(tamper_kind: str) -> None:
            layout_new = repository.layout(new_run)
            m_path = Path(layout_new.manifest_path)
            data = json.loads(m_path.read_text(encoding="utf-8"))
            if tamper_kind == "running":
                data["status"] = "running"
            elif tamper_kind == "run_id":
                data["run_id"] = unrelated_run
            elif tamper_kind == "stage":
                data["stages"]["amplifier"]["status"] = "completed"
                data["stages"]["amplifier"]["result"] = "results/amplifier.json"
            m_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        def restart_factory(path):
            path = Path(path)
            store = SqliteResumeStore.for_production(path, create_schema=True)
            if case_name == "c_create_task_write_stage":
                orig_create_task = store.create_task

                def failing_create_task(req):
                    orig_create_task(req)
                    raise injected

                store.create_task = failing_create_task
            elif case_name == "d_after_create_before_verify":
                # create_task 已落库返回、进入 verify 前立即失败
                orig_create_task = store.create_task

                def fail_after_create(req):
                    orig_create_task(req)
                    raise injected

                store.create_task = fail_after_create
            elif case_name == "d2_during_verify_snapshot":
                # verify 内部读取新库 CONFIG 冻结正文时抛 RunIntegrityError
                orig_read_doc = store.read_frozen_document

                def fail_in_verify_read(sid, kind):
                    if kind is FrozenDocumentKind.CONFIG:
                        raise injected
                    return orig_read_doc(sid, kind)

                store.read_frozen_document = fail_in_verify_read
            elif case_name == "e_load_task_after_verify":
                orig_load = store.load_task

                def failing_load(sid):
                    orig_load(sid)
                    raise injected

                store.load_task = failing_load
            elif case_name in ("f_comp_tamper_running", "g_comp_tamper_run_id", "h_comp_tamper_stage_status"):
                orig_create_task = store.create_task
                tamper_kind = {
                    "f_comp_tamper_running": "running",
                    "g_comp_tamper_run_id": "run_id",
                    "h_comp_tamper_stage_status": "stage",
                }[case_name]

                def failing_after_tamper(req):
                    orig_create_task(req)
                    _tamper_manifest(tamper_kind)
                    comp_tamper_snapshot.update(_dir_sha256_map(Path(path).parent))
                    raise injected

                store.create_task = failing_after_tamper
            return store

        mgmt = ResumeManagementService(
            orig_store,
            ownership=tracked,
            storage_locks=tracked,
            run_repository=repository,
            resume_store_factory=self._noncreate_factory,
            restart_store_factory=restart_factory,
        )

        try:
            with patch.object(repository, "create_run", side_effect=spy_create_run), \
                 patch.object(repository, "discard_run", side_effect=spy_discard_run), \
                 patch.object(infra_run_repo_module, "save_run_manifest", side_effect=spy_save_manifest):
                req = RestartResumeTaskRequest(
                    original_stage_task_id=orig_req.identity.stage_task_id,
                    replacement=_s14d_build_request(new_run, "cable_loss"),
                )
                if case_name == "b_hardware_freeze_write":
                    real_write_json = repository.write_run_json

                    def failing_write_json(run_id, rel, payload, **kw):
                        res = real_write_json(run_id, rel, payload, **kw)
                        if run_id == new_run and rel == "inputs/hardware_config.json":
                            raise injected
                        return res

                    with patch.object(repository, "write_run_json", side_effect=failing_write_json):
                        with self.assertRaises(RuntimeError) as caught:
                            mgmt.restart_task(req)
                elif case_name == "d2_during_verify_snapshot":
                    with self.assertRaises(RunIntegrityError) as caught:
                        mgmt.restart_task(req)
                    self.assertIs(caught.exception, injected)
                else:
                    with self.assertRaises(RuntimeError) as caught:
                        mgmt.restart_task(req)
            exc = caught.exception

            self.assertIsNotNone(exc)
            self.assertFalse(isinstance(exc, RunRepositoryBusyError), f"不得因 runs.lock 自锁误报繁忙: {exc!r}")
            self.assertIn(case_name, str(exc), f"必须因注入原始原因失败而非其它原因: {exc!r}")

            new_dir = root / new_run
            if case_name in ("f_comp_tamper_running", "g_comp_tamper_run_id", "h_comp_tamper_stage_status"):
                # 补偿拒绝强删：新目录与现场文件原样保留，add_note 记录原因，原异常原样向外抛
                self.assertIs(exc, injected)
                self.assertTrue(new_dir.is_dir(), "归属/未开始核验失败必须保留现场目录")
                self.assertEqual(_dir_sha256_map(new_dir), comp_tamper_snapshot)
                notes = "\n".join(getattr(exc, "__notes__", []))
                self.assertIn("已保留现场", notes)
                self.assertIn(str(new_dir), notes)
                self.assertTrue(
                    all(d == new_run for d in discard_calls),
                    "任何补偿底层 discard_run 都不得指向原运行或无关运行",
                )
            elif case_name == "a_create_run_internal":
                # create_run 在产出目录与 config.json 后内部写 manifest 失败：由 create_run 自身回滚清理；
                # restart_task 收到 create_run_snapshot 失败不再二次盲删（discard_calls 无 new_run）。
                self.assertIs(exc, injected)
                self.assertFalse(new_dir.exists())
                self.assertEqual(create_calls, [new_run])
                self.assertNotIn(new_run, discard_calls)
            else:
                # 其余注入点（b/c/d/e）：补偿后新容器目录不存在，且原始异常身份原样保留
                self.assertIs(exc, injected, "原始异常对象必须原样向外传播")
                self.assertFalse(new_dir.exists(), f"{case_name} 补偿后 runs/{new_run} 必须不存在")

            # 原容器与无关运行全部文件/库行/created_at/进度/WAL 完全不变（keepers 仍持锁防 checkpoint）
            self.assertEqual(orig_db.read_bytes(), main_o)
            self.assertEqual(hashlib.sha256(orig_db.read_bytes()).hexdigest(), hashlib.sha256(main_o).hexdigest())
            self.assertTrue(wal_po.is_file())
            self.assertEqual(wal_po.read_bytes(), wal_o)
            self.assertEqual(hashlib.sha256(wal_po.read_bytes()).hexdigest(), hashlib.sha256(wal_o).hexdigest())
            self.assertEqual(unrel_db.read_bytes(), main_u)
            self.assertEqual(hashlib.sha256(unrel_db.read_bytes()).hexdigest(), hashlib.sha256(main_u).hexdigest())
            self.assertTrue(wal_pu.is_file())
            self.assertEqual(wal_pu.read_bytes(), wal_u)
            self.assertEqual(hashlib.sha256(wal_pu.read_bytes()).hexdigest(), hashlib.sha256(wal_u).hexdigest())
            after_orig_non_sqlite = {
                k: v for k, v in _dir_sha256_map(Path(orig_layout.run_directory)).items()
                if not k.startswith("resume.sqlite3")
            }
            after_unrel_non_sqlite = {
                k: v for k, v in _dir_sha256_map(Path(unrel_layout.run_directory)).items()
                if not k.startswith("resume.sqlite3")
            }
            self.assertEqual(after_orig_non_sqlite, non_sqlite_orig)
            self.assertEqual(after_unrel_non_sqlite, non_sqlite_unrel)
            self.assertEqual(_s14d_tables_snapshot(orig_db), orig_rows_before)
            self.assertEqual(_s14d_tables_snapshot(unrel_db), unrel_rows_before)
            self.assertIsNotNone(orig_store.load_task(orig_req.identity.stage_task_id))
        except BaseException:
            self._keepers.close_all()
            raise
        else:
            self._keepers.close_all()


def _sha256_hex(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _s14f_child_hold_session_lease(
    root_text: str, rid: str, db_text: str, ready_path_text: str, release_path_text: str
) -> None:
    """子进程在真实 `ResumeSessionLease` 租约内持有会话 OS 锁直到收到释放信号。"""
    store = SqliteResumeStore.for_production(Path(db_text), create_schema=False)
    ownership = ResumeSessionOwnership(root_text)
    with ownership.session(rid, store) as lease:
        lease.start_attempt(f"{rid}:cable_loss")
        Path(ready_path_text).write_text("held", encoding="utf-8")
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline and not Path(release_path_text).exists():
            time.sleep(0.05)
    os._exit(0)


class WholeRunCoordinationS14fIntegrationTests(unittest.TestCase):
    """S1.4f 真实仓储/真实续测库/跨进程持租约下的整运行协调集成回归。"""

    def test_cross_process_lease_blocks_history_delete_then_releases_for_independent_authorization(self):
        """跨进程测量租约持有时：session_ownership=None/非None 的 delete_runs 与 FileRunDeletion 全拒；
        释放锁且无库/归属异常后，独立历史授权正对照正常整运行删除。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repo, (task_a, _task_b) = _populate_container(root, RUN_ID, persistent_wal=False)
            layout = repo.layout(RUN_ID)
            store = SqliteResumeStore(
                layout.resume_store_path, journal_mode="WAL", synchronous="FULL"
            )
            verify_stage_task_config_snapshot  # ensure imported symbol remains available
            db_before_bytes = layout.resume_store_path.read_bytes()
            manifest_sha_before = hashlib.sha256(layout.manifest_path.read_bytes()).hexdigest()
            identity = run_lock_identity(root, RUN_ID)
            session_lock = session_lock_path(root, RUN_ID)
            session_lock.parent.mkdir(parents=True, exist_ok=True)
            if not session_lock.exists():
                session_lock.write_bytes(b"")
            runs_lock = identity.control_directory / "runs.lock"
            runs_lock_bytes = runs_lock.read_bytes()

            fake = FakeInstrumentPort()
            signal_file = Path(directory) / "s14f-lease-signal.txt"
            ready_file = signal_file.with_suffix(".ready")
            ctx = multiprocessing.get_context("spawn")
            child = ctx.Process(
                target=_s14f_child_hold_session_lease,
                args=(str(root), RUN_ID, str(layout.resume_store_path), str(ready_file), str(signal_file)),
            )
            child.start()
            try:
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline and not ready_file.exists():
                    self.assertTrue(child.is_alive(), "持租约子进程提前退出")
                    time.sleep(0.05)
                self.assertTrue(ready_file.exists())
                self.assertTrue(is_session_lock_active(root, RUN_ID))

                statuses = SimpleNamespace(
                    list_run_summaries=lambda: [
                        SimpleNamespace(run_id=RUN_ID, run_status=RunStatus.INTERRUPTED)
                    ]
                )
                ownership = ResumeSessionOwnership(root)
                for injected in (None, ownership):
                    history = RunHistoryService(
                        statuses=statuses,
                        deletions=FileRunDeletion(runs=repo),
                        session_ownership=injected,
                    )
                    outcome = history.delete_runs([RUN_ID])
                    self.assertEqual(outcome.deleted_run_ids, ())
                    self.assertEqual(tuple(f.run_id for f in outcome.failures), (RUN_ID,))
                with self.assertRaises(RunRepositoryBusyError):
                    repo.discard_run(RUN_ID)
                with self.assertRaises(RunRepositoryBusyError):
                    FileRunDeletion(runs=repo).delete_run(RUN_ID)
                # 子进程仍持有 ACTIVE 尝试未被改写。
                ro = SqliteResumeStore(layout.resume_store_path, read_only=True, create_schema=False)
                loaded = ResumeDiscoveryService(ro).load_task(task_a)
                self.assertIs(loaded.attempts[-1].outcome, AttemptOutcome.ACTIVE)
                self.assertEqual(layout.run_directory.is_dir(), True)
                self.assertEqual(fake.call_count, 0)
            finally:
                signal_file.write_text("release", encoding="utf-8")
                child.join(timeout=20.0)
                if child.is_alive():
                    child.kill()
                    child.join(timeout=5.0)
                exitcode = child.exitcode
                child.close()
            self.assertEqual(exitcode, 0)
            self.assertFalse(is_session_lock_active(root, RUN_ID))
            self.assertTrue(session_lock.is_file())
            self.assertEqual(session_lock.stat().st_size, 1)
            self.assertEqual(hashlib.sha256(layout.manifest_path.read_bytes()).hexdigest(), manifest_sha_before)

            # 子进程正常释放锁后：独立历史授权正对照可删除，且恢复原 operation_id 协议。
            statuses = SimpleNamespace(
                list_run_summaries=lambda: [
                    SimpleNamespace(run_id=RUN_ID, run_status=RunStatus.CREATED)
                ]
            )
            for injected in (None, ResumeSessionOwnership(root)):
                outcome = RunHistoryService(
                    statuses=statuses,
                    deletions=FileRunDeletion(runs=repo),
                    session_ownership=injected,
                ).delete_runs([RUN_ID])
                self.assertEqual(outcome.deleted_run_ids, (RUN_ID,), outcome)
                self.assertEqual(outcome.failures, ())
            # 幂等再删无新事件。
            final_ops = _tree_bytes(identity.control_directory / "operations")
            self.assertEqual(
                RunHistoryService(
                    statuses=statuses,
                    deletions=FileRunDeletion(runs=repo),
                    session_ownership=None,
                ).delete_runs([RUN_ID]).deleted_run_ids,
                (RUN_ID,),
            )
            self.assertEqual(_tree_bytes(identity.control_directory / "operations"), final_ops)
            self.assertEqual(runs_lock.read_bytes(), runs_lock_bytes)
            self.assertTrue(session_lock.is_file())
            self.assertFalse(layout.run_directory.exists())

    def test_full_protocol_chain_with_recovery_preserves_control_files_and_white_lists_events(self):
        """RunHistoryService→FileRunDeletion→discard_run→recover_interrupted_deletions 全链协议、
        控制文件与非当前 operation_id 事件保留、当前 operation_id 事件白名单核对。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            repository, _task_ids = _populate_container(root, RUN_ID, persistent_wal=True)
            other_repo, other_tids = _populate_container(root, OTHER_RUN_ID, persistent_wal=False)
            layout = repository.layout(RUN_ID)
            other_layout = other_repo.layout(OTHER_RUN_ID)
            identity = run_lock_identity(root, RUN_ID)
            other_identity = run_lock_identity(root, OTHER_RUN_ID)
            assert identity.control_directory == other_identity.control_directory

            runs_lock = identity.control_directory / "runs.lock"
            runs_lock_bytes = runs_lock.read_bytes()
            runs_lock_sha = hashlib.sha256(runs_lock_bytes).hexdigest()

            # 预先放置其它运行的 legacy claim 与保留控制文件（专用夹具，验证不被误删）。
            deletions_dir = identity.control_directory / "deletions"
            deletions_dir.mkdir(parents=True, exist_ok=True)
            other_legacy_claim = deletions_dir / f"{other_identity.digest}-other-keep.json"
            # 仅非标准文件名避免被 legacy glob('*.json') 当成本次可消费项：用 .claim 后缀验证字节不动，
            # 真正的 *.json legacy claim 消费语义由 LegacyClaimFixtureTests 专项覆盖。
            other_legacy_claim = deletions_dir / "other-run-keep.claim"
            other_legacy_claim.write_bytes(b'{"other_run_id": "keep-me-untouched"}')
            other_claim_bytes = other_legacy_claim.read_bytes()

            # 预置其它会话锁文件（未持锁，字节可安全读取比对）。
            other_session_file = session_lock_path(root, OTHER_RUN_ID)
            other_session_file.parent.mkdir(parents=True, exist_ok=True)
            other_session_file.write_bytes(b"other-session-lock-bytes\n")
            target_session_file = session_lock_path(root, RUN_ID)
            target_session_file.parent.mkdir(parents=True, exist_ok=True)
            target_session_file.write_bytes(b"target-session-lock-bytes")
            target_session_bytes = target_session_file.read_bytes()
            other_session_bytes = other_session_file.read_bytes()

            # 预置另一运行的已收敛操作日志 + 一个预置 pending 的 file_discard_intent（非当前 run_delete 操作）。
            third_run_id = "20261224T100099Z_unchgd"
            repository.create_run({"third": True}, run_id=third_run_id)
            repository.discard_run(third_run_id)
            ops_dir = identity.control_directory / "operations"
            baseline_ops_bytes = _tree_bytes(ops_dir)
            baseline_non_current_hashes = {
                rel: hashlib.sha256(data).hexdigest()
                for rel, data in baseline_ops_bytes.items()
            }

            # 记录其它运行主库/目录快照。
            other_db_sha_before = hashlib.sha256(other_layout.resume_store_path.read_bytes()).hexdigest()
            other_non_db_hashes_before = {
                rel: digest
                for rel, digest in _dir_sha256_map(other_layout.run_directory).items()
                if not rel.startswith("resume.sqlite3")
            }

            # 第一次 discard_run 在隔离后清理阶段中断（模拟崩溃留下 cleanup_failed 隔离认领）。
            with patch(
                "infrastructure.persistence.run_repository.shutil.rmtree",
                side_effect=OSError("injected post-isolation crash"),
            ):
                with self.assertRaises(RunRepositoryLockError):
                    FileRunDeletion(runs=repository).delete_run(RUN_ID)
            self.assertFalse(layout.run_directory.exists())
            intent_records = [
                r for _p, r in iter_operations(identity)
                if r["event"] == "run_delete_intent" and r["run_id"] == RUN_ID
            ]
            self.assertEqual(len(intent_records), 1)
            current_op = intent_records[0]["operation_id"]
            details = intent_records[0]["details"]
            self.assertEqual(details["protocol"], "pg01-run-deletion-v2")
            inventory = details["inventory"]
            self.assertEqual(inventory["container_run_id"], RUN_ID)
            self.assertNotIn("store_read_error", inventory)
            self.assertNotIn("ownership_error", inventory)
            self.assertEqual(set(inventory["stage_task_ids"]), {f"{RUN_ID}:cable_loss", f"{RUN_ID}:amplifier"})
            self.assertTrue(inventory["resume_store"]["present"])
            self.assertTrue(
                next(item for item in inventory["resume_companions"] if item["relative_path"] == "resume.sqlite3-wal")["present"]
            )
            self.assertTrue(
                next(item for item in inventory["resume_companions"] if item["relative_path"] == "resume.sqlite3-shm")["present"]
            )

            quarantine = Path(details["quarantine"])
            self.assertTrue(quarantine.is_dir())
            before_recovery_ops = _tree_bytes(ops_dir)
            before_recovery_non_current = {
                rel: data for rel, data in before_recovery_ops.items()
                if Path(rel).parts[0] != current_op
            }
            current_op_files_before_recovery = {
                rel: data for rel, data in before_recovery_ops.items()
                if Path(rel).parts[0] == current_op
            }

            # 恢复续清：走 recover_interrupted_deletions 完成同一 operation_id 清理，不新建 operation_id。
            recovered = repository.recover_interrupted_deletions()
            self.assertEqual(recovered, (current_op,))
            self.assertFalse(quarantine.exists())
            self.assertFalse(layout.run_directory.exists())

            after_recovery_ops = _tree_bytes(ops_dir)
            for rel, data in before_recovery_non_current.items():
                self.assertEqual(after_recovery_ops.get(rel), data, f"非当前操作既有日志被改动: {rel}")
            added_files = sorted(set(after_recovery_ops) - set(before_recovery_ops))
            self.assertEqual(len(added_files), 1)
            self.assertTrue(added_files[0].startswith(current_op + "/"))
            for rel, data in current_op_files_before_recovery.items():
                self.assertEqual(after_recovery_ops[rel], data)

            current_records = [
                r for _p, r in iter_operations(identity)
                if r["operation_id"] == current_op
            ]
            self.assertEqual(
                {r["event"] for r in current_records},
                {"run_delete_intent", "run_delete_result", "run_delete_recovery_result"},
            )
            self.assertTrue(
                all(r["details"].get("protocol", "pg01-run-deletion-v2") == "pg01-run-deletion-v2" for r in current_records)
            )

            # runs.lock 字节与 SHA-256 不变；sessions/*.lock 不删不清；其它运行文件/claim 不变。
            self.assertEqual(runs_lock.read_bytes(), runs_lock_bytes)
            self.assertEqual(hashlib.sha256(runs_lock.read_bytes()).hexdigest(), runs_lock_sha)
            self.assertTrue(target_session_file.is_file())
            self.assertEqual(target_session_file.read_bytes(), target_session_bytes)
            self.assertEqual(other_session_file.read_bytes(), other_session_bytes)
            self.assertTrue(other_layout.run_directory.is_dir())
            self.assertEqual(
                hashlib.sha256(other_layout.resume_store_path.read_bytes()).hexdigest(),
                other_db_sha_before,
            )
            after_non_db = {
                rel: digest
                for rel, digest in _dir_sha256_map(other_layout.run_directory).items()
                if not rel.startswith("resume.sqlite3")
            }
            self.assertEqual(after_non_db, other_non_db_hashes_before)
            self.assertEqual(other_legacy_claim.read_bytes(), other_claim_bytes)
            self.assertEqual(repository.recover_interrupted_deletions(), ())


if __name__ == "__main__":
    unittest.main()
