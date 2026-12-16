"""运行级协调器的线程、跨进程、超时与资源释放契约。"""

from __future__ import annotations

import multiprocessing
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from application.ports.run_repository import (
    RunRepositoryBusyError,
    RunRepositoryError,
    RunRepositoryLockError,
)
from infrastructure.persistence.run_coordinator import (
    RunCoordinator,
    active_process_lock_count,
    run_lock_identity,
)


RUN_ID = "20261022T153000Z_a1b2c3d4"
OTHER_ID = "20261022T160000Z_deadbeef"


def _hold_child(root: str, run_id: str, connection, release_event, *, crash: bool) -> None:
    """spawn 子进程：取得锁后通知父进程，再等待释放或直接崩溃。"""
    try:
        with RunCoordinator(timeout=5).hold(
            root, run_id, operation="child-test", timeout=5
        ):
            connection.send(("locked", None))
            if crash:
                os._exit(0)
            if not release_event.wait(5):
                connection.send(("error", "release timeout"))
                return
        connection.send(("released", None))
    except BaseException as error:  # 子进程必须把失败传回，不能静默退出。
        connection.send(("error", f"{type(error).__name__}: {error}"))


class RunCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name) / "runs"
        self.root.mkdir()
        self.coordinator = RunCoordinator(timeout=1, poll_interval=0.005)

    def test_same_process_two_coordinators_share_one_critical_section(self):
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def holder():
            try:
                with self.coordinator.hold(self.root, RUN_ID, operation="holder"):
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("test release timeout")
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=holder)
        thread.start()
        self.assertTrue(entered.wait(5))
        try:
            with self.assertRaises(RunRepositoryBusyError) as raised:
                with RunCoordinator(timeout=0.02, poll_interval=0.002).hold(
                    self.root, RUN_ID, operation="contender"
                ):
                    self.fail("同一运行的第二个协调器不得进入临界区")
            self.assertEqual(raised.exception.run_id, RUN_ID)
            self.assertEqual(raised.exception.operation, "contender")
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_exception_releases_lock_for_next_operation(self):
        with self.assertRaisesRegex(RuntimeError, "body failed"):
            with self.coordinator.hold(self.root, RUN_ID, operation="failing"):
                raise RuntimeError("body failed")
        with self.coordinator.hold(self.root, RUN_ID, operation="retry", timeout=0.2):
            pass

    def test_different_runs_do_not_block_each_other(self):
        first = run_lock_identity(self.root, RUN_ID)
        other_id = OTHER_ID
        for index in range(100):
            candidate = f"other_run_{index}"
            if run_lock_identity(self.root, candidate).offset != first.offset:
                other_id = candidate
                break
        else:  # pragma: no cover - 1 MiB 槽位下几乎不可能发生。
            self.skipTest("未找到不同锁槽位的测试 run_id")
        with self.coordinator.hold(self.root, RUN_ID, operation="first", timeout=0.2):
            with self.coordinator.hold(
                self.root, other_id, operation="second", timeout=0.2
            ):
                pass

    def test_normalized_aliases_share_identity_but_distinct_roots_do_not(self):
        direct = run_lock_identity(self.root, RUN_ID)
        alias = run_lock_identity(self.root / "missing" / "..", RUN_ID)
        other_root = run_lock_identity(self.root.parent / "simulation-runs", RUN_ID)
        self.assertEqual(direct.digest, alias.digest)
        self.assertEqual(direct.offset, alias.offset)
        self.assertEqual(direct.lock_path, alias.lock_path)
        self.assertNotEqual(direct.digest, other_root.digest)

    def test_windows_run_id_case_aliases_share_identity(self):
        upper = run_lock_identity(self.root, RUN_ID.upper())
        lower = run_lock_identity(self.root, RUN_ID.lower())
        self.assertEqual(upper.digest, lower.digest)
        self.assertEqual(upper.offset, lower.offset)
        self.assertEqual(upper.lock_path, lower.lock_path)

    def test_lock_file_is_stable_outside_run_and_registry_is_bounded(self):
        before = active_process_lock_count()
        identity = run_lock_identity(self.root, RUN_ID)
        with self.coordinator.hold(self.root, RUN_ID, operation="stable"):
            self.assertTrue(identity.lock_path.is_file())
            self.assertFalse(identity.lock_path.is_relative_to(self.root))
        self.assertTrue(identity.lock_path.is_file())
        self.assertEqual(active_process_lock_count(), before)

    def test_release_failure_after_success_reports_committed_state(self):
        with patch(
            "infrastructure.persistence.run_coordinator.msvcrt.locking",
            side_effect=[None, OSError("unlock failed")],
        ):
            with self.assertRaises(RunRepositoryLockError) as raised:
                with self.coordinator.hold(self.root, RUN_ID, operation="release-failure"):
                    pass
        self.assertEqual(raised.exception.commit_state, "committed")
        self.assertEqual(raised.exception.run_id, RUN_ID)
        with self.coordinator.hold(self.root, RUN_ID, operation="after-release-failure"):
            pass

    def test_release_failure_does_not_mask_body_exception(self):
        with patch(
            "infrastructure.persistence.run_coordinator.msvcrt.locking",
            side_effect=[None, OSError("unlock failed")],
        ):
            with self.assertRaisesRegex(ValueError, "body primary") as raised:
                with self.coordinator.hold(self.root, RUN_ID, operation="body-and-release"):
                    raise ValueError("body primary")
        self.assertIn("释放协调锁失败", "\n".join(raised.exception.__notes__))

    def test_timeout_values_must_be_finite(self):
        for value in (float("nan"), float("inf"), -1):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    RunCoordinator(timeout=value)
        with self.assertRaises(ValueError):
            RunCoordinator(poll_interval=0)

    def test_unc_root_is_rejected_instead_of_silently_running_unlocked(self):
        for root in (r"\\server\share\runs", r"//server/share/runs"):
            with self.subTest(root=root):
                with patch.object(
                    Path,
                    "resolve",
                    side_effect=AssertionError("UNC 词法拒绝不得调用 Path.resolve"),
                ) as resolve:
                    with self.assertRaises(RunRepositoryLockError) as raised:
                        with self.coordinator.hold(
                            root, RUN_ID, operation="unsupported"
                        ):
                            self.fail("UNC 运行根不得进入临界区")
                resolve.assert_not_called()
                self.assertIsInstance(raised.exception, RunRepositoryError)
                self.assertRegex(str(raised.exception), "UNC|网络共享")
                self.assertEqual(raised.exception.run_id, RUN_ID)
                self.assertEqual(raised.exception.operation, "unsupported")
                self.assertEqual(raised.exception.commit_state, "not_committed")

    def test_unc_lexical_rejection_keeps_operation_and_run_id_validation_priority(self):
        root = r"\\server\share\runs"
        with patch.object(Path, "resolve", side_effect=AssertionError) as resolve:
            for operation, pattern in [("", "operation"), ("unsupported", "run_id")]:
                with self.subTest(operation=operation), self.assertRaisesRegex(ValueError, pattern):
                    with self.coordinator.hold(root, "invalid/run", operation=operation):
                        self.fail("校验失败不得进入临界区")
            resolve.assert_not_called()

    def test_local_paths_resolving_to_unc_are_rejected_after_resolution(self):
        for root in (r"\\?\C:\runs", r"\\.\C:\runs", "///dir/runs", self.root):
            with self.subTest(root=root), patch.object(
                Path, "resolve", return_value=Path(r"\\server\share\runs")
            ) as resolve:
                with self.assertRaisesRegex(RunRepositoryLockError, "UNC"):
                    with self.coordinator.hold(root, RUN_ID, operation="alias"):
                        self.fail("解析到网络路径时不得进入临界区")
                resolve.assert_called_once_with(strict=False)

    def test_cross_process_lock_times_out_then_succeeds_after_release(self):
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        release = context.Event()
        process = context.Process(
            target=_hold_child,
            args=(str(self.root), RUN_ID, child, release),
            kwargs={"crash": False},
        )
        process.start()
        child.close()
        self.addCleanup(self._stop_child, process, release, parent)
        self.assertTrue(parent.poll(5), "子进程未在限定时间内取得锁")
        self.assertEqual(parent.recv(), ("locked", None))

        with self.assertRaises(RunRepositoryBusyError):
            with self.coordinator.hold(
                self.root, RUN_ID, operation="parent-contender", timeout=0.03
            ):
                self.fail("子进程持锁时父进程不得进入")

        release.set()
        self.assertTrue(parent.poll(5))
        self.assertEqual(parent.recv(), ("released", None))
        process.join(5)
        self.assertEqual(process.exitcode, 0)
        with self.coordinator.hold(self.root, RUN_ID, operation="parent-retry", timeout=0.5):
            pass

    def test_process_crash_releases_os_region_lock(self):
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        release = context.Event()
        process = context.Process(
            target=_hold_child,
            args=(str(self.root), RUN_ID, child, release),
            kwargs={"crash": True},
        )
        process.start()
        child.close()
        self.addCleanup(self._stop_child, process, release, parent)
        self.assertTrue(parent.poll(5))
        self.assertEqual(parent.recv(), ("locked", None))
        process.join(5)
        self.assertEqual(process.exitcode, 0)
        with self.coordinator.hold(self.root, RUN_ID, operation="after-crash", timeout=0.5):
            pass

    @staticmethod
    def _stop_child(process, release, connection) -> None:
        release.set()
        process.join(1)
        if process.is_alive():
            process.terminate()
            process.join(1)
        connection.close()


if __name__ == "__main__":
    unittest.main()
