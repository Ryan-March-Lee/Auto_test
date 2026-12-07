"""Spawn a test child and require it to terminate without unwinding."""

from __future__ import annotations

import multiprocessing


def assert_crashes(test_case, target, *args) -> None:
    """Run a spawn child to an os._exit boundary and verify its exit code."""
    process = multiprocessing.get_context("spawn").Process(target=target, args=args)
    process.start()
    try:
        process.join(timeout=30)
        test_case.assertFalse(process.is_alive(), "崩溃替身子进程未在 30 秒内退出")
        test_case.assertEqual(process.exitcode, 7)
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        process.close()
