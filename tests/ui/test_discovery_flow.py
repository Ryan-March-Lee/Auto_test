"""发现流程状态机直接测试：双端共用的阶段、转移、挂起与结果消费规则。

``discovery_flow`` 是 Widgets 面板与 QML 会话共用的发现流程（计划步骤 C2）。这里直接对
契约设门禁：模块不导入 QtWidgets 或任何面板/Quick 宿主；阶段枚举与转移表只有一份；
扫描成功 / 失败 / 取消、空结果、动效关闭与“已满一轮”的落位路径都由同一组事件驱动。
"""

import os
import subprocess
import sys
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from presentation.qt import discovery_flow as flow_module  # noqa: E402
from presentation.qt.scan_card_scene import WAIT_CYCLE_MS  # noqa: E402

PROBE = """
import sys

import presentation.qt.discovery_flow as flow

bad = [
    name
    for name in (
        "PySide6.QtWidgets",
        "presentation.qt.instrument_discovery_panel",
        "presentation.qt.quick.discovery_session",
        "presentation.qt.quick.discovery",
    )
    if name in sys.modules
]
print("bad=" + ",".join(bad))
print("step=" + str(flow.DiscoveryPhase.SCANNING is not None))
"""


class _Clock:
    """可手动拨动的单调时钟：流程只通过它读取扫描已经过了多久。"""

    def __init__(self, value=0.0):
        self.value = float(value)

    def __call__(self):
        return self.value


