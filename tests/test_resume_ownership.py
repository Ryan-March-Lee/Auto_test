"""S1.4 会话排他所有权、尝试异常推断与只读/管理写入协调单元测试。

覆盖范围（不触发真实硬件，全部在临时目录与进程内/线程间完成）：

- 会话锁固定落点、跨线程排他、同线程重入计数、锁文件不清空不删除；
- 非阻塞会话状态探测不创建文件、不抢占活动会话所有权；
- 锁顺序「会话守卫 -> 短存储锁」不反向阻塞；
- 只在取得会话所有权后关闭遗留 ``ACTIVE`` 尝试，时间/原因未知如实写未知，
  已结束尝试永不改写，点与进度保持最后提交；
- 只读发现/列举/加载不取得会话锁、不写库、不触碰仪器；
- 管理写入服务实现 S1.1 冻结 ``ResumeManagementPort``，活动会话拒绝并发继续/
  删除/重命名，重新开始保留原阶段任务存档，fake 仪器端口调用计数恒为 0。
"""

from __future__ import annotations

import hashlib
import threading
import tempfile
import unittest
from pathlib import Path

from application.dto.resume import (
    CreateResumeTaskRequest,
    DeleteResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    RenameResumeTaskRequest,
    RestartResumeTaskRequest,
    ResumeSafetyCheckRequest,
)
from application.ports.resume_management import (
    ResumeDiscoveryPort,
    ResumeManagementPort,
)
from application.ports.run_repository import (
    RunRepositoryBusyError,
    RunStorageLockPort,
    SessionOwnershipPort,
)
from application.ports.resume_store import ResumeStoreError
from application.resume.management_service import (
    ResumeDiscoveryService,
    ResumeManagementError,
    ResumeManagementService,
    reconcile_unclosed_attempts,
)
from domain.resume.models import (
    AttemptOutcome,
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
    TaskDeliveryStatus,
)
from infrastructure.persistence.resume_session_lock import (
    ResumeSessionBusyError,
    ResumeSessionOwnership,
    hold_session_lock,
    is_session_lock_active,
    session_lock_path,
)
from infrastructure.persistence.run_coordinator import RunCoordinator, run_lock_identity
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore


RUN_ID = "20261224T080000Z_s14unit"
CREATED_AT = "2026-12-24T08:00:00Z"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()





def _config_document(stage_task_id: str) -> FrozenDocument:
    return FrozenDocument(
        stage_task_id=stage_task_id,
        kind=FrozenDocumentKind.CONFIG,
        schema_version="stage-config/1.0",
        body=b'{"schema_version":"1.0","run_config":{},"hardware_config":{}}',
    )


def _calibration_document(stage_task_id: str) -> FrozenDocument:
    return FrozenDocument(
        stage_task_id=stage_task_id,
        kind=FrozenDocumentKind.CALIBRATION,
        schema_version="1.0",
        body=b'{"path1": 1.0}',
    )


def _grid(stage_task_id: str, stage: str = "cable_loss") -> PlannedMeasurementGrid:
    if stage == "cable_loss":
        return PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=(1.0, 2.0),
            paths=("path1",),
        )
    return PlannedMeasurementGrid(
        stage_task_id=stage_task_id,
        stage=stage,
        frequencies=(1.0, 2.0),
        power_points_dbm=(-5.0, 0.0),
    )


def _create_task(store, run_id: str = RUN_ID, stage: str = "cable_loss") -> str:
    identity = StageTaskIdentity.create(run_id, stage)
    documents = [_config_document(identity.stage_task_id)]
    if stage == "cable_loss":
        documents.append(_calibration_document(identity.stage_task_id))
    store.create_task(
        CreateResumeTaskRequest(
            identity=identity,
            grid=_grid(identity.stage_task_id, stage),
            created_at=CREATED_AT,
            frozen_documents=tuple(documents),
        )
    )
    return identity.stage_task_id


