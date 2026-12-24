"""断点续测测量会话的跨进程排他所有权锁与尝试登记（S1.4）。

会话租约落点固定为：
``run_lock_identity(root, run_id).control_directory / "sessions" / f"{identity.digest}.lock"``
（即 ``.run-control/v1/<root-digest>/sessions/<run-digest>.lock``），每个运行容器一个
单 run 路径文件。

核心不变量：

- 持有该文件第 0 字节的 OS 排他锁覆盖整个测量会话（而非单次文件操作）；进程退出或
  崩溃由操作系统释放句柄锁。锁文件只增创建、不清空、不改写已有内容、不删除。
- 锁顺序固定为「会话排他锁 -> 短存储锁（``runs.lock``） -> SQLite 事务」，绝不在持有
  短存储锁时阻塞等待会话锁；会话锁与测量租约采用**非重入排他**：同一线程、其它线程
  或其它进程任一持有时，再次获取一律立即抛 ``ResumeSessionBusyError``，退出只释放
  本层取得的 OS 句柄锁，不清空或删除 ``.lock`` 文件。
- 尝试开始/关闭持久化在 S1.2 ``SqliteResumeStore`` 的 ``attempts``/``interruptions``
  表（唯一尝试状态来源，不在 ``.run-control`` 写任何尝试文件或事件）。
- 只有成功取得会话排他锁之后，才把库内遗留 ``ACTIVE`` 尝试推断为异常中断，时间/原因
  无法得知时如实写未知（``time_known=False``/``reason_known=False``）。
- 只读发现/浏览/加载不使用本模块，不探测也不取得会话锁。
- 只承诺 Windows 单机本地 NTFS；不承诺 UNC/网络卷或跨主机。
"""

from __future__ import annotations

import math
import os
import sys
import threading
import time
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Union

from application.ports.resume_store import ResumeStoreError, ResumeStorePort
from application.ports.run_repository import (
    RunRepositoryBusyError,
    RunRepositoryLockError,
)
from application.resume.management_service import (
    _LeaseToken,
    _reconcile_unclosed_attempts_with_lease,
)
from domain.resume.models import (
    AttemptOutcome,
    AttemptRecord,
    InterruptionKind,
    InterruptionRecord,
    parse_stage_task_id,
    validate_utc_timestamp,
)
from infrastructure.persistence.run_coordinator import (
    RunLockIdentity,
    _validate_local_ntfs_root,
    acquire_byte_nonblocking,
    release_byte_lock,
    run_lock_identity,
)


if os.name == "nt":  # 非 Windows 平台保留可导入性，由取锁入口显式拒绝。
    import msvcrt
else:  # pragma: no cover - 当前部署只承诺 Windows。
    msvcrt = None


PathLike = Union[str, Path]

SESSIONS_DIRNAME = "sessions"
SESSION_LOCK_SUFFIX = ".lock"
_SESSION_LOCK_BYTE_OFFSET = 0

_TLS = threading.local()


class ResumeSessionLockError(RunRepositoryLockError):
    """会话排他锁文件不可用、越界或释放失败（不静默退化为无锁）。"""


class ResumeSessionBusyError(RunRepositoryBusyError):
    """会话排他锁在限定时间内未获得：已有活动测量会话或另一线程持有。"""

    def __init__(
        self,
        message: str,
        *,
        run_id: str,
        operation: str = "session_lock",
        timeout_seconds: float = 0.0,
    ) -> None:
        super().__init__(
            message,
            run_id=run_id,
            operation=operation,
            timeout_seconds=timeout_seconds,
        )


@dataclass(frozen=True)
class SessionLockHandle:
    """一次会话排他锁持有凭证；仅描述锁归属，不承载业务状态。"""

    run_id: str
    lock_path: Path
    digest: str


def session_lock_path(root: PathLike, run_id: str) -> Path:
    """返回固定会话租约路径（不创建目录或文件）。"""
    identity = run_lock_identity(root, run_id)
    return identity.control_directory / SESSIONS_DIRNAME / f"{identity.digest}.lock"


def _tls_held() -> dict[str, dict[str, Any]]:
    mapping = getattr(_TLS, "held_session_locks", None)
    if mapping is None:
        mapping = {}
        _TLS.held_session_locks = mapping
    return mapping


