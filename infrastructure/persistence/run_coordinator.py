"""运行级协调器：同进程线程互斥与 Windows 本地 NTFS 区域锁。

协调身份固定为 ``["pg01-run-v1", normcase(resolve(expanduser(runs_root))), normcase(run_id)]`` 的 SHA-256（Windows）。
正式与仿真根目录下的同名运行因此互不干扰；相对路径、``..``、大小写和符号链接
别名在解析后归并到同一身份。

锁文件位于运行根之外的 ``.run-control/v1/<root-digest>/runs.lock``，不会随单个
运行删除。一个共享锁文件中的一字节区域由身份摘要选择固定槽位；槽位碰撞只会
造成不必要的串行，不会降低互斥安全性。进程内锁表只保留活跃或正在等待的身份。

本模块只承诺 Windows 单机本地 NTFS。UNC、映射网络驱动器和其它文件系统显式
拒绝，不静默退化为无锁；跨主机与断电耐久性不在本阶段承诺范围内。
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import math
import os
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Union

from application.ports.run_repository import (
    RunRepositoryBusyError,
    RunRepositoryLockError,
)
from domain.run.models import validate_run_id


if os.name == "nt":  # 非 Windows 平台保留可导入性，由 hold() 显式拒绝。
    import msvcrt
else:  # pragma: no cover - 当前部署只承诺 Windows。
    msvcrt = None


PathLike = Union[str, Path]

_LOCK_PROTOCOL = "pg01-run-v1"
_DEFAULT_TIMEOUT_SECONDS = 5.0
_POLL_INTERVAL_SECONDS = 0.01
_LOCK_FILE_SIZE = 1024 * 1024
_DRIVE_FIXED = 3
_BUSY_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EDEADLK})


@dataclass(frozen=True)
class RunLockIdentity:
    """规范化后的运行锁身份与稳定锁文件位置。"""

    root: Path
    run_id: str
    digest: str
    offset: int
    control_directory: Path
    lock_path: Path


@dataclass
class _ProcessLockEntry:
    lock: threading.Lock
    users: int = 0


_REGISTRY_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, _ProcessLockEntry] = {}


def _is_windows_unc_share_path(root: PathLike) -> bool:
    """只预拒绝普通 UNC 共享；设备命名空间仍按解析后的路径校验。"""
    drive = Path(root).drive
    return drive.startswith("\\\\") and not drive.startswith(("\\\\?\\", "\\\\.\\"))


def _unc_root_error(
    root: PathLike, *, run_id: str, operation: str
) -> RunRepositoryLockError:
    return RunRepositoryLockError(
        f"运行根目录 {root} 是 UNC/网络共享路径，PG-01 不支持跨主机协调",
        run_id=run_id,
        operation=operation,
        commit_state="not_committed",
    )


def _normalized_root(root: PathLike) -> Path:
    return Path(os.path.normcase(str(Path(root).expanduser().resolve(strict=False))))


def run_lock_identity(root: PathLike, run_id: str) -> RunLockIdentity:
    """按固定编码生成运行锁身份；不创建任何目录或文件。"""
    validate_run_id(run_id)
    normalized_root = _normalized_root(root)
    # NTFS 目录名不区分大小写；run_id 别名必须进入同一锁域。
    normalized_run_id = os.path.normcase(run_id) if os.name == "nt" else run_id
    encoded = json.dumps(
        [_LOCK_PROTOCOL, str(normalized_root), normalized_run_id],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    root_digest = hashlib.sha256(str(normalized_root).encode("utf-8")).hexdigest()
    control_directory = (
        normalized_root.parent / ".run-control" / "v1" / root_digest
    )
    offset = int(digest, 16) % _LOCK_FILE_SIZE
    return RunLockIdentity(
        root=normalized_root,
        run_id=run_id,
        digest=digest,
        offset=offset,
        control_directory=control_directory,
        lock_path=control_directory / "runs.lock",
    )


def _reserve_process_lock(key: str) -> _ProcessLockEntry:
    with _REGISTRY_GUARD:
        entry = _PROCESS_LOCKS.get(key)
        if entry is None:
            entry = _ProcessLockEntry(threading.Lock())
            _PROCESS_LOCKS[key] = entry
        # 等待者也在释放前计数，避免仍有等待者时回收同一把线程锁。
        entry.users += 1
        return entry


def _release_process_lock(key: str, entry: _ProcessLockEntry) -> None:
    with _REGISTRY_GUARD:
        entry.users -= 1
        if entry.users == 0 and _PROCESS_LOCKS.get(key) is entry:
            del _PROCESS_LOCKS[key]


def active_process_lock_count() -> int:
    """返回当前活跃或等待中的进程内锁身份数量，用于验证资源有界。"""
    with _REGISTRY_GUARD:
        return len(_PROCESS_LOCKS)


def _windows_error(action: str, *, run_id: str, operation: str) -> RunRepositoryLockError:
    error = ctypes.get_last_error()
    return RunRepositoryLockError(
        f"{action}失败，WinError {error}",
        run_id=run_id,
        operation=operation,
        commit_state="not_committed",
    )


def _validate_local_ntfs_root(root: Path, *, run_id: str, operation: str) -> None:
    if os.name != "nt":
        raise RunRepositoryLockError(
            f"运行根目录 {root} 不受支持：PG-01 当前只承诺 Windows 本地 NTFS",
            run_id=run_id,
            operation=operation,
            commit_state="not_committed",
        )
    if root.drive.startswith("\\\\") or str(root).startswith("\\\\"):
        raise _unc_root_error(root, run_id=run_id, operation=operation)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
    kernel32.GetDriveTypeW.restype = ctypes.c_uint
    kernel32.GetVolumeInformationW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_uint,
        ctypes.POINTER(ctypes.c_uint),
        ctypes.POINTER(ctypes.c_uint),
        ctypes.POINTER(ctypes.c_uint),
        ctypes.c_wchar_p,
        ctypes.c_uint,
    ]
    kernel32.GetVolumeInformationW.restype = ctypes.c_int

    volume_root = root.anchor or str(root)
    drive_type = kernel32.GetDriveTypeW(volume_root)
    if drive_type != _DRIVE_FIXED:
        raise RunRepositoryLockError(
            f"运行根目录 {root} 不是本地固定磁盘（drive_type={drive_type}），"
            "PG-01 不支持网络/可移动驱动",
            run_id=run_id,
            operation=operation,
            commit_state="not_committed",
        )

    filesystem = ctypes.create_unicode_buffer(64)
    volume_serial = ctypes.c_uint()
    maximum_component_length = ctypes.c_uint()
    flags = ctypes.c_uint()
    ok = kernel32.GetVolumeInformationW(
        volume_root,
        None,
        0,
        ctypes.byref(volume_serial),
        ctypes.byref(maximum_component_length),
        ctypes.byref(flags),
        filesystem,
        len(filesystem),
    )
    if not ok:
        raise _windows_error(
            f"检查运行根目录文件系统 {root}", run_id=run_id, operation=operation
        )
    if filesystem.value.upper() != "NTFS":
        raise RunRepositoryLockError(
            f"运行根目录 {root} 的文件系统为 {filesystem.value!r}，"
            "PG-01 当前只承诺本地 NTFS",
            run_id=run_id,
            operation=operation,
            commit_state="not_committed",
        )


def manifest_summary(manifest_path: Path | None) -> dict[str, Any]:
    if manifest_path is None:
        return {"available": False}
    try:
        raw = manifest_path.read_bytes()
        document = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        return {"available": False, "error": f"{type(error).__name__}: {error}"}
    if not isinstance(document, Mapping):
        return {"available": False, "error": "manifest 根节点不是对象"}
    stages = document.get("stages")
    return {
        "available": True,
        "path": str(manifest_path),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "schema_version": document.get("schema_version"),
        "status": document.get("status"),
        "updated_at": document.get("updated_at"),
        "stage_count": len(stages) if isinstance(stages, Mapping) else None,
        "input_count": len(document.get("inputs", ()))
        if isinstance(document.get("inputs", ()), (list, tuple))
        else None,
        "output_count": len(document.get("outputs", ()))
        if isinstance(document.get("outputs", ()), (list, tuple))
        else None,
        "artifact_count": len(document.get("artifacts", ()))
        if isinstance(document.get("artifacts", ()), (list, tuple))
        else None,
    }


def _format_summary(summary: Mapping[str, Any]) -> str:
    return json.dumps(summary, ensure_ascii=False, sort_keys=True, default=str)


class RunCoordinator:
    """管理按运行身份共享的线程锁与 Windows 一字节区域锁。"""

    def __init__(
        self,
        *,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
        poll_interval: float = _POLL_INTERVAL_SECONDS,
    ) -> None:
        self.timeout = float(timeout)
        self.poll_interval = float(poll_interval)
        if not math.isfinite(self.timeout) or self.timeout < 0:
            raise ValueError("timeout 必须是有限非负数")
        if not math.isfinite(self.poll_interval) or self.poll_interval <= 0:
            raise ValueError("poll_interval 必须是有限正数")

    @contextmanager
    def hold(
        self,
        root: PathLike,
        run_id: str,
        *,
        operation: str,
        timeout: float | None = None,
        manifest_path: Path | None = None,
    ) -> Iterator[RunLockIdentity]:
        """取得运行级锁并保证异常/超时路径释放；只覆盖调用方短提交区。"""
        if not isinstance(operation, str) or not operation.strip():
            raise ValueError("operation 必须是非空字符串")
        if _is_windows_unc_share_path(root):
            # 保持 run_lock_identity 的参数校验顺序，避免在拒绝前触发 SMB 解析。
            validate_run_id(run_id)
            raise _unc_root_error(Path(root), run_id=run_id, operation=operation)
        identity = run_lock_identity(root, run_id)
        _validate_local_ntfs_root(identity.root, run_id=run_id, operation=operation)
        budget = self.timeout if timeout is None else float(timeout)
        if not math.isfinite(budget) or budget < 0:
            raise ValueError("timeout 必须是有限非负数")
        deadline = time.monotonic() + budget
        key = identity.digest
        entry = _reserve_process_lock(key)
        thread_locked = False
        handle = None
        os_locked = False
        try:
            remaining = max(0.0, deadline - time.monotonic())
            thread_locked = entry.lock.acquire(timeout=remaining)
            if not thread_locked:
                raise self._busy_error(identity, operation, budget, manifest_path)

            try:
                identity.control_directory.mkdir(parents=True, exist_ok=True)
                descriptor = os.open(
                    identity.lock_path,
                    os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0),
                    0o600,
                )
                handle = os.fdopen(descriptor, "r+b")
                self._ensure_lock_file_size(handle)
                os_locked = self._acquire_region(handle, identity.offset, deadline)
                if not os_locked:
                    raise self._busy_error(identity, operation, budget, manifest_path)
            except RunRepositoryBusyError:
                raise
            except OSError as error:
                raise RunRepositoryLockError(
                    f"运行 {run_id} 操作 {operation} 获取协调锁失败: {error}",
                    run_id=run_id,
                    operation=operation,
                    commit_state="not_committed",
                ) from error

            try:
                yield identity
            finally:
                release_error: OSError | None = None
                if os_locked:
                    try:
                        handle.seek(identity.offset)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError as error:
                        release_error = error
                try:
                    handle.close()
                except OSError as error:
                    release_error = release_error or error
                if release_error is not None:
                    body_error = sys.exc_info()[1]
                    lock_error = RunRepositoryLockError(
                        f"运行 {run_id} 操作 {operation} 释放协调锁失败: {release_error}",
                        run_id=run_id,
                        operation=operation,
                        commit_state="unknown" if body_error is not None else "committed",
                    )
                    if body_error is None:
                        raise lock_error from release_error
                    body_error.add_note(str(lock_error))
        finally:
            if handle is not None and not handle.closed:
                try:
                    handle.close()
                except OSError:
                    # 获取锁已经失败；关闭句柄的次级错误不得顶替原始失败。
                    pass
            if thread_locked:
                entry.lock.release()
            _release_process_lock(key, entry)

    def _busy_error(
        self,
        identity: RunLockIdentity,
        operation: str,
        timeout: float,
        manifest_path: Path | None,
    ) -> RunRepositoryBusyError:
        summary = manifest_summary(manifest_path)
        return RunRepositoryBusyError(
            f"运行 {identity.run_id} 操作 {operation} 繁忙：{timeout:g}s 内未取得"
            f"运行级协调锁；最终 manifest 摘要: {_format_summary(summary)}",
            run_id=identity.run_id,
            operation=operation,
            timeout_seconds=timeout,
            manifest_summary=summary,
        )

    @staticmethod
    def _ensure_lock_file_size(handle) -> None:
        handle.seek(0, os.SEEK_END)
        if handle.tell() < _LOCK_FILE_SIZE:
            handle.seek(_LOCK_FILE_SIZE - 1)
            handle.write(b"\x00")
            handle.flush()
            os.fsync(handle.fileno())

    def _acquire_region(self, handle, offset: int, deadline: float) -> bool:
        while True:
            if acquire_byte_nonblocking(handle, offset):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(self.poll_interval, remaining))


def acquire_byte_nonblocking(handle, offset: int) -> bool:
    """在文件对象 ``handle`` 的 ``offset`` 处非阻塞尝试锁定 1 字节。

    成功返回 ``True``；被其它句柄/进程占用时返回 ``False``；其它 ``OSError`` 原样上抛。
    与 :class:`RunCoordinator` 共用同一 ``msvcrt`` 区域锁原语，避免维护第二套字节锁实现。
    """
    if msvcrt is None:  # pragma: no cover - 当前部署只承诺 Windows。
        raise OSError("当前平台不支持 msvcrt 字节区域锁")
    handle.seek(offset)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError as error:
        if getattr(error, "errno", None) in _BUSY_ERRNOS:
            return False
        raise


def release_byte_lock(handle, offset: int) -> None:
    """释放 ``acquire_byte_nonblocking`` 取得的同一 1 字节区域锁。"""
    if msvcrt is None:  # pragma: no cover - 当前部署只承诺 Windows。
        return
    handle.seek(offset)
    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


__all__ = [
    "RunCoordinator",
    "RunLockIdentity",
    "acquire_byte_nonblocking",
    "active_process_lock_count",
    "manifest_summary",
    "release_byte_lock",
    "run_lock_identity",
]