def _commit_point(store, stage_task_id: str, frequency: float = 1.0) -> None:
    stage = stage_task_id.split(":", 1)[1]
    if stage == "cable_loss":
        logical = LogicalPointIdentity(
            stage_task_id=stage_task_id,
            measurement_type="cable_loss",
            scan_round=1,
            frequency_ghz=frequency,
            path="path1",
        )
        completed_path_frequencies = ((("path1"), frequency),)
        completed_paths = ()
    else:
        logical = LogicalPointIdentity(
            stage_task_id=stage_task_id,
            measurement_type="amplifier",
            scan_round=1,
            frequency_ghz=frequency,
            power_dbm=-5.0,
        )
        completed_path_frequencies = ()
        completed_paths = ()
    store.commit_point(
        stage_task_id,
        CommittedPoint(
            point=logical,
            values={"reading_db": -2.5},
            valid=True,
            complete=True,
        ),
        markers=CompletionMarkers(
            stage_task_id=stage_task_id,
            scan_round=1,
            completed_path_frequencies=completed_path_frequencies,
            completed_paths=completed_paths,
        ),
        scan_round=ScanRound(
            stage_task_id=stage_task_id,
            scan_round=1,
            status=ScanRoundStatus.IN_PROGRESS,
            started_at=CREATED_AT,
        ),
    )