class DiscoveryFlowContractTests(unittest.TestCase):
    def make_flow(self, *, clock=None, motion=True, listener=None):
        return flow_module.DiscoveryFlow(
            clock=clock or _Clock(),
            motion_enabled=motion,
            on_change=listener,
        )

    def test_the_flow_module_is_qt_free_and_owns_the_only_enum(self):
        from presentation.qt import instrument_discovery_panel as panel

        self.assertIs(panel.DiscoveryPhase, flow_module.DiscoveryPhase)
        self.assertIs(panel.DiscoveryFlow, flow_module.DiscoveryFlow)
        self.assertFalse(
            hasattr(panel, "_PHASE_TRANSITIONS"),
            "面板不再保留第二张转移表",
        )
        self.assertFalse(
            hasattr(panel, "WAIT_FOR_FULL_CYCLE"),
            "结果消费策略只在流程里",
        )
        self.assertEqual(set(flow_module.PHASE_TRANSITIONS), set(flow_module.DiscoveryPhase))

        process = subprocess.run(
            [sys.executable, "-c", PROBE],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        lines = dict(line.split("=", 1) for line in process.stdout.splitlines())
        self.assertEqual(lines["bad"], "", "流程闭包不应到达 QWidget 或任一宿主")
        self.assertEqual(lines["step"], "True")

    def test_a_successful_scan_holds_then_deals_then_becomes_interactive(self):
        phases = []
        flow = self.make_flow(
            listener=lambda previous, phase, outcome: phases.append(phase.value)
        )

        flow.begin_scan()
        self.assertEqual(flow.phase.value, "scanning")
        self.assertTrue(flow.is_waiting)
        self.assertFalse(flow.can_scan)
        self.assertTrue(flow.can_cancel)

        payload = object()
        self.assertFalse(flow.hold("completed", payload))
        self.assertEqual(flow.phase.value, "result-pending")
        self.assertEqual(flow.pending, ("completed", payload))
        self.assertFalse(flow.can_scan)

        self.assertTrue(flow.wait_cycle_completed())
        self.assertEqual(flow.take_outcome(), ("completed", payload))
        self.assertIsNone(flow.pending)

        flow.set_phase(flow_module.DiscoveryPhase.DEALING, outcome="completed")
        self.assertEqual(flow.phase.value, "dealing")
        self.assertTrue(flow.can_back)
        flow.set_phase(flow_module.DiscoveryPhase.INTERACTIVE, outcome="deal-finished")
        self.assertEqual(flow.phase.value, "interactive")
        self.assertTrue(flow.is_interactive)
        self.assertTrue(flow.can_scan)

        self.assertEqual(
            phases,
            ["scanning", "result-pending", "dealing", "interactive"],
        )

    def test_failed_and_cancelled_outcomes_hold_then_return_to_idle(self):
        for kind in ("failed", "cancelled"):
            with self.subTest(kind=kind):
                flow = self.make_flow()
                flow.begin_scan()
                self.assertFalse(flow.hold(kind, "说明" if kind == "failed" else None))
                self.assertEqual(flow.phase.value, "result-pending")
                flow.wait_cycle_completed()
                flow.take_outcome()
                flow.set_phase(flow_module.DiscoveryPhase.IDLE, outcome=kind)
                self.assertEqual(flow.phase.value, "idle")
                self.assertIsNone(flow.pending)
                self.assertFalse(flow.is_waiting)

    def test_an_empty_result_returns_to_idle_without_entering_dealing(self):
        flow = self.make_flow()
        flow.begin_scan()
        self.assertFalse(flow.hold("completed", ()))
        flow.wait_cycle_completed()
        flow.take_outcome()
        flow.set_phase(flow_module.DiscoveryPhase.IDLE, outcome="completed-empty")
        self.assertEqual(flow.phase.value, "idle")

    def test_motion_disabled_or_the_product_policy_off_lands_immediately(self):
        flow = self.make_flow(motion=False)
        flow.begin_scan()
        self.assertTrue(flow.hold("completed", object()))

        with mock.patch.object(flow_module, "WAIT_FOR_FULL_CYCLE", False):
            policy_flow = self.make_flow()
            policy_flow.begin_scan()
            self.assertTrue(policy_flow.hold("completed", object()))

    def test_a_scan_that_outlived_one_cycle_lands_without_another_wait(self):
        clock = _Clock()
        flow = self.make_flow(clock=clock)
        flow.begin_scan()
        clock.value = WAIT_CYCLE_MS / 1000.0 + 0.1
        self.assertTrue(
            flow.hold("completed", object()),
            "扫描本身已满一轮，结论一到就允许落位",
        )

    def test_a_cycle_completed_before_the_result_does_not_land_it_early(self):
        flow = self.make_flow()
        flow.begin_scan()
        self.assertFalse(flow.wait_cycle_completed(), "没有挂起结论时只能返回 False")
        self.assertFalse(
            flow.hold("completed", object()),
            "结论到达之前走完的周期不算这一份结论的等待",
        )
        self.assertTrue(flow.wait_cycle_completed())

    def test_finishing_the_wait_for_a_page_leave_lands_the_pending_result(self):
        flow = self.make_flow()
        flow.begin_scan()
        self.assertFalse(flow.hold("completed", object()))
        self.assertTrue(flow.finish_wait(), "动效关闭或页面离开不再等牌堆周期")

    def test_take_outcome_hands_the_result_over_exactly_once(self):
        flow = self.make_flow()
        flow.begin_scan()
        payload = object()
        flow.hold("completed", payload)
        self.assertIs(flow.take_outcome()[1], payload)
        self.assertIsNone(flow.pending)
        self.assertIsNone(flow.take_outcome())

    def test_reset_drops_the_pending_outcome_and_late_cycles_do_nothing(self):
        flow = self.make_flow()
        flow.begin_scan()
        flow.hold("completed", object())
        flow.reset()
        self.assertEqual(flow.phase.value, "idle")
        self.assertIsNone(flow.pending)
        self.assertFalse(flow.wait_cycle_completed(), "已清空的结论不能被迟到周期补回")
        self.assertFalse(flow.can_cancel)

    def test_allowed_operations_follow_the_phase(self):
        flow = self.make_flow()
        self.assertTrue(flow.can_scan)
        self.assertTrue(flow.can_back)
        flow.begin_scan()
        self.assertTrue(flow.can_cancel)
        self.assertFalse(flow.can_back)
        flow.hold("completed", object())
        self.assertFalse(flow.can_scan)
        self.assertTrue(flow.can_cancel)
        self.assertFalse(flow.can_back)
        flow.wait_cycle_completed()
        flow.take_outcome()
        flow.set_phase(flow_module.DiscoveryPhase.DEALING)
        self.assertTrue(flow.can_back)
        self.assertFalse(flow.can_cancel)
        flow.close()
        self.assertFalse(flow.can_scan)
        self.assertFalse(flow.can_cancel)
        self.assertFalse(flow.can_back)

    def test_undefined_transitions_are_rejected_and_closed_is_terminal(self):
        flow = self.make_flow()
        with self.assertRaises(ValueError):
            flow.set_phase(flow_module.DiscoveryPhase.INTERACTIVE)
        self.assertEqual(flow.phase.value, "idle", "被拒绝的转移不改状态")

        flow.close()
        self.assertEqual(flow.phase.value, "closed")
        with self.assertRaises(ValueError):
            flow.set_phase(flow_module.DiscoveryPhase.SCANNING)
        self.assertEqual(flow.phase.value, "closed", "CLOSED 是终态")

    def test_the_same_phase_is_reported_without_being_treated_as_a_transition(self):
        seen = []
        flow = self.make_flow(
            listener=lambda previous, phase, outcome: seen.append(
                (previous.value, phase.value)
            )
        )
        flow.begin_scan()
        flow.set_phase(flow_module.DiscoveryPhase.SCANNING)
        self.assertEqual(seen[-1], ("scanning", "scanning"), "同阶段重入只重画，不算转移")


if __name__ == "__main__":
    unittest.main()