def _open_lock_handle(identity: RunLockIdentity, *, create: bool):
    path = identity.control_directory / SESSIONS_DIRNAME / f"{identity.digest}.lock"
    directory = path.parent
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
    if create:
        directory.mkdir(parents=True, exist_ok=True)
        flags |= os.O_CREAT
    else:
        if not directory.is_dir():
            raise FileNotFoundError(f"会话锁目录不存在: {directory}")
    if directory.is_symlink() or (
        directory.exists()
        and os.path.normcase(str(directory.resolve()))
        != os.path.normcase(str(directory))
    ):
        raise ResumeSessionLockError(
            f"会话锁目录是链接或越界位置，拒绝使用: {directory}",
            run_id=identity.run_id,
            operation="open_session_lock",
            commit_state="not_committed",
        )
    descriptor = os.open(str(path), flags, 0o600)
    handle = os.fdopen(descriptor, "r+b")
    try:
        # 仅在文件为空时写入 1 个占位字节供区域锁使用；永不清空或改写已有内容。
        if create and os.fstat(handle.fileno()).st_size < 1:
            handle.seek(0)
            handle.write(b"\x00")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        handle.close()
        raise
    return handle, path


@contextmanager
def hold_session_lock(
    root: PathLike,
    run_id: str,
    *,
    timeout: float = 0.0,
    poll_interval: float = 0.02,
    operation: str = "session_lock",
) -> Iterator[SessionLockHandle]:
    """限时持有运行容器的跨进程非重入会话排他锁；退出不删除或清空锁文件。

    本线程已持有会话锁（无论测量租约或管理守卫）时立即抛 ``ResumeSessionBusyError``
    （不等待 ``timeout``、不进入临界区）；其它线程/进程持有时按 ``timeout`` 限时拒绝。
    """
    if not isinstance(operation, str) or not operation.strip():
        raise ValueError("operation 必须是非空字符串")
    budget = float(timeout)
    interval = float(poll_interval)
    if not math.isfinite(budget) or budget < 0:
        raise ValueError("timeout 必须是有限非负数")
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("poll_interval 必须是有限正数")
    identity = run_lock_identity(root, run_id)
    if os.name != "nt" or msvcrt is None:
        raise ResumeSessionLockError(
            f"运行 {run_id} 会话锁不受支持：当前只承诺 Windows 本地 NTFS",
            run_id=run_id,
            operation=operation,
            commit_state="not_committed",
        )
    _validate_local_ntfs_root(identity.root, run_id=run_id, operation=operation)
    lock_path = identity.control_directory / SESSIONS_DIRNAME / f"{identity.digest}.lock"
    key = os.path.normcase(str(lock_path))
    tls_map = _tls_held()

    if key in tls_map:
        raise ResumeSessionBusyError(
            f"运行 {run_id} 会话锁已由当前线程持有（非重入），操作 {operation} 拒绝重入",
            run_id=run_id,
            operation=operation,
            timeout_seconds=0.0,
        )

    deadline = time.monotonic() + budget
    handle = None
    locked = False
    stored = False
    try:
        try:
            handle, _path = _open_lock_handle(identity, create=True)
            while True:
                try:
                    locked = acquire_byte_nonblocking(handle, _SESSION_LOCK_BYTE_OFFSET)
                except OSError as error:
                    raise ResumeSessionLockError(
                        f"运行 {run_id} 会话锁获取失败（操作 {operation}）: {error}",
                        run_id=run_id,
                        operation=operation,
                        commit_state="not_committed",
                    ) from error
                if locked:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ResumeSessionBusyError(
                        f"运行 {run_id} 会话正被其它活动会话持有，操作 {operation} 拒绝并发进入",
                        run_id=run_id,
                        operation=operation,
                        timeout_seconds=budget,
                    )
                time.sleep(min(interval, remaining))
        except (ResumeSessionBusyError, RunRepositoryLockError):
            raise
        except OSError as error:
            raise ResumeSessionLockError(
                f"运行 {run_id} 会话锁文件打开失败（操作 {operation}）: {error}",
                run_id=run_id,
                operation=operation,
                commit_state="not_committed",
            ) from error

        tls_map[key] = {"handle": handle}
        stored = True
        yield SessionLockHandle(
            run_id=run_id, lock_path=lock_path, digest=identity.digest
        )
    finally:
        if stored:
            current = tls_map.get(key)
            if current is not None and current.get("handle") is handle:
                tls_map.pop(key, None)
        release_error: OSError | None = None
        if handle is not None:
            if locked:
                try:
                    release_byte_lock(handle, _SESSION_LOCK_BYTE_OFFSET)
                except OSError as error:
                    release_error = error
            try:
                handle.close()
            except OSError as error:
                release_error = release_error or error
        if release_error is not None:
            lock_error = ResumeSessionLockError(
                f"运行 {run_id} 会话锁释放失败: {release_error}",
                run_id=run_id,
                operation=operation,
                commit_state="unknown",
            )
            body_error = sys.exc_info()[1]
            if body_error is None:
                raise lock_error from release_error
            body_error.add_note(str(lock_error))


