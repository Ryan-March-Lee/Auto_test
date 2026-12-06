"""PG-01 A-3 Windows 并发能力探针；不接入生产，只使用临时目录。

历史证据说明（R-5）：本脚本保留 B-3 之前的丢更新演示，其中
``update_manifest(run_id, stale)`` 不携带 ``baseline=``。B-3 之后仓储会以
``RunManifestBaselineError`` 拒绝这类写，因此本脚本不再用于“当前仍有丢更新”
的结论；当前防丢更新的可重复证据在 ``tests/test_run_concurrency.py`` 与
``tests/test_run_manifest_mutation.py``。锁原语实验（区域锁竞争、崩溃释放、
超时与不同偏移并发）不受影响，仍可运行。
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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from infrastructure.persistence.run_repository import RunRepository  # noqa: E402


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


def _writer(root: str, ready, written, register: bool) -> None:
    repo = RunRepository(root)
    if register:
        (Path(root) / "probe/inputs/second.json").write_text("{}", encoding="utf-8")
        written.wait(timeout=10)
        repo.register_file("probe", "inputs/second.json")
        written.set()
    else:
        stale = repo.load_manifest("probe")
        ready.set()
        written.wait(timeout=10)
        repo.update_manifest("probe", stale)


def _holder(path: str, acquired, release, crash=False) -> None:
    handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    os.write(handle, b"x")
    assert _lock(handle, 0)
    acquired.set()
    release.wait(10)
    if crash:
        os._exit(7)
    os.close(handle)


def _probe(root: Path) -> dict[str, object]:
    repo = RunRepository(root)
    repo.create_run({}, run_id="probe")
    stale = repo.load_manifest("probe")
    (root / "probe/inputs/second.json").write_text("{}", encoding="utf-8")
    RunRepository(root).register_file("probe", "inputs/second.json")
    repo.update_manifest("probe", stale)
    result: dict[str, object] = {"thread_same_process_two_repos":
        "retained" if repo.load_manifest("probe").inputs else "lost_second_registration"}

    repo.update_manifest("probe", repo.load_manifest("probe"))
    if repo.load_manifest("probe").inputs:
        repo.discard_file("probe", "inputs/second.json")
    ctx = mp.get_context("spawn")
    ready, written = ctx.Event(), ctx.Event()
    workers = [ctx.Process(target=_writer, args=(str(root), ready, written, True)),
               ctx.Process(target=_writer, args=(str(root), ready, written, False))]
    for worker in workers:
        worker.start()
    if not ready.wait(10):
        raise RuntimeError("stale snapshot reader not ready")
    written.set()
    for worker in workers:
        worker.join(15)
        if worker.is_alive():
            worker.terminate()
            worker.join()
        if worker.exitcode != 0:
            raise RuntimeError(f"writer exit={worker.exitcode}")
    result["two_processes"] = ("retained" if repo.load_manifest("probe").inputs
                               else "lost_second_registration")
    result["final_input_paths"] = [item.path for item in repo.load_manifest("probe").inputs]

    lock_path = root.parent / "control/probe.lock"
    lock_path.parent.mkdir()
    handle = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    os.write(handle, b"x")
    assert _lock(handle, 0)
    other = os.open(lock_path, os.O_RDWR)
    started = time.monotonic()
    result["timeout_20ms_acquired"] = _lock(other, 0.02)
    result["timeout_elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
    try:
        os.unlink(lock_path)
        result["unlink_open_lock"] = "allowed"
    except OSError as error:
        result["unlink_open_lock"] = f"denied winerror={error.winerror}"
    os.close(other)
    os.close(handle)
    # 各次使用独立控制文件，父进程只短暂打开，不留句柄。
    for crash in (False, True):
        lock_path = root.parent / f"control/probe-{crash}.lock"
        acquired, release = ctx.Event(), ctx.Event()
        holder = ctx.Process(target=_holder, args=(str(lock_path), acquired, release, crash))
        holder.start()
        if not acquired.wait(10):
            raise RuntimeError("holder not acquired")
        other = os.open(lock_path, os.O_RDWR)
        result[f"cross_process_contended_crash_{crash}"] = not _lock(other, 0)
        if crash:
            release.set()
            holder.join(10)
            deadline = time.monotonic() + 3
            released = False
            while time.monotonic() < deadline:
                if _lock(other, 0):
                    released = True
                    break
                time.sleep(0.002)
            result["crash_exitcode"] = holder.exitcode
            result["released_after_crash"] = released
            if not released:
                raise RuntimeError("OS did not release lock after crash")
        else:
            release.set()
            result["released_after_normal_exit"] = _lock(other, 1)
        holder.join(10)
        os.close(other)
        if holder.is_alive():
            holder.terminate()
            holder.join()
            raise RuntimeError("lock holder did not exit")
    return result


def main() -> None:
    if os.name != "nt":
        raise RuntimeError("Only Windows LockFileEx is probed")
    print(json.dumps({"platform": platform.platform(), "python": sys.version}, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="pg01-a3-") as directory:
        root = Path(directory) / "runs"
        root.mkdir()
        print(json.dumps(_probe(root), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
