"""PG-01 A-3 Windows 锁原语探针；不接入生产，只使用临时目录。

R-5 收敛：本脚本只复跑锁原语实验（区域锁竞争、正常/崩溃释放与有界超时），
不再调用 manifest 写入口。B-3 之前的无基线 ``update_manifest(run_id, stale)``
丢更新演示属于历史证据，保留在 ``docs/PG-01阶段A并发与恢复契约.md`` 第 3.3 节；
该旧写法现在会被 ``RunManifestBaselineError`` 拒绝，不能用于证明当前仍有丢更新。
当前防丢更新的可重复证据在 ``tests/test_run_concurrency.py`` 与
``tests/test_run_manifest_mutation.py``。

探针采用失败关闭：任何关键锁语义不满足都抛错并返回非零退出码；诊断 JSON
不能替代验收。所有文件句柄和子进程都显式清理，不依赖临时目录删除释放资源。
"""
from __future__ import annotations

import json
import msvcrt
import multiprocessing as mp
import os
import platform
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def _lock(handle: int, timeout: float) -> bool:
    """Windows CRT 一字节区域锁；非阻塞重试实现有界等待。"""
    deadline = time.monotonic() + timeout
    while True:
        os.lseek(handle, 0, os.SEEK_SET)
        try:
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as error:
            if error.errno != 13:  # EACCES：区域已被占用
                raise
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.002)


@contextmanager
def _open_handle(path: Path, *, create: bool = False) -> Iterator[int]:
    flags = os.O_RDWR | (os.O_CREAT if create else 0)
    handle = os.open(path, flags, 0o600)
    try:
        yield handle
    finally:
        os.close(handle)


def _holder(path: str, acquired, release, crash: bool = False) -> None:
    handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.write(handle, b"x")
        if not _lock(handle, 0):
            raise RuntimeError("holder failed to acquire initial lock")
        acquired.set()
        if not release.wait(10):
            raise RuntimeError("holder release timeout")
        if crash:
            os._exit(7)
    finally:
        os.close(handle)


def _join_holder(process: mp.Process, expected_exitcode: int) -> None:
    process.join(10)
    _require(not process.is_alive(), "lock holder did not exit")
    _require(
        process.exitcode == expected_exitcode,
        f"lock holder exit={process.exitcode}, expected={expected_exitcode}",
    )


def _cleanup_holder(process: mp.Process, release) -> None:
    """尽力清理子进程；清理异常不得覆盖原始实验失败。"""
    primary_error = sys.exception()
    try:
        release.set()
        process.join(1)
        if process.is_alive():
            process.terminate()
            process.join(1)
        if not process.is_alive():
            process.close()
    except Exception as cleanup_error:
        if primary_error is None:
            raise
        primary_error.add_note(f"lock holder cleanup also failed: {cleanup_error}")


def _wait_for_lock(handle: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _lock(handle, 0):
            return True
        time.sleep(0.002)
    return _lock(handle, 0)


def _probe_cross_process(ctx, lock_path: Path, *, crash: bool) -> dict[str, object]:
    acquired, release = ctx.Event(), ctx.Event()
    holder = ctx.Process(
        target=_holder, args=(str(lock_path), acquired, release, crash)
    )
    result: dict[str, object] = {}
    holder.start()
    try:
        if not acquired.wait(10):
            raise RuntimeError(
                f"holder not acquired; exitcode={holder.exitcode}"
            )
        with _open_handle(lock_path) as other:
            result[f"cross_process_contended_crash_{crash}"] = not _lock(other, 0)
            release.set()
            _join_holder(holder, 7 if crash else 0)
            if crash:
                result["crash_exitcode"] = holder.exitcode
                result["released_after_crash"] = _wait_for_lock(other, 3)
            else:
                # 先等待正常退出，避免把“尚未调度到释放”误判为锁协议失败。
                result["released_after_normal_exit"] = _lock(other, 1)
    finally:
        _cleanup_holder(holder, release)
    return result


def _probe(root: Path) -> dict[str, object]:
    ctx = mp.get_context("spawn")
    result: dict[str, object] = {}
    control = root.parent / "control"
    control.mkdir()
    lock_path = control / "probe.lock"
    with _open_handle(lock_path, create=True) as handle:
        os.write(handle, b"x")
        _require(_lock(handle, 0), "initial lock acquisition failed")
        with _open_handle(lock_path) as other:
            started = time.monotonic()
            result["timeout_20ms_acquired"] = _lock(other, 0.02)
            result["timeout_elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
            try:
                os.unlink(lock_path)
                result["unlink_open_lock"] = "allowed"
            except OSError as error:
                result["unlink_open_lock"] = f"denied winerror={error.winerror}"
    # 各次使用独立控制文件，父进程只短暂打开，不留句柄。
    for crash in (False, True):
        result.update(
            _probe_cross_process(
                ctx, control / f"probe-{crash}.lock", crash=crash
            )
        )
    return result


def _validate_results(result: dict[str, object]) -> None:
    _require(result["timeout_20ms_acquired"] is False, "held lock was acquired before timeout")
    _require(
        result["cross_process_contended_crash_False"] is True,
        "cross-process contention was not observed for normal holder",
    )
    _require(
        result["cross_process_contended_crash_True"] is True,
        "cross-process contention was not observed for crashing holder",
    )
    _require(
        result["released_after_normal_exit"] is True,
        "lock was not released after normal holder exit",
    )
    _require(
        result["released_after_crash"] is True,
        "lock was not released after crashing holder exit",
    )
    _require(result["crash_exitcode"] == 7, "crashing holder did not exit with code 7")
    _require(
        result["unlink_open_lock"] == "denied winerror=32",
        f"unexpected unlink result: {result['unlink_open_lock']}",
    )


def main() -> None:
    if os.name != "nt":
        raise RuntimeError("Only Windows region locking is probed")
    print(json.dumps({"platform": platform.platform(), "python": sys.version}, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="pg01-a3-") as directory:
        root = Path(directory) / "runs"
        root.mkdir()
        result = _probe(root)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        _validate_results(result)


if __name__ == "__main__":
    main()
