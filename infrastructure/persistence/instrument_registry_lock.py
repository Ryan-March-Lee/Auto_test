"""设备注册表保存专用协调锁（Windows 单机本地磁盘）。

与 PG-01 运行锁完全独立：锁身份是规范化后的设备表路径，锁文件位于同目录的
``.<文件名>.save.lock``。进程内按路径共享线程锁，进程间使用 Windows 一字节区域锁；
只有取得线程锁和区域锁后才允许调用方执行“重读 → 合并 → 原子替换”提交区。
首次保存到不存在的父目录时，先创建目录再打开锁文件，与原子写入的目录语义一致。

本协议不覆盖手工编辑、旧版本或绕过 ``InstrumentRegistry.save()`` 的写入，也不承诺
断电耐久性。锁文件在提交期间必须保持存在，调用方不得删除它。
"""

from __future__ import annotations

import ctypes
import errno
import math
import os
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Union

if os.name == "nt":  # pragma: no cover - 部署平台分支由 Windows 测试覆盖
    import msvcrt
else:  # pragma: no cover - 非 Windows 保持可导入，由 hold() 明确拒绝
    msvcrt = None

PathLike = Union[str, Path]
_DEFAULT_TIMEOUT_SECONDS = 5.0
_BUSY_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EDEADLK})
_DRIVE_FIXED = 3


class InstrumentRegistryLockError(RuntimeError):
    """无法取得设备表协调锁；不能退化为无锁保存。"""


@dataclass
class _ProcessLock:
    lock: threading.Lock
    users: int = 0


_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, _ProcessLock] = {}


def _normalized_path(path: Path) -> Path:
    return Path(os.path.normcase(str(path.expanduser().resolve(strict=False))))


def _reserve(key: str) -> _ProcessLock:
    with _GUARD:
        entry = _PROCESS_LOCKS.get(key)
        if entry is None:
            entry = _ProcessLock(threading.Lock())
            _PROCESS_LOCKS[key] = entry
        entry.users += 1
        return entry


def _release(key: str, entry: _ProcessLock) -> None:
    with _GUARD:
        entry.users -= 1
        if entry.users == 0 and _PROCESS_LOCKS.get(key) is entry:
            del _PROCESS_LOCKS[key]


def active_registry_lock_count() -> int:
    """返回活跃或等待中的设备表锁数量，用于验证资源有界。"""
    with _GUARD:
        return len(_PROCESS_LOCKS)


def _validate_windows_path(target: Path) -> None:
    if os.name != "nt":
        raise InstrumentRegistryLockError(
            f"设备表 {target} 不受支持：注册表协调锁当前只承诺 Windows"
        )
    if target.drive.startswith("\\\\") or str(target).startswith("\\\\"):
        raise InstrumentRegistryLockError(
            f"设备表 {target} 是 UNC/网络共享路径，不支持跨主机协调"
        )
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
    kernel32.GetDriveTypeW.restype = ctypes.c_uint
    if kernel32.GetDriveTypeW(target.anchor) != _DRIVE_FIXED:
        raise InstrumentRegistryLockError(
            f"设备表 {target} 不在本地固定磁盘上，不支持网络/可移动驱动"
        )


@contextmanager
def registry_save_lock(
    path: PathLike, *, timeout: float = _DEFAULT_TIMEOUT_SECONDS
) -> Iterator[Path]:
    """串行化同一设备表的短保存提交区；超时/平台错误均显式失败。"""
    target = _normalized_path(Path(path))
    _validate_windows_path(target)
    budget = float(timeout)
    if not math.isfinite(budget) or budget < 0:
        raise ValueError("timeout 必须是有限非负数")
    deadline = time.monotonic() + budget
    key = str(target)
    entry = _reserve(key)
    thread_locked = False
    descriptor = None
    handle = None
    os_locked = False
    try:
        remaining = max(0.0, deadline - time.monotonic())
        thread_locked = entry.lock.acquire(timeout=remaining)
        if not thread_locked:
            raise InstrumentRegistryLockError(
                f"设备表 {target} 保存繁忙：{budget:g}s 内未取得线程协调锁"
            )
        lock_path = target.with_name(f".{target.name}.save.lock")
        try:
            # 与 write_json_atomic 的目录语义一致：首次保存到新数据根时，
            # 必须先有父目录才能建立协调锁。
            target.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(
                lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600
            )
            # fdopen 失败时 descriptor 仍由外层 finally 关闭；不新增宽泛捕获。
            handle = os.fdopen(descriptor, "r+b")
            descriptor = None  # 文件描述符所有权已转交给 handle。
            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"\x00")
                handle.flush()
                os.fsync(handle.fileno())
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    os_locked = True
                    break
                except OSError as error:
                    if getattr(error, "errno", None) not in _BUSY_ERRNOS:
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise InstrumentRegistryLockError(
                            f"设备表 {target} 保存繁忙：{budget:g}s 内未取得进程协调锁"
                        ) from error
                    time.sleep(min(0.01, remaining))
        except OSError as error:
            raise InstrumentRegistryLockError(
                f"设备表 {target} 获取保存协调锁失败: {error}"
            ) from error
        try:
            yield target
        finally:
            release_error: OSError | None = None
            if os_locked:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError as error:
                    release_error = error
            try:
                handle.close()
            except OSError as error:
                release_error = release_error or error
            if release_error is not None:
                body_error = sys.exc_info()[1]
                lock_error = InstrumentRegistryLockError(
                    f"设备表 {target} 释放保存协调锁失败: {release_error}"
                )
                if body_error is not None:
                    body_error.add_note(str(lock_error))
                else:
                    raise lock_error from release_error
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if handle is not None and not handle.closed:
            try:
                handle.close()
            except OSError:
                pass
        if thread_locked:
            entry.lock.release()
        _release(key, entry)


__all__ = [
    "InstrumentRegistryLockError",
    "active_registry_lock_count",
    "registry_save_lock",
]
