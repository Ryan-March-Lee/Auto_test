"""发现 worker 直接测试：成功、失败、取消、线程关闭与代次标记。

``DiscoveryWorker`` 是 Widgets 面板与 QML 会话共用的后台扫描线程（计划步骤 C1）。
这里不依赖任何界面：用假扫描器驱动真实 ``QThread``，只观察四个上报信号、扫描器的
调用顺序与线程收尾。观察 ``scanning 成功/失败/取消/旧代次/关闭`` 的界面消费路径仍在
``tests/integration/device_discovery``，本文件只证明 worker 自己的契约没有变。

注意：``token`` 由发起方递增，worker 只保存它；把迟到的结论丢掉是消费者的责任，
所以这里验证 token 随 worker 保存且过滤责任不在 worker 内部（与基线一致）。
"""

import os
import subprocess
import sys
import threading
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication  # noqa: E402

from application.ports.device_discovery import (  # noqa: E402
    SCAN_MODE_NETWORK,
    SCAN_MODE_SIMULATED,
    DeviceDiscoveryError,
)
from presentation.qt.discovery_worker import DiscoveryWorker  # noqa: E402
from tests.support.background_task_controls import pump_until  # noqa: E402
from tests.support.qt_cleanup import flush_deferred_deletes  # noqa: E402


class _Signals:
    """一次 worker 的生命期里收到的四类上报。"""

    def __init__(self):
        self.progress = []
        self.completed = []
        self.failed = []
        self.cancelled = 0
        self.finished = 0

    def attach(self, worker):
        worker.progress.connect(lambda done, total: self.progress.append((done, total)))
        worker.completed.connect(self.completed.append)
        worker.failed.connect(self.failed.append)
        worker.cancelled.connect(self._cancelled)
        worker.finished.connect(self._finished)
        return self

    def _cancelled(self):
        self.cancelled += 1

    def _finished(self):
        self.finished += 1

    @property
    def outcome(self):
        if self.completed:
            return "completed"
        if self.failed:
            return "failed"
        if self.cancelled:
            return "cancelled"
        return "none"


class _Scanner:
    """可注入的最小扫描器：记录出厂调用、取消标记与扫描参数。"""

    def __init__(self, result="result", *, gate=None, progress_steps=(), error=None):
        self.result = result
        self.gate = gate
        self.progress_steps = tuple(progress_steps)
        self.error = error
        self.cancel_event = None
        self.cancel_requests = 0
        self.subnet = None
        self.thread = None

    def set_cancel_event(self, event):
        self.cancel_event = event

    def request_cancel(self):
        self.cancel_requests += 1

    def scan(self, subnet, progress=None):
        from PySide6.QtCore import QThread

        self.subnet = subnet
        self.thread = QThread.currentThread()
        for done, total in self.progress_steps:
            if progress is not None:
                progress(done, total)
        if self.gate is not None:
            self.gate.wait(3.0)
        if self.error is not None:
            raise self.error
        return self.result


class DiscoveryWorkerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_worker(self, factory, subnet="192.168.1.0/24", mode=SCAN_MODE_SIMULATED, token=0):
        worker = DiscoveryWorker(factory, subnet, mode, token=token)
        signals = _Signals().attach(worker)
        self.addCleanup(self._cleanup, worker)
        return worker, signals

    def _cleanup(self, worker):
        """先安全停机再销毁：拒绝关闭的线程不得被强杀。"""
        if worker.isRunning():
            worker.cancel_event.set()
            worker.requestInterruption()
            worker.wait(3000)
        worker.deleteLater()
        flush_deferred_deletes()

    def _run(self, worker, signals, timeout_ms=3000):
        worker.start()
        self.assertTrue(
            pump_until(lambda: worker.isFinished() and signals.finished, timeout_ms=timeout_ms),
            "worker 未在限时内结束（信号未到或线程未退出）",
        )
        return signals


class DiscoveryWorkerImportTests(unittest.TestCase):
    """worker 模块不得把 QWidget 或面板宿主拉进导入闭包。"""

    def test_module_imports_without_widgets_or_panel(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, presentation.qt.discovery_worker; "
                "print(sorted(m for m in sys.modules if m.startswith('PySide6.QtWidgets')));"
                "print('presentation.qt.instrument_discovery_panel' in sys.modules);",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["[]", "False"])

    def test_panel_reexports_the_same_class_once(self):
        from presentation.qt import instrument_discovery_panel

        self.assertIs(instrument_discovery_panel.DiscoveryWorker, DiscoveryWorker)
        self.assertEqual(DiscoveryWorker.__module__, "presentation.qt.discovery_worker")


