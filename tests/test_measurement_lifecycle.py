"""PG-04 F2：测量控制生命周期状态机契约。

锁定等待继续的往返、停止意图幂等以及停止原因传播；三种状态模型的归属与边界见
``tests/test_state_model_boundaries.py``。
"""

import unittest

from application.dto import MeasurementStatus
from application.lifecycle import MeasurementLifecycle, StopIntent


class MeasurementLifecycleTests(unittest.TestCase):
    def test_normal_stop_completes_as_cancelled(self):
        lifecycle = MeasurementLifecycle().prepare().start().request_stop("用户停止")
        self.assertEqual(lifecycle.status, MeasurementStatus.STOPPING)
        stopped = lifecycle.worker_stopped("worker 已停止")
        self.assertEqual(stopped.status, MeasurementStatus.CANCELLED)
        self.assertEqual(stopped.stop_intent, StopIntent.NORMAL)

    def test_idle_is_not_terminal_and_terminal_states_cannot_continue(self):
        self.assertFalse(MeasurementStatus.IDLE.is_terminal)
        completed = MeasurementLifecycle().prepare().start().complete()
        with self.assertRaises(ValueError):
            completed.start()

    def test_waiting_for_continue_round_trips_back_to_running(self):
        running = MeasurementLifecycle().prepare().start()
        waiting = running.wait_for_continue()
        self.assertEqual(waiting.status, MeasurementStatus.WAITING_FOR_CONTINUE)
        self.assertIsNone(waiting.stop_intent)
        resumed = waiting.continue_running()
        self.assertEqual(resumed.status, MeasurementStatus.RUNNING)
        self.assertIsNone(resumed.stop_intent)

    def test_idle_cannot_jump_directly_to_waiting_for_continue(self):
        with self.assertRaises(ValueError):
            MeasurementLifecycle().wait_for_continue()

    def test_waiting_for_continue_can_be_stopped_and_keeps_the_stop_reason(self):
        waiting = MeasurementLifecycle().prepare().start().wait_for_continue()
        stopping = waiting.request_stop("等待接线时停止")
        self.assertEqual(stopping.status, MeasurementStatus.STOPPING)
        self.assertEqual(stopping.stop_intent, StopIntent.STOP)
        self.assertEqual(stopping.reason, "等待接线时停止")
        stopped = stopping.worker_stopped()
        self.assertEqual(stopped.status, MeasurementStatus.CANCELLED)
        self.assertEqual(stopped.reason, "等待接线时停止")

    def test_second_stop_request_is_idempotent(self):
        stopping = MeasurementLifecycle().prepare().start().request_stop("用户停止")
        repeated = stopping.request_stop("重复点击")
        self.assertIs(repeated, stopping)
        self.assertEqual(repeated.status, MeasurementStatus.STOPPING)
        self.assertEqual(repeated.reason, "用户停止")
        self.assertEqual(repeated.stop_intent, StopIntent.STOP)

    def test_stop_intent_on_existing_stopping_state_only_records_the_fact(self):
        external = MeasurementLifecycle(
            status=MeasurementStatus.STOPPING,
            reason="外部停止",
            error="清理失败",
        )
        self.assertIsNone(external.stop_intent)
        requested = external.request_stop("用户停止")
        self.assertIsNot(requested, external)
        self.assertEqual(requested.status, MeasurementStatus.STOPPING)
        # 首个停止原因是诊断事实；重复请求只登记意图，不覆盖已有原因和失败记录。
        self.assertEqual(requested.reason, "外部停止")
        self.assertEqual(requested.error, "清理失败")
        self.assertEqual(requested.stop_intent, StopIntent.STOP)

    def test_blank_stop_reason_is_rejected(self):
        running = MeasurementLifecycle().prepare().start()
        for reason in ("", "   "):
            with self.assertRaises(ValueError):
                running.request_stop(reason)

    def test_terminal_states_reject_stop_requests(self):
        completed = MeasurementLifecycle().prepare().start().complete()
        with self.assertRaises(ValueError):
            completed.request_stop("用户停止")

    def test_stop_intent_alias_keeps_a_single_stop_semantics(self):
        # NORMAL 是合并紧急停止前遗留的兼容别名，不代表第二种停止语义。
        self.assertIs(StopIntent.NORMAL, StopIntent.STOP)
        self.assertEqual(StopIntent.NORMAL.value, "stop")

    def test_non_enum_status_or_intent_is_rejected_at_construction(self):
        for status in ("running", "", None, 1):
            with self.subTest(status=status):
                with self.assertRaises(TypeError):
                    MeasurementLifecycle(status=status)
        with self.assertRaises(TypeError):
            MeasurementLifecycle(stop_intent="stop")

    def test_direct_transition_rejects_blank_reason_and_failure_text(self):
        preparing = MeasurementLifecycle().prepare()
        for reason in ("", "   "):
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError):
                    preparing.transition(MeasurementStatus.CANCELLED, reason=reason)
        for error in ("", "   "):
            with self.subTest(error=error):
                with self.assertRaises(ValueError):
                    preparing.transition(MeasurementStatus.FAILED, error=error)


class MeasurementLifecycleS31OwnershipTests(unittest.TestCase):
    """S3.1：UI 控制生命周期只表达单次 worker 停靠，不充当阶段任务存档状态机。"""

    def test_stopped_worker_does_not_encode_resume_archive_lifecycle(self):
        fields = {item.name for item in MeasurementLifecycle.__dataclass_fields__.values()}
        self.assertNotIn("resume_state", fields)
        self.assertNotIn("delivery_status", fields)
        self.assertNotIn("attempt_id", fields)
        self.assertNotIn("interruption_kind", fields)

        # 同一个控制终态 CANCELLED 可以对应存档里的手动停止、通信失败或写失败；
        # 三者后续能否续测只能由续测存档状态机与测量租约决定，不能由 RunStatus/UI 推断。
        stopped = (
            MeasurementLifecycle()
            .prepare()
            .start()
            .request_stop("用户停止")
            .worker_stopped("worker 已安全停靠")
        )
        self.assertEqual(stopped.status, MeasurementStatus.CANCELLED)
        self.assertEqual(stopped.reason, "worker 已安全停靠")

    def test_repeated_stop_requests_and_worker_stopped_keep_single_stop_fact(self):
        stopping = MeasurementLifecycle().prepare().start().request_stop("第一次停止")
        second = stopping.request_stop("第二次停止")
        third = second.request_stop("第三次停止")
        self.assertIs(second, stopping)
        self.assertIs(third, stopping)
        stopped = third.worker_stopped()
        self.assertEqual(stopped.status, MeasurementStatus.CANCELLED)
        self.assertEqual(stopped.reason, "第一次停止")


if __name__ == "__main__":
    unittest.main()