def is_session_lock_active(root: PathLike, run_id: str) -> bool:
    """非阻塞探测会话锁是否被持有（含当前线程、其它线程或进程）；不改任何状态。

    只要会话锁/租约仍被本线程或外部持有即返回 ``True``（活动会话一律拒绝破坏性
    管理操作）。锁未被持有且锁文件不存在时直接返回 ``False``，全程不创建任何
    目录或 ``.lock`` 文件、不清空不改写锁文件。
    """
    identity = run_lock_identity(root, run_id)
    lock_path = identity.control_directory / SESSIONS_DIRNAME / f"{identity.digest}.lock"
    key = os.path.normcase(str(lock_path))
    if key in _tls_held():
        return True
    if not lock_path.exists():
        return False
    if os.name != "nt" or msvcrt is None:
        raise ResumeSessionLockError(
            f"运行 {run_id} 会话锁探测不受支持：当前只承诺 Windows 本地 NTFS",
            run_id=run_id,
            operation="probe_session_lock",
            commit_state="not_committed",
        )
    try:
        handle, _path = _open_lock_handle(identity, create=False)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise ResumeSessionLockError(
            f"运行 {run_id} 会话锁探测打开失败: {error}",
            run_id=run_id,
            operation="probe_session_lock",
            commit_state="not_committed",
        ) from error

    try:
        acquired = acquire_byte_nonblocking(handle, _SESSION_LOCK_BYTE_OFFSET)
        if not acquired:
            return True
        release_byte_lock(handle, _SESSION_LOCK_BYTE_OFFSET)
        return False
    except OSError as error:
        raise ResumeSessionLockError(
            f"运行 {run_id} 会话锁探测失败: {error}",
            run_id=run_id,
            operation="probe_session_lock",
            commit_state="not_committed",
        ) from error
    finally:
        try:
            handle.close()
        except OSError:
            # 探测句柄关闭失败不改变已取得的所有权判断；所有探测均不删除锁文件。
            pass