class FakeInstrumentRecorder:
    """模拟仪器端口：任何测量/上电/射频动作都计数并立即失败。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def _record(self, name: str) -> None:
        self.calls.append(name)
        raise AssertionError(f"只读/管理路径不得调用仪器: {name}")

    def power_on(self):
        self._record("power_on")

    def set_rf_output(self, enabled: bool):
        self._record("set_rf_output")

    def measure_point(self, point):
        self._record("measure_point")

    def connect(self):
        self._record("connect")


class InMemoryResumeStore:
    """最小只读/写入存档替身，用于验证应用服务只通过端口协调。"""

    def __init__(self) -> None:
        self.summaries: dict[str, object] = {}
        self.details: dict[str, object] = {}
        self.attempts: dict[str, list[AttemptRecord]] = {}
        self.display_names: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []
        self.tombstones: dict[str, dict[str, str]] = {}
        self._retire_counter = 0
        self.frozen_documents: dict[tuple[str, FrozenDocumentKind], FrozenDocument] = {}

    def seed(self, run_id: str, stage: str) -> str:
        identity = StageTaskIdentity.create(run_id, stage)
        from domain.resume.models import ProgressSnapshot

        markers = CompletionMarkers(stage_task_id=identity.stage_task_id, scan_round=1)
        progress = ProgressSnapshot(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            planned_points_total=2,
            committed_valid_points=0,
            markers=markers,
        )
        from application.dto.resume import ResumeTaskSummary
        from domain.resume.models import ResumeLifecycleState

        summary = ResumeTaskSummary(
            identity=identity,
            created_at=CREATED_AT,
            display_name=None,
            delivery_status=TaskDeliveryStatus.MEASURING,
            resume_state=ResumeLifecycleState.MEASURING,
            progress=progress,
            last_interruption=None,
            protection=None,
            frozen_config_sha256="a" * 64,
        )
        self.summaries[identity.stage_task_id] = summary
        self.attempts[identity.stage_task_id] = []
        self._rebuild_detail(identity.stage_task_id)
        return identity.stage_task_id

    def _rebuild_detail(self, stage_task_id: str, *, interruption=None) -> None:
        from dataclasses import replace
        from application.dto.resume import ResumeTaskDetail, ResumeTaskSummary
        from domain.resume.models import ResumeLifecycleState

        summary = self.summaries[stage_task_id]
        attempts = tuple(self.attempts[stage_task_id])
        state = summary.resume_state
        last_interruption = summary.last_interruption if interruption is None else interruption
        if attempts:
            latest = attempts[-1]
            if latest.outcome is AttemptOutcome.ACTIVE:
                state = ResumeLifecycleState.MEASURING
            elif latest.outcome is AttemptOutcome.INTERRUPTED:
                state = ResumeLifecycleState.INTERRUPTED
                last_interruption = latest.interruption
            elif latest.outcome is AttemptOutcome.STOPPED:
                state = ResumeLifecycleState.STOPPED
        name = self.display_names.get(stage_task_id, summary.display_name)
        updated = replace(
            summary,
            resume_state=state,
            last_interruption=last_interruption,
            display_name=name,
        )
        self.summaries[stage_task_id] = updated
        self.details[stage_task_id] = ResumeTaskDetail(
            summary=updated,
            frozen_documents=(),
            rounds=(),
            attempts=attempts,
            recoveries=(),
            points=(),
        )

    def list_tasks(self):
        self.calls.append(("list_tasks", ""))
        return tuple(self.summaries.values())

    def read_summary(self, stage_task_id: str):
        self.calls.append(("read_summary", stage_task_id))
        return self.summaries[stage_task_id]

    def load_task(self, stage_task_id: str):
        self.calls.append(("load_task", stage_task_id))
        return self.details[stage_task_id]

    def save_attempt(self, stage_task_id: str, attempt: AttemptRecord) -> None:
        self.calls.append(("save_attempt", stage_task_id))
        rows = self.attempts.setdefault(stage_task_id, [])
        for index, item in enumerate(rows):
            if item.attempt_id == attempt.attempt_id:
                rows[index] = attempt
                break
        else:
            rows.append(attempt)
            rows.sort(key=lambda item: item.attempt_id)
        self._rebuild_detail(stage_task_id)

    def update_display_name(self, stage_task_id: str, display_name: str):
        self.calls.append(("update_display_name", stage_task_id))
        self.display_names[stage_task_id] = display_name
        self._rebuild_detail(stage_task_id)
        return self.summaries[stage_task_id]

    def retire_unfinished_task(
        self,
        stage_task_id: str,
        *,
        reason_code: str = "unfinished_stage_retired",
    ) -> str:
        if not isinstance(reason_code, str) or not reason_code.strip():
            raise ResumeStoreError(
                "reason_code 必须是非空白字符串",
                stage_task_id=stage_task_id,
                reason_code="invalid_reason_code",
            )
        existing = self.tombstones.get(stage_task_id)
        if existing is not None:
            if stage_task_id in self.summaries:
                raise ResumeStoreError(
                    "内存墓碑与活动摘要并存冲突",
                    stage_task_id=stage_task_id,
                    reason_code="tombstone_active_conflict",
                )
            return str(existing["delete_operation_id"])
        summary = self.summaries.get(stage_task_id)
        if summary is None:
            raise ResumeStoreError(
                f"阶段任务不存在: {stage_task_id}",
                stage_task_id=stage_task_id,
                reason_code="stage_task_not_found",
            )
        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            raise ResumeStoreError(
                f"交付状态非 MEASURING: {summary.delivery_status.value}",
                stage_task_id=stage_task_id,
                reason_code="delivery_state_not_measuring",
            )
        if any(
            item.outcome is AttemptOutcome.ACTIVE
            for item in self.attempts.get(stage_task_id, ())
        ):
            raise ResumeStoreError(
                "存在未核清 ACTIVE 尝试，不在删除中推断关闭",
                stage_task_id=stage_task_id,
                reason_code="active_attempt_unresolved",
            )
        self.calls.append(("retire_unfinished_task", stage_task_id))
        self._retire_counter += 1
        operation_id = f"mem-retire-{self._retire_counter:04d}"
        self.tombstones[stage_task_id] = {
            "delete_operation_id": operation_id,
            "reason_code": reason_code,
            "original_created_at": summary.created_at,
        }
        self.summaries.pop(stage_task_id, None)
        self.details.pop(stage_task_id, None)
        self.attempts.pop(stage_task_id, None)
        return operation_id

    def create_task(self, request: CreateResumeTaskRequest):
        self.calls.append(("create_task", request.identity.stage_task_id))
        stage = request.identity.stage
        self.seed(request.identity.run_id, stage)
        return self.details[request.identity.stage_task_id]

    def read_progress(self, stage_task_id: str):
        return self.summaries[stage_task_id].progress

    def read_frozen_document(self, stage_task_id: str, kind: FrozenDocumentKind):
        return self.frozen_documents[(stage_task_id, kind)]


class FakeOwnership:
    def __init__(self) -> None:
        self.held: set[str] = set()
        self.events: list[str] = []
        self.reject_all = False

    def hold_session_guard(self, run_id: str, *, timeout: float = 0.0, operation: str = "management"):
        from contextlib import contextmanager

        @contextmanager
        def _guard():
            if self.reject_all or run_id in self.held:
                raise RunRepositoryBusyError(
                    f"会话活动: {run_id}", run_id=run_id, operation=operation, timeout_seconds=timeout
                )
            self.events.append(f"session_enter:{operation}")
            try:
                yield
            finally:
                self.events.append(f"session_exit:{operation}")

        return _guard()

    def is_session_active(self, run_id: str) -> bool:
        self.events.append(f"probe:{run_id}")
        return run_id in self.held


class FakeStorageLocks:
    def __init__(self, owner: FakeOwnership) -> None:
        self.owner = owner
        self.events = owner.events

    def hold_storage_lock(self, run_id: str, *, operation: str = "storage", timeout=None):
        from contextlib import contextmanager

        @contextmanager
        def _lock():
            self.events.append(f"storage_enter:{operation}")
            try:
                yield
            finally:
                self.events.append(f"storage_exit:{operation}")

        return _lock()


class SessionLockUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"

    def test_fixed_session_lock_path_under_run_control_sessions(self):
        identity = run_lock_identity(self.root, RUN_ID)
        expected = (
            identity.control_directory / "sessions" / f"{identity.digest}.lock"
        )
        self.assertEqual(session_lock_path(self.root, RUN_ID), expected)
        self.assertEqual(expected.parent.name, "sessions")
        self.assertEqual(expected.name, f"{identity.digest}.lock")
        self.assertEqual(expected.parent.parent, identity.control_directory)
        self.assertFalse(expected.exists(), "仅推导路径不得创建锁文件")

    def test_lock_file_never_truncated_or_deleted_across_acquire_cycles(self):
        identity = run_lock_identity(self.root, RUN_ID)
        path = session_lock_path(self.root, RUN_ID)
        with hold_session_lock(self.root, RUN_ID):
            self.assertTrue(path.is_file())
        # 手工写入哨兵字节后再多次获取/释放：已有字节不得被清空或改写，文件不得删除。
        path.write_bytes(b"SENTINEL-SESSION-LOCK\n")
        before = path.read_bytes()
        before_hash = _sha256(path)
        for _ in range(3):
            with hold_session_lock(self.root, RUN_ID):
                # Windows 区域锁锁定第 0 字节期间其它句柄读该字节会被系统拒绝；
                # 这里只断言文件存在且未被删除/清空，字节一致性在释放后核对。
                self.assertTrue(path.exists())
            self.assertEqual(path.read_bytes(), before)
        self.assertEqual(_sha256(path), before_hash)
        self.assertEqual(identity.digest, run_lock_identity(self.root, RUN_ID).digest)

    def test_cross_thread_mutual_exclusion_and_same_thread_reentrancy(self):
        errors: list[BaseException] = []
        outer_acquired = threading.Event()
        inner_exited = threading.Event()
        release_first = threading.Event()

        def holder() -> None:
            try:
                with hold_session_lock(self.root, RUN_ID, timeout=0.0):
                    outer_acquired.set()
                    with hold_session_lock(self.root, RUN_ID, timeout=0.0):
                        pass
                    inner_exited.set()
                    release_first.wait(timeout=5.0)
            except BaseException as error:  # 测试线程捕获所有错误以便断言
                errors.append(error)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(outer_acquired.wait(timeout=5.0))
            self.assertTrue(inner_exited.wait(timeout=5.0))
            self.assertTrue(is_session_lock_active(self.root, RUN_ID))
            with self.assertRaises(ResumeSessionBusyError):
                with hold_session_lock(self.root, RUN_ID, timeout=0.05):
                    pass
            with self.assertRaises(RunRepositoryBusyError):
                with hold_session_lock(self.root, RUN_ID, timeout=0.0):
                    pass
        finally:
            release_first.set()
            worker.join(timeout=5.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertFalse(is_session_lock_active(self.root, RUN_ID))
        with hold_session_lock(self.root, RUN_ID, timeout=0.2):
            self.assertFalse(is_session_lock_active(self.root, RUN_ID))

    def test_probe_does_not_create_lock_file_or_steal_ownership(self):
        path = session_lock_path(self.root, RUN_ID)
        self.assertFalse(path.exists())
        self.assertFalse(is_session_lock_active(self.root, RUN_ID))
        self.assertFalse(path.exists(), "只读探测锁状态不得创建会话锁文件")
        self.assertFalse(path.parent.exists())

        held = threading.Event()
        finish = threading.Event()

        def owner() -> None:
            with hold_session_lock(self.root, RUN_ID, timeout=0.0):
                held.set()
                finish.wait(timeout=5.0)

        thread = threading.Thread(target=owner)
        thread.start()
        try:
            self.assertTrue(held.wait(timeout=5.0))
            for _ in range(10):
                self.assertTrue(is_session_lock_active(self.root, RUN_ID))
        finally:
            finish.set()
            thread.join(timeout=5.0)
        self.assertFalse(is_session_lock_active(self.root, RUN_ID))

    def test_storage_lock_first_with_probe_does_not_deadlock(self):
        coordinator = RunCoordinator(timeout=1.0, poll_interval=0.01)
        identity = run_lock_identity(self.root, RUN_ID)
        with coordinator.hold(self.root, RUN_ID, operation="storage-test"):
            # 持有 runs.lock 时只做非阻塞会话探测，不阻塞等待会话锁。
            self.assertFalse(is_session_lock_active(self.root, RUN_ID))
            self.assertEqual(identity.lock_path, identity.control_directory / "runs.lock")

    def test_session_then_storage_lock_order_cooperates_with_repository(self):
        from infrastructure.persistence.run_repository import RunRepository

        repository = RunRepository(self.root)
        layout, _ = repository.create_run({"demo": True}, run_id=RUN_ID)
        with repository.hold_session_guard(RUN_ID, timeout=0.0, operation="unit"):
            with repository.hold_storage_lock(RUN_ID, operation="unit-storage"):
                self.assertTrue(layout.manifest_path.is_file())
                self.assertFalse(is_session_lock_active(self.root, RUN_ID))
        self.assertFalse(repository.is_session_active(RUN_ID))

    def test_ownership_and_management_services_import_no_instrument_modules(self):
        import ast

        for relative in (
            "application/resume/management_service.py",
            "application/ports/resume_management.py",
            "application/ports/resume_store.py",
        ):
            source = Path(relative).read_text(encoding="utf-8")
            tree = ast.parse(source, relative)
            for node in ast.walk(tree):
                modules: list[str] = []
                if isinstance(node, ast.Import):
                    modules.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    modules.append(node.module)
                for module in modules:
                    root_name = module.split(".", 1)[0]
                    self.assertNotIn(root_name, {"instrument", "pyvisa", "PySide6", "PyQt5"})
                    self.assertFalse(module.startswith("instrument."), f"禁止导入仪器模块: {module}")

    def test_ownership_adapter_satisfies_port(self):
        from infrastructure.persistence.run_repository import RunRepository

        ownership = ResumeSessionOwnership(self.root)
        self.assertIsInstance(ownership, SessionOwnershipPort)
        self.assertIsInstance(RunRepository(self.root), RunStorageLockPort)


class ReconcileAndSqliteOwnershipTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.db = self.root / RUN_ID / "resume.sqlite3"
        self.db.parent.mkdir(parents=True)
        self.store = SqliteResumeStore(self.db, journal_mode="WAL")

    def test_abnormal_reconciliation_writes_unknown_time_and_reason_only(self):
        task_a = _create_task(self.store, RUN_ID, "cable_loss")
        task_b = _create_task(self.store, RUN_ID, "amplifier")
        # 其它 run 的任务绝不能被本 run 的会话所有权推断触碰。
        other_task = _create_task(self.store, "20261224T080001Z_other01", "cable_loss")
        for task_id in (task_a, task_b, other_task):
            self.store.save_attempt(
                task_id,
                AttemptRecord(
                    stage_task_id=task_id,
                    attempt_id=1,
                    started_at=CREATED_AT,
                    ended_at=None,
                    outcome=AttemptOutcome.ACTIVE,
                ),
            )
        _commit_point(self.store, task_a, 1.0)
        before_progress = self.store.read_progress(task_a)
        self.assertEqual(before_progress.committed_valid_points, 1)

        ownership = ResumeSessionOwnership(self.root)
        with ownership.session(RUN_ID, self.store) as lease:
            self.assertTrue(lease.held)
            self.assertEqual(len(lease.reconciled_attempts), 2)
            # 已关闭尝试绝不改写；同一会话可登记新尝试并按已知手动停止关闭。
            started = lease.start_attempt(task_a, started_at="2026-12-24T08:10:00Z")
            self.assertEqual(started.attempt_id, 2)
            self.assertIs(started.outcome, AttemptOutcome.ACTIVE)
            closed_a = lease.close_attempt(task_a, kind=InterruptionKind.MANUAL_STOP)
            self.assertIs(closed_a.outcome, AttemptOutcome.STOPPED)
            # 另一个阶段任务在本会话中开启后不手动关闭，由租约退出收尾关闭。
            lease.start_attempt(task_b, started_at="2026-12-24T08:11:00Z")

        detail_a = self.store.load_task(task_a)
        self.assertEqual(len(detail_a.attempts), 2)
        interrupted = detail_a.attempts[0]
        self.assertIs(interrupted.outcome, AttemptOutcome.INTERRUPTED)
        self.assertIsNone(interrupted.ended_at)
        interruption = interrupted.interruption
        self.assertIsNotNone(interruption)
        self.assertIsNone(interruption.interrupted_at)
        self.assertFalse(interruption.time_known)
        self.assertFalse(interruption.reason_known)
        self.assertIsNone(interruption.kind)
        self.assertTrue(interruption.abnormal)
        self.assertEqual(interruption.recovery_position, before_progress.last_committed)
        self.assertEqual(interruption.recovery_position.valid_points, 1)

        # 尝试 2 由会话正常收尾关闭（已知手动停止，不伪装成异常未知）。
        closed_second = detail_a.attempts[1]
        self.assertIs(closed_second.outcome, AttemptOutcome.STOPPED)
        self.assertIsNotNone(closed_second.ended_at)
        self.assertTrue(closed_second.interruption.time_known)
        self.assertTrue(closed_second.interruption.reason_known)
        self.assertFalse(closed_second.interruption.abnormal)
        detail_b = self.store.load_task(task_b)
        self.assertEqual(len(detail_b.attempts), 2)
        self.assertTrue(detail_b.attempts[0].interruption.abnormal)
        self.assertFalse(detail_b.attempts[1].interruption.abnormal)
        self.assertIs(detail_b.attempts[1].outcome, AttemptOutcome.STOPPED)

        # 点与进度保持最后成功提交，不回滚、不重复计数。
        self.assertEqual(len(detail_a.points), 1)
        self.assertEqual(detail_a.summary.progress.committed_valid_points, 1)
        self.assertEqual(detail_a.summary.progress.last_committed, before_progress.last_committed)
        self.assertIs(detail_a.summary.resume_state, ResumeLifecycleState.STOPPED)

        # 其它 run 的阶段任务未被本会话推断改写。
        other_detail = self.store.load_task(other_task)
        self.assertIs(other_detail.attempts[0].outcome, AttemptOutcome.ACTIVE)

        # 重复 reconcile 幂等，不重复写中断行。
        with ownership.session(RUN_ID, self.store) as lease:
            self.assertEqual(lease.reconciled_attempts, ())
        again = reconcile_unclosed_attempts(self.store, RUN_ID)
        self.assertEqual(again, ())
        self.assertEqual(len(self.store.load_task(task_a).attempts), 2)

    def test_reconcile_cannot_be_done_without_ownership_through_lease(self):
        task_id = _create_task(self.store, RUN_ID, "cable_loss")
        self.store.save_attempt(
            task_id,
            AttemptRecord(
                stage_task_id=task_id,
                attempt_id=1,
                started_at=CREATED_AT,
                ended_at=None,
                outcome=AttemptOutcome.ACTIVE,
            ),
        )
        # 另一个线程持有会话锁时，当前线程的测量租约获取失败且绝不写尝试状态。
        held = threading.Event()
        finish = threading.Event()

        def holder() -> None:
            with hold_session_lock(self.root, RUN_ID):
                held.set()
                finish.wait(timeout=5.0)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(held.wait(timeout=5.0))
            with self.assertRaises(ResumeSessionBusyError):
                with ResumeSessionOwnership(self.root).session(
                    RUN_ID, self.store, timeout=0.02
                ):
                    self.fail("活动会话持锁期间不得取得租约")
            still_active = self.store.load_task(task_id).attempts[0]
            self.assertIs(still_active.outcome, AttemptOutcome.ACTIVE)
        finally:
            finish.set()
            worker.join(timeout=5.0)


class ManagementServiceUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryResumeStore()
        self.ownership = FakeOwnership()
        self.storage_locks = FakeStorageLocks(self.ownership)
        self.instrument = FakeInstrumentRecorder()
        self.management = ResumeManagementService(
            self.store,
            ownership=self.ownership,
            storage_locks=self.storage_locks,
        )
        self.discovery = ResumeDiscoveryService(self.store)

    def test_ports_implemented(self):
        self.assertIsInstance(self.management, ResumeManagementPort)
        self.assertIsInstance(self.discovery, ResumeDiscoveryPort)

    def test_read_only_discovery_takes_no_locks_and_zero_writes(self):
        task_a = self.store.seed(RUN_ID, "cable_loss")
        task_b = self.store.seed(RUN_ID, "amplifier")
        calls_before = list(self.store.calls)
        summaries = self.discovery.list_incomplete_tasks()
        self.assertEqual({item.stage_task_id for item in summaries}, {task_a, task_b})
        loaded = self.discovery.load_task(task_a)
        self.assertTrue(loaded.read_only_view)
        # 只读发现不触发会话守卫、存储锁或任何写方法。
        self.assertEqual(self.ownership.events, [])
        allowed_methods = {"list_tasks", "read_summary", "load_task"}
        new_calls = [item for item in self.store.calls[len(calls_before):] if item[0] not in allowed_methods]
        self.assertEqual(new_calls, [])
        self.assertEqual(self.instrument.calls, [])

    def test_rename_delete_restart_lock_order_and_zero_instrument_calls(self):
        task_a = self.store.seed(RUN_ID, "cable_loss")
        task_b = self.store.seed(RUN_ID, "amplifier")

        renamed = self.management.rename_task(
            RenameResumeTaskRequest(stage_task_id=task_a, new_name="线损任务甲")
        )
        self.assertEqual(renamed.display_name, "线损任务甲")
        self.assertEqual(
            self.ownership.events[:2], ["session_enter:resume_rename", "storage_enter:resume_rename"]
        )
        self.assertEqual(
            self.ownership.events[2:4], ["storage_exit:resume_rename", "session_exit:resume_rename"]
        )
        self.assertEqual(self.store.summaries[task_b].display_name, None)

        # 活动会话持有时：继续、删除、重命名均被拒绝且存储写入不发生。
        self.ownership.held.add(RUN_ID)
        for action in (
            lambda: self.management.rename_task(
                RenameResumeTaskRequest(stage_task_id=task_a, new_name="拒绝改名")
            ),
            lambda: self.management.delete_task(DeleteResumeTaskRequest(stage_task_id=task_a)),
            lambda: self.management.continue_task(self._safety_request(task_a)),
        ):
            with self.assertRaises(RunRepositoryBusyError):
                action()
        self.assertIn(task_a, self.store.summaries)
        self.assertEqual(self.store.summaries[task_a].display_name, "线损任务甲")
        self.ownership.held.discard(RUN_ID)

        # 删除只删除目标 stage_task_id，不影响同容器其它阶段任务。
        self.management.delete_task(DeleteResumeTaskRequest(stage_task_id=task_a))
        self.assertNotIn(task_a, self.store.summaries)
        self.assertIn(task_b, self.store.summaries)

        # 重新开始创建新阶段身份，原任务存档保持不变。
        replacement_run = "20261224T090000Z_restart"
        replacement_identity = StageTaskIdentity.create(replacement_run, "amplifier")
        detail = self.management.restart_task(
            RestartResumeTaskRequest(
                original_stage_task_id=task_b,
                replacement=CreateResumeTaskRequest(
                    identity=replacement_identity,
                    grid=_grid(replacement_identity.stage_task_id, "amplifier"),
                    created_at="2026-12-24T09:00:00Z",
                    frozen_documents=(_config_document(replacement_identity.stage_task_id),),
                ),
            )
        )
        self.assertEqual(detail.summary.stage_task_id, replacement_identity.stage_task_id)
        self.assertIn(task_b, self.store.summaries)
        self.assertEqual(self.instrument.calls, [])

    def _safety_request(self, stage_task_id: str, **overrides) -> ResumeSafetyCheckRequest:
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

    def test_continue_authorizes_only_explicit_safe_interrupted_task_without_instrument(self):
        task_id = self.store.seed(RUN_ID, "cable_loss")
        # 预置一条已中断尝试，使领域恢复状态为 INTERRUPTED（MEASURING 本身不允许 CONTINUE）。
        self.store.save_attempt(
            task_id,
            AttemptRecord(
                stage_task_id=task_id,
                attempt_id=1,
                started_at=CREATED_AT,
                ended_at="2026-12-24T08:30:00Z",
                outcome=AttemptOutcome.INTERRUPTED,
                interruption=InterruptionRecord(
                    stage_task_id=task_id,
                    attempt_id=1,
                    started_at=CREATED_AT,
                    interrupted_at="2026-12-24T08:30:00Z",
                    time_known=True,
                    reason_known=True,
                    kind=InterruptionKind.ABNORMAL_EXIT,
                    abnormal=True,
                ),
            ),
        )
        self.assertIs(
            self.store.summaries[task_id].resume_state, ResumeLifecycleState.INTERRUPTED
        )
        # 未显式确认用户继续：拒绝。
        with self.assertRaises(ResumeManagementError) as caught:
            self.management.continue_task(
                self._safety_request(task_id, explicit_user_continue=False)
            )
        self.assertEqual(caught.exception.reason_code, "safety_check_failed")

        # 携带显式确认、安全检查全通过：返回域层推导的续测起点（只返回授权坐标，不碰仪器）。
        from domain.resume.models import ResumeStartPosition

        start = ResumeStartPosition(
            stage_task_id=task_id,
            stage="cable_loss",
            scan_round=2,
            path="path1",
            frequency_ghz=1.0,
            power_dbm=None,
            target_input_dbm=None,
            reason="next_incomplete_path_frequency",
        )
        authorized = self.management.continue_task(
            self._safety_request(task_id), resume_start=start
        )
        self.assertEqual(authorized, start)
        self.assertEqual(self.instrument.calls, [])

        # 不带显式请求对象（自动继续形态）一律拒绝。
        with self.assertRaises(ResumeManagementError):
            self.management.continue_task(task_id, resume_start=start)

    def test_delete_task_on_unattempted_task_deletes_without_fake_stop(self):
        task_id = self.store.seed(RUN_ID, "cable_loss")
        # 交付态为 MEASURING 且无任何尝试记录：管理守卫取得会话锁后直接经
        # store.retire_unfinished_task 单事务删除目标并记墓碑，不伪造 STOP/尝试。
        self.assertFalse(hasattr(self.store, "delete_task"))
        result = self.management.delete_task(DeleteResumeTaskRequest(stage_task_id=task_id))
        self.assertIsNone(result)
        self.assertNotIn(task_id, self.store.summaries)
        self.assertNotIn(task_id, self.store.details)
        self.assertNotIn(task_id, self.store.attempts)
        self.assertIn(task_id, self.store.tombstones)
        self.assertIn(("retire_unfinished_task", task_id), self.store.calls)
        self.assertNotIn(
            "save_attempt",
            [name for name, _target in self.store.calls],
            "无尝试 MEASURING 删除不得伪造 STOP/尝试写入",
        )
        # 墓碑存在后管理服务幂等重试不先 read_summary 拦截，不重复删行或写墓碑。
        self.store.calls.clear()
        retry_result = self.management.delete_task(
            DeleteResumeTaskRequest(stage_task_id=task_id)
        )
        self.assertIsNone(retry_result)
        self.assertEqual(len(self.store.tombstones), 1)
        self.assertNotIn(
            "read_summary", [name for name, _target in self.store.calls]
        )


if __name__ == "__main__":
    unittest.main()
