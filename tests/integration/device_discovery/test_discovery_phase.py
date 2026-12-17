"""共享发现会话的状态路径：扫描、等待、发牌、失败、取消与迟到结果。"""

import threading
import unittest
from time import monotonic
from unittest import mock

from infrastructure.discovery.instrument_discovery import (
    SCAN_MODE_SIMULATED, InstrumentDiscoveryError, build_scanner,
)
from infrastructure.discovery.simulated_network import demo_idn_responses
from presentation.qt import discovery_flow as flow_module
from presentation.qt.discovery_flow import DiscoveryPhase
from presentation.qt.discovery_worker import DiscoveryWorker
from presentation.qt.scan_card_scene import WAIT_CYCLE_MS

from .support import DiscoverySessionTestCase, registry


def demo_result():
    return build_scanner(registry=registry(), mode=SCAN_MODE_SIMULATED,
                         responses=demo_idn_responses(), timeout_s=0.02).scan("192.168.1.200/30")


class _GatedScanner:
    def __init__(self, result, gate):
        self.result, self.gate = result, gate
        self.cancel_event = None
        self.cancelled = False

    def set_cancel_event(self, event):
        self.cancel_event = event

    def request_cancel(self):
        self.cancelled = True

    def scan(self, subnet, progress=None):
        self.gate.wait(5)
        return self.result


class DiscoveryPhaseTests(DiscoverySessionTestCase):
    def _finish_worker(self, panel):
        panel.worker.wait(5000)
        self.app.processEvents()
        self.app.processEvents()

    def _empty_factory(self, _mode):
        return build_scanner(registry=registry(), mode=SCAN_MODE_SIMULATED,
                             responses={}, timeout_s=0.02)

    def test_successful_scan_waits_deals_then_becomes_interactive(self):
        panel = self.make_panel()
        phases = []
        seen = []
        def record():
            phase = panel.phase().value
            if not seen or seen[-1] != phase:
                seen.append(phase)
                phases.append(phase)
        panel.session.changed.connect(record)
        panel.request_scan()
        self.assertIs(panel.phase(), DiscoveryPhase.SCANNING)
        self._finish_worker(panel)
        self.assertIs(panel.phase(), DiscoveryPhase.RESULT_PENDING)
        self.assertTrue(panel.session.discovery_state()["scanning"])
        panel.session.waitCycleFinished()
        self.assertIs(panel.phase(), DiscoveryPhase.DEALING)
        panel.session.dealFinished()
        panel.session.changed.emit()
        self.assertIs(panel.phase(), DiscoveryPhase.INTERACTIVE)
        self.assertTrue(panel.session.discovery_state()["selectable"])
        self.assertEqual(phases[-4:], ["scanning", "result-pending", "dealing", "interactive"])

    def test_empty_and_failed_results_return_to_idle_after_wait(self):
        for factory, expected in ((self._empty_factory, "未发现设备"),
                                  (lambda _m: (_ for _ in ()).throw(InstrumentDiscoveryError("设备表损坏")), "无法开始扫描")):
            with self.subTest(expected=expected):
                panel = self.make_panel(factory)
                panel.request_scan()
                self._finish_worker(panel)
                self.assertIs(panel.phase(), DiscoveryPhase.RESULT_PENDING)
                panel.session.waitCycleFinished()
                self.assertIs(panel.phase(), DiscoveryPhase.IDLE)
                self.assertEqual(panel.card_count(), 0)
                self.assertIn(expected, panel.status_label.text())

    def test_full_cycle_policy_can_be_disabled_for_all_outcomes(self):
        with mock.patch.object(flow_module, "WAIT_FOR_FULL_CYCLE", False):
            panel = self.make_panel()
            panel.request_scan()
            self._finish_worker(panel)
            self.assertIs(panel.phase(), DiscoveryPhase.DEALING)
            panel.session.dealFinished()
            self.assertIs(panel.phase(), DiscoveryPhase.INTERACTIVE)
            failed = self.make_panel(lambda _m: (_ for _ in ()).throw(InstrumentDiscoveryError("坏")))
            failed.request_scan()
            self._finish_worker(failed)
            self.assertIs(failed.phase(), DiscoveryPhase.IDLE)

    def test_clearing_during_scan_discards_late_result_and_cancels_scanner(self):
        gate = threading.Event()
        scanner = _GatedScanner(demo_result(), gate)
        panel = self.make_panel(lambda _mode: scanner)
        panel.request_scan()
        worker = panel.worker
        panel.clear_results()
        gate.set()
        worker.wait(5000)
        self.app.processEvents()
        self.app.processEvents()
        self.assertIs(panel.phase(), DiscoveryPhase.IDLE)
        self.assertEqual(panel.card_count(), 0)
        self.assertIsNone(panel.worker)
        self.assertTrue(scanner.cancelled)

    def test_clearing_while_waiting_discards_pending_outcome_and_late_cycle(self):
        panel = self.make_panel()
        panel.request_scan()
        self._finish_worker(panel)
        self.assertIs(panel.phase(), DiscoveryPhase.RESULT_PENDING)
        panel.clear_results()
        panel.session.waitCycleFinished()
        self.assertIs(panel.phase(), DiscoveryPhase.IDLE)
        self.assertEqual(panel.card_count(), 0)
        self.assertIsNone(panel._pending_outcome)

    def test_thread_start_failure_returns_to_idle(self):
        panel = self.make_panel()
        with mock.patch.object(DiscoveryWorker, "start", side_effect=RuntimeError("线程已耗尽")):
            panel.request_scan()
        self.assertIs(panel.phase(), DiscoveryPhase.IDLE)
        self.assertIsNone(panel.worker)
        self.assertIn("无法启动扫描线程", panel.status_label.text())

    def test_closed_session_ignores_late_signals(self):
        panel = self.make_panel()
        panel.request_scan()
        self.assertTrue(panel.shutdown())
        panel.session._completed(demo_result())
        panel.session._failed("迟到失败")
        panel.session._cancelled()
        panel.session.waitCycleFinished()
        self.app.processEvents()
        self.assertEqual(panel.card_count(), 0)
        panel.request_scan()
        self.assertIsNone(panel.worker)

    def test_programmatic_scan_is_refused_mid_deal(self):
        panel = self.make_panel()
        panel.request_scan()
        self._finish_worker(panel)
        panel.session.waitCycleFinished()
        self.assertIs(panel.phase(), DiscoveryPhase.DEALING)
        panel.request_scan()
        self.assertIs(panel.phase(), DiscoveryPhase.DEALING)

    def test_long_scan_lands_without_another_cycle(self):
        panel = self.make_panel()
        panel.request_scan()
        panel.session._flow._scan_started_at = monotonic() - WAIT_CYCLE_MS / 1000.0 - 0.1
        self._finish_worker(panel)
        self.assertIs(panel.phase(), DiscoveryPhase.DEALING)
        panel.session.dealFinished()
        self.assertIs(panel.phase(), DiscoveryPhase.INTERACTIVE)

    def test_pending_outcome_has_one_owner(self):
        panel = self.make_panel()
        panel.request_scan()
        self._finish_worker(panel)
        self.assertIs(panel._pending_outcome, panel._flow.pending)
        self.assertEqual(panel._pending_outcome[0], "completed")


if __name__ == "__main__":
    unittest.main()