def _utc_now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ResumeSessionLease:
    """覆盖一次测量会话生命周期的排他租约上下文管理器。

    使用方式：``with ownership.session(run_id, store) as lease:``。进入时先取得
    会话 OS 排他锁，再在该所有权下把历史未关闭尝试记为异常未知中断；租约期间可在
    单阶段任务上 ``start_attempt`` / ``close_attempt`` / ``complete_attempt``；
    退出时正常关闭剩余未关闭尝试并最后释放 OS 锁。进程被硬终止（``os._exit``）时
    不写关闭记录，内核直接释放 OS 锁供下一次所有者推断异常中断。
    """

    def __init__(
        self,
        root: PathLike,
        run_id: str,
        store: ResumeStorePort,
        *,
        timeout: float = 0.0,
        clock: Callable[[], str] | None = None,
    ) -> None:
        run_lock_identity(root, run_id)
        self.root = Path(root).expanduser()
        self.run_id = run_id
        self.store = store
        self.timeout = float(timeout)
        self._clock = clock if clock is not None else _utc_now_text
        self._guard_cm = None
        self._entered = False
        self._lease_token: _LeaseToken | None = None
        self._open_attempts: dict[str, tuple[int, str]] = {}
        self.reconciled_attempts: tuple[AttemptRecord, ...] = ()

    @property
    def lock_path(self) -> Path:
        return session_lock_path(self.root, self.run_id)

    @property
    def held(self) -> bool:
        return self._guard_cm is not None

    def __enter__(self) -> "ResumeSessionLease":
        if self._guard_cm is not None or self._entered:
            raise RuntimeError("会话租约已经处于持有状态或已使用，不能重复进入")
        # 非重入 hold_session_lock：同线程已持会话锁/租约时立即抛 ResumeSessionBusyError。
        guard_cm = hold_session_lock(
            self.root,
            self.run_id,
            timeout=self.timeout,
            operation="measurement_session",
        )
        guard_cm.__enter__()
        self._guard_cm = guard_cm
        self._entered = True
        lock_key = os.path.normcase(str(session_lock_path(self.root, self.run_id)))
        lock_handle = _tls_held().get(lock_key, {}).get("handle")

        token = _LeaseToken._issue(
            run_id=self.run_id,
            store=self.store,
            lease_ref=self,
            owner_thread_id=threading.get_ident(),
            held_check=lambda: (
                self._guard_cm is not None
                and _tls_held().get(lock_key, {}).get("handle") is lock_handle
            ),
        )
        self._lease_token = token
        entered_ok = False
        try:
            # 仅当 OS 会话锁已成功取得后才执行凭证校验的异常退出推断与尝试读写。
            self.reconciled_attempts = _reconcile_unclosed_attempts_with_lease(
                self.store, token, self.run_id
            )
            entered_ok = True
        finally:
            if not entered_ok:
                token.active = False
                self._lease_token = None
                self._guard_cm = None
                guard_cm.__exit__(*sys.exc_info())
        return self

    def _require_held(self) -> None:
        if self._guard_cm is None:
            raise RuntimeError("会话租约尚未取得或已经释放")

    def start_attempt(
        self, stage_task_id: str, *, started_at: str | None = None
    ) -> AttemptRecord:
        """在会话排他锁内持久登记一次 ``ACTIVE`` 尝试开始。"""
        self._require_held()
        run_id, _stage = parse_stage_task_id(stage_task_id)
        if run_id != self.run_id:
            raise ValueError("stage_task_id 不属于本会话持有的运行容器")
        if stage_task_id in self._open_attempts:
            raise ResumeStoreError(
                "该阶段任务在本会话中已有未关闭尝试",
                stage_task_id=stage_task_id,
                operation="start_attempt",
            )
        existing = self.store.load_task(stage_task_id).attempts
        attempt_id = max((item.attempt_id for item in existing), default=0) + 1
        now = validate_utc_timestamp(started_at or self._clock(), "started_at")
        record = AttemptRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=now,
            ended_at=None,
            outcome=AttemptOutcome.ACTIVE,
        )
        self.store.save_attempt(stage_task_id, record)
        self._open_attempts[stage_task_id] = (attempt_id, now)
        return record

    def close_attempt(
        self,
        stage_task_id: str,
        *,
        kind: InterruptionKind = InterruptionKind.MANUAL_STOP,
    ) -> AttemptRecord:
        """在会话锁内按已知时间/原因关闭当前尝试（手动停止/通信异常/写失败等）。"""
        self._require_held()
        if stage_task_id not in self._open_attempts:
            raise ResumeStoreError(
                "该阶段任务在本会话中没有进行中的尝试",
                stage_task_id=stage_task_id,
                operation="close_attempt",
            )
        attempt_id, started_at = self._open_attempts.pop(stage_task_id)
        now = max(validate_utc_timestamp(self._clock(), "ended_at"), started_at)
        if kind is InterruptionKind.PROTECTION_TRIGGERED:
            outcome = AttemptOutcome.PROTECTION_ABORTED
        elif kind in (InterruptionKind.MANUAL_STOP, InterruptionKind.NORMAL_EXIT):
            outcome = AttemptOutcome.STOPPED
        else:
            outcome = AttemptOutcome.INTERRUPTED
        abnormal = kind not in (InterruptionKind.MANUAL_STOP, InterruptionKind.NORMAL_EXIT)
        position = self.store.read_progress(stage_task_id).last_committed
        interruption = InterruptionRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=started_at,
            interrupted_at=now,
            time_known=True,
            reason_known=True,
            kind=kind,
            abnormal=abnormal,
            recovery_position=position,
        )
        record = AttemptRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=started_at,
            ended_at=now,
            outcome=outcome,
            interruption=interruption,
        )
        self.store.save_attempt(stage_task_id, record)
        return record

    def complete_attempt(self, stage_task_id: str) -> AttemptRecord:
        """正常测量完成时关闭尝试（``COMPLETED``，不关联中断记录）。"""
        self._require_held()
        if stage_task_id not in self._open_attempts:
            raise ResumeStoreError(
                "该阶段任务在本会话中没有进行中的尝试",
                stage_task_id=stage_task_id,
                operation="complete_attempt",
            )
        attempt_id, started_at = self._open_attempts.pop(stage_task_id)
        now = max(validate_utc_timestamp(self._clock(), "ended_at"), started_at)
        record = AttemptRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=started_at,
            ended_at=now,
            outcome=AttemptOutcome.COMPLETED,
        )
        self.store.save_attempt(stage_task_id, record)
        return record

    def __exit__(self, exc_type, exc, tb) -> bool:
        guard_cm = self._guard_cm
        if guard_cm is None:
            return False
        cleanup_failures: list[str] = []
        for stage_task_id in sorted(tuple(self._open_attempts)):
            try:
                if exc_type is None:
                    self.close_attempt(stage_task_id, kind=InterruptionKind.MANUAL_STOP)
                elif issubclass(exc_type, ResumeStoreError):
                    self.close_attempt(stage_task_id, kind=InterruptionKind.WRITE_FAILURE)
                else:
                    self.close_attempt(stage_task_id, kind=InterruptionKind.ABNORMAL_EXIT)
            except (ResumeStoreError, OSError, ValueError) as error:
                cleanup_failures.append(f"{stage_task_id}: {error}")
        # 收尾期间 token 保持有效、held 保持 True；释放 OS 句柄前先失效并清空 token。
        token = self._lease_token
        self._lease_token = None
        if token is not None:
            token.active = False
        self._guard_cm = None
        guard_cm.__exit__(exc_type, exc, tb)
        if cleanup_failures:
            message = "会话尝试收尾失败: " + "; ".join(cleanup_failures)
            if exc is not None:
                exc.add_note(message)
            else:
                raise ResumeStoreError(message, operation="close_session")
        return False

    def close(self) -> None:
        """显式正常关闭入口（幂等）；正常上下文退出也会执行相同收尾。"""
        if self._guard_cm is not None:
            self.__exit__(None, None, None)