class DiscoveryWorkerSuccessTests(DiscoveryWorkerTestCase):
    """成功一次扫描：结果原样上报，扫描参数与代次随 worker 保存。"""

    def test_success_reports_the_scanner_result_and_finishes(self):
        scanner = _Scanner(result={"devices": []})
        worker, signals = self.make_worker(
            lambda mode: scanner, subnet=" 192.168.1.0/24 ", token=7
        )
        self.assertEqual(worker.token, 7)
        self.assertEqual(worker.mode, SCAN_MODE_SIMULATED)
        self.assertIsNone(worker.scanner)
        self._run(worker, signals)
        self.assertEqual(signals.outcome, "completed")
        self.assertEqual(signals.completed, [{"devices": []}])
        self.assertEqual(signals.failed, [])
        self.assertEqual(signals.cancelled, 0)
        self.assertEqual(signals.progress, [])
        self.assertIs(worker.scanner, scanner)
        self.assertEqual(scanner.subnet, " 192.168.1.0/24 ")
        self.assertIsNot(scanner.thread, None)
        self.assertIsNotNone(scanner.cancel_event)

    def test_progress_is_forwarded_as_integer_pairs(self):
        scanner = _Scanner(progress_steps=[(1, 4), (2.0, 4.0)])
        worker, signals = self.make_worker(lambda mode: scanner)
        self._run(worker, signals)
        self.assertEqual(signals.progress, [(1, 4), (2, 4)])
        self.assertEqual(signals.outcome, "completed")

    def test_network_mode_is_handed_to_the_factory(self):
        modes = []
        scanner = _Scanner()

        def factory(mode):
            modes.append(mode)
            return scanner

        worker, signals = self.make_worker(factory, mode=SCAN_MODE_NETWORK, token=1)
        self._run(worker, signals)
        self.assertEqual(modes, [SCAN_MODE_NETWORK])


class DiscoveryWorkerFailureTests(DiscoveryWorkerTestCase):
    """失败必须在界面上可重试：坏工厂与扫描异常各走一条固定文案。"""

    def test_factory_failure_reports_the_baseline_message(self):
        def factory(_mode):
            raise DeviceDiscoveryError("扫描器不可用")

        worker, signals = self.make_worker(factory)
        self._run(worker, signals)
        self.assertEqual(signals.outcome, "failed")
        self.assertEqual(signals.failed, ["无法开始扫描: 扫描器不可用"])
        self.assertEqual(signals.completed, [])

    def test_factory_oserror_and_valueerror_use_the_same_message(self):
        for error in (OSError("没有端口"), ValueError("坏参数")):
            with self.subTest(error=type(error).__name__):
                def factory(_mode, error=error):
                    raise error

                worker, signals = self.make_worker(factory)
                self._run(worker, signals)
                self.assertEqual(signals.failed, [f"无法开始扫描: {error}"])

    def test_discovery_error_during_scan_is_passed_through(self):
        scanner = _Scanner(error=DeviceDiscoveryError("网段不可达"))
        worker, signals = self.make_worker(lambda mode: scanner)
        self._run(worker, signals)
        self.assertEqual(signals.failed, ["网段不可达"])
        self.assertEqual(signals.cancelled, 0)

    def test_runtime_error_during_scan_is_prefixed(self):
        for error in (RuntimeError("线程池关闭"), OSError("socket 失败"), ValueError("坏地址")):
            with self.subTest(error=type(error).__name__):
                scanner = _Scanner(error=error)
                worker, signals = self.make_worker(lambda mode: scanner)
                self._run(worker, signals)
                self.assertEqual(signals.failed, [f"扫描失败: {error}"])


class DiscoveryWorkerCancellationTests(DiscoveryWorkerTestCase):
    """取消发生在扫描前、扫描中与中断请求三种时机都只上报 ``cancelled``。"""

    def test_cancel_before_start_reaches_the_scanner(self):
        scanner = _Scanner(result="ignored")
        worker, signals = self.make_worker(lambda mode: scanner)
        worker.cancel_event.set()
        self._run(worker, signals)
        self.assertEqual(signals.outcome, "cancelled")
        self.assertEqual(signals.cancelled, 1)
        self.assertEqual(signals.completed, [])
        self.assertEqual(scanner.cancel_requests, 1)

    def test_interruption_request_during_scan_cancels(self):
        gate = threading.Event()
        started = threading.Event()
        scanner = _Scanner(gate=gate)
        forward = scanner.scan

        def scan(subnet, progress=None):
            started.set()
            return forward(subnet, progress)

        scanner.scan = scan
        worker, signals = self.make_worker(lambda mode: scanner)
        worker.start()
        self.assertTrue(started.wait(3.0), "扫描未开始")
        worker.requestInterruption()
        gate.set()
        self.assertTrue(
            pump_until(lambda: worker.isFinished() and signals.finished, timeout_ms=3000)
        )
        self.assertEqual(signals.outcome, "cancelled")
        self.assertEqual(signals.completed, [])

    def test_cancel_during_scan_drops_the_result(self):
        gate = threading.Event()
        scanned = threading.Event()

        def scan(subnet, progress=None):
            scanned.set()
            gate.wait(3.0)
            return "late result"

        scanner = _Scanner(gate=gate)
        scanner.scan = scan
        worker, signals = self.make_worker(lambda mode: scanner)
        worker.start()
        self.assertTrue(scanned.wait(3.0), "扫描未开始")
        worker.cancel_event.set()
        gate.set()
        self.assertTrue(
            pump_until(lambda: worker.isFinished() and signals.finished, timeout_ms=3000)
        )
        self.assertEqual(signals.outcome, "cancelled")
        self.assertEqual(signals.completed, [])

    def test_shutdown_waits_for_the_thread_instead_of_killing_it(self):
        scanner = _Scanner(result="ignored")
        worker, signals = self.make_worker(lambda mode: scanner)
        self._run(worker, signals)
        self.assertTrue(worker.isFinished())
        self.assertTrue(worker.wait(3000))
        self.assertFalse(worker.isRunning())
        # worker 持有父对象时仍可安全删除：线程已退出，界面侧只按引用释放。
        self.assertIsNone(worker.parent())


if __name__ == "__main__":
    unittest.main()