class ResumeSessionOwnership:
    """面向管理服务和仓储的会话所有权协调适配器（实现 ``SessionOwnershipPort``）。"""

    def __init__(
        self,
        root: PathLike,
        *,
        default_timeout: float = 0.0,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self.root = Path(root).expanduser()
        self.default_timeout = float(default_timeout)
        self._clock = clock

    def hold_session_guard(
        self, run_id: str, *, timeout: float = 0.0, operation: str = "management"
    ) -> AbstractContextManager[SessionLockHandle]:
        budget = self.default_timeout if timeout is None else float(timeout)
        return hold_session_guard(
            self.root, run_id, timeout=budget, operation=operation
        )

    def is_session_active(self, run_id: str) -> bool:
        return is_session_lock_active(self.root, run_id)

    def session(
        self,
        run_id: str,
        store: ResumeStorePort,
        *,
        timeout: float | None = None,
    ) -> ResumeSessionLease:
        budget = self.default_timeout if timeout is None else float(timeout)
        return ResumeSessionLease(
            self.root,
            run_id,
            store,
            timeout=budget,
            clock=self._clock,
        )


# 便于按语义检索的等价别名（同一实现，不是第二套协议）。
is_session_active = is_session_lock_active


def hold_session_guard(
    root: PathLike,
    run_id: str,
    *,
    timeout: float = 0.0,
    operation: str = "management",
) -> AbstractContextManager[SessionLockHandle]:
    """非重入管理会话守卫（委托同一非重入 ``hold_session_lock``）。

    本线程已持测量租约或管理守卫、或其它线程/进程持会话锁时立即抛
    ``ResumeSessionBusyError``；退出只释放本层句柄锁，不清空/删除锁文件。
    """
    return hold_session_lock(root, run_id, timeout=timeout, operation=operation)


__all__ = [
    "SESSIONS_DIRNAME",
    "SESSION_LOCK_SUFFIX",
    "ResumeSessionBusyError",
    "ResumeSessionLease",
    "ResumeSessionLockError",
    "ResumeSessionOwnership",
    "SessionLockHandle",
    "hold_session_guard",
    "hold_session_lock",
    "is_session_active",
    "is_session_lock_active",
    "session_lock_path",
]
