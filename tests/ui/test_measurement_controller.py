import os
import time
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from PySide6.QtCore import QThread, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from presentation.qt.measurement_controller import MeasurementController
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus
from presentation.qt.workers import BaseWorker, InstrumentWorker

from tests.contract_doubles import contract_run
from tests.support.background_task_controls import pump_until, wait_for_thread_exit
from tests.support.qt_cleanup import flush_deferred_deletes


# 测量命令在构造期就要求有效运行契约（D1/D10），因此空替身不再够用：
# 这里用共享的契约替身，controller 断言只关心命令与 worker 的转发。
_PREPARED_RUN = contract_run()

_PROJECT_ROOT = Path(__file__).parents[2]


class Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def disconnect(self, slot):
        self.slots.remove(slot)

    def emit(self, *args):
        for slot in tuple(self.slots):
            slot(*args)


class Signals:
    def __init__(self):
        for name in (
            "progress", "message", "data_update", "result", "finished",
            "stopped", "error", "step_pause", "recovery_progress", "terminal",
            "identity_bound", "resume_result",
        ):
            setattr(self, name, Signal())


class Port:
    def __init__(self):
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


class Worker:
    def __init__(self, kind=None):
        self.signals = Signals()
        self.kind = kind
        self.start_calls = 0
        self.stop_calls = 0
        self.continue_calls = 0
        self.wait_result = True

    def start(self):
        self.start_calls += 1

    def stop(self):
        self.stop_calls += 1

    def continue_stage2_measurement(self):
        self.continue_calls += 1

    def wait(self, timeout=None):
        return self.wait_result


class MeasurementControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if not isinstance(cls.app, QApplication):
            raise RuntimeError("UI tests require an existing QApplication")

    def setUp(self):
        self.workers = []
        self.factory_calls = []
        self.factories = {
            kind: self._make_factory(kind) for kind in MeasurementKind
        }
        self.port = Port()
        self.controller = MeasurementController(
            self.factories, lambda: "runtime-config.json", measurement_port=self.port
        )
        self.errors = []
        self.rejections = []
        self.controller.signals.error.connect(self.errors.append)
        self.controller.signals.rejected.connect(self.rejections.append)

    def _make_factory(self, kind):
        def factory(command, *, measurement_port=None):
            self.factory_calls.append((kind, command, measurement_port))
            worker = Worker(kind)
            worker.command = command
            worker.measurement_port = measurement_port
            self.workers.append(worker)
            return worker

        return factory

    def test_each_measurement_entry_uses_matching_factory(self):
        command = MeasurementCommand("page-config.json", _PREPARED_RUN)

        for kind, start in (
            (MeasurementKind.CABLE_LOSS, self.controller.start_cable_loss),
            (MeasurementKind.DRIVER_MAPPING, self.controller.start_driver_mapping),
            (MeasurementKind.AMPLIFIER, self.controller.start_amplifier),
        ):
            self.assertTrue(start(command))
            worker = self.workers[-1]
            self.assertEqual(worker.kind, kind)
            self.assertEqual(self.factory_calls[-1][0], kind)
            self.assertIs(self.factory_calls[-1][2], self.port)
            worker.signals.result.emit({"kind": kind.value})
            worker.signals.finished.emit()

    def test_selects_factory_and_cleans_worker_after_finished(self):
        command = MeasurementCommand("page-config.json", _PREPARED_RUN)
        self.assertTrue(self.controller.start_cable_loss(command))
        worker = self.workers[-1]
        self.assertEqual(worker.command.config_path, "runtime-config.json")
        self.assertIs(worker.measurement_port, self.port)
        self.assertEqual(self.controller.state.status, MeasurementStatus.RUNNING)

        worker.signals.result.emit({"value": 1})
        worker.signals.finished.emit()

        self.assertEqual(self.controller.state.status, MeasurementStatus.COMPLETED)
        self.assertIsNone(self.controller.current_worker)
        self.assertTrue(self.controller.start_amplifier(command))

    def test_controller_does_not_close_external_measurement_port(self):
        command = MeasurementCommand("config.json", _PREPARED_RUN)
        self.assertTrue(self.controller.start_amplifier(command))
        worker = self.workers[-1]

        worker.signals.result.emit({"value": 1})
        worker.signals.finished.emit()

        self.assertEqual(self.port.close_calls, 0)
        self.assertTrue(self.controller.start_driver_mapping(command))
        worker = self.workers[-1]
        self.assertTrue(self.controller.stop())
        worker.signals.stopped.emit("用户停止")
        self.assertEqual(self.port.close_calls, 0)

        self.assertTrue(self.controller.start_cable_loss(command))
        worker = self.workers[-1]
        self.assertTrue(self.controller.stop())
        worker.signals.stopped.emit("用户停止")
        self.assertEqual(self.port.close_calls, 0)

        def broken_factory(command, *, measurement_port=None):
            raise RuntimeError("构造失败")

        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: broken_factory},
            lambda: "config.json",
            measurement_port=self.port,
        )
        self.assertFalse(controller.start_amplifier(command))
        self.assertEqual(self.port.close_calls, 0)

    def test_runtime_config_provider_is_the_worker_config_authority(self):
        self.assertTrue(self.controller.start_amplifier(MeasurementCommand("stale.json", _PREPARED_RUN)))
        self.assertEqual(self.workers[-1].command.config_path, "runtime-config.json")

    def test_rejects_concurrent_start(self):
        command = MeasurementCommand("config.json", _PREPARED_RUN)
        self.assertTrue(self.controller.start_driver_mapping(command))
        self.assertFalse(self.controller.start_amplifier(command))
        self.assertEqual(self.rejections, ["已有测量正在运行"])
        self.assertEqual(len(self.workers), 1)

    def test_error_cleans_worker_and_is_restartable(self):
        command = MeasurementCommand("config.json", _PREPARED_RUN)
        self.assertTrue(self.controller.start_amplifier(command))
        self.workers[-1].signals.error.emit("测量失败")
        self.assertEqual(self.controller.state.status, MeasurementStatus.FAILED)
        self.assertEqual(self.errors, ["测量失败"])
        self.assertIsNone(self.controller.current_worker)
        self.assertTrue(self.controller.start_cable_loss(command))

    def test_cable_loss_pause_and_stage2_continue_are_controller_operations(self):
        command = MeasurementCommand("config.json", _PREPARED_RUN)
        self.assertTrue(self.controller.start_cable_loss(command))
        worker = self.workers[-1]
        worker.signals.step_pause.emit("请接线")
        self.assertEqual(self.controller.state.status, MeasurementStatus.WAITING_FOR_CONTINUE)
        self.assertTrue(self.controller.continue_cable_loss_stage2())
        self.assertEqual(worker.continue_calls, 1)
        self.assertEqual(self.controller.state.status, MeasurementStatus.RUNNING)

    def test_stop_intent_wins_over_late_worker_finished_event(self):
        self.assertTrue(self.controller.start_amplifier(MeasurementCommand("config.json", _PREPARED_RUN)))
        worker = self.workers[-1]
        self.assertTrue(self.controller.stop())
        worker.signals.result.emit({"value": 1})
        worker.signals.finished.emit()
        self.assertEqual(self.controller.state.status, MeasurementStatus.CANCELLED)
        self.assertEqual(self.controller.state.view_state.stop_reason, "用户停止")

    def test_termination_does_not_emit_finished(self):
        events = []
        self.controller.signals.finished.connect(lambda: events.append("finished"))
        self.controller.signals.stopped.connect(lambda reason: events.append(("stopped", reason)))
        self.assertTrue(self.controller.start_amplifier(MeasurementCommand("config.json", _PREPARED_RUN)))
        worker = self.workers[-1]
        self.controller.stop()
        worker.signals.finished.emit()
        self.assertEqual(events, [("stopped", "用户停止")])

    def test_shutdown_worker_exit_without_terminal_is_a_failure(self):
        command = MeasurementCommand("config.json", _PREPARED_RUN)
        self.assertTrue(self.controller.start_amplifier(command))
        worker = self.workers[-1]

        self.assertTrue(self.controller.shutdown(timeout_ms=25))
        self.assertEqual(worker.stop_calls, 1)
        self.assertIsNone(self.controller.current_worker)
        self.assertEqual(self.controller.state.status, MeasurementStatus.FAILED)
        self.assertEqual(
            self.errors,
            ["worker 线程结束但未报告终态"],
        )

    def test_shutdown_uses_worker_stopped_signal_as_terminal(self):
        class StoppingWorker(Worker):
            def wait(self, timeout=None):
                self.signals.stopped.emit("用户停止")
                return True

        worker = StoppingWorker()
        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: lambda *_args, **_kwargs: worker},
            lambda: "config.json",
        )
        errors = []
        stopped = []
        controller.signals.error.connect(errors.append)
        controller.signals.stopped.connect(stopped.append)

        self.assertTrue(
            controller.start_amplifier(MeasurementCommand("config.json", _PREPARED_RUN))
        )
        self.assertTrue(controller.shutdown(timeout_ms=25))
        self.assertEqual(worker.stop_calls, 1)
        self.assertIsNone(controller.current_worker)
        self.assertEqual(controller.state.status, MeasurementStatus.CANCELLED)
        self.assertEqual(stopped, ["用户停止"])
        self.assertEqual(errors, [])

    def test_shutdown_timeout_keeps_worker_for_retry(self):
        command = MeasurementCommand("config.json", _PREPARED_RUN)
        self.assertTrue(self.controller.start_amplifier(command))
        worker = self.workers[-1]
        worker.wait_result = False

        self.assertFalse(self.controller.shutdown(timeout_ms=25))
        self.assertIs(self.controller.current_worker, worker)
        self.assertEqual(self.controller.state.status, MeasurementStatus.STOPPING)

    def test_stage_begin_runs_before_worker_construction(self):
        class _ReusablePort:
            def __init__(self):
                self.begin_calls = 0

            def begin_stage(self):
                self.begin_calls += 1

        port = _ReusablePort()
        controller = MeasurementController(
            self.factories, lambda: "runtime-config.json", measurement_port=port
        )

        self.assertTrue(
            controller.start_amplifier(
                MeasurementCommand("config.json", _PREPARED_RUN)
            )
        )

        self.assertEqual(port.begin_calls, 1)
        self.assertEqual(len(self.factory_calls), 1)
        self.assertEqual(self.workers[-1].start_calls, 1)

    def test_stage_begin_failure_does_not_start_worker(self):
        class _NotReusablePort:
            def begin_stage(self):
                raise RuntimeError("RF 输出尚未关闭")

        controller = MeasurementController(
            self.factories, lambda: "runtime-config.json",
            measurement_port=_NotReusablePort(),
        )
        errors = []
        controller.signals.error.connect(errors.append)
        reasons = []
        controller.signals.stage_start_failed.connect(reasons.append)

        self.assertFalse(
            controller.start_amplifier(
                MeasurementCommand("config.json", _PREPARED_RUN)
            )
        )

        self.assertEqual(controller.state.status, MeasurementStatus.FAILED)
        self.assertEqual(errors, ["RF 输出尚未关闭"])
        self.assertEqual(self.factory_calls, [])
        self.assertIsNone(controller.current_worker)
        self.assertEqual(reasons, ["RF 输出尚未关闭"])

    def test_successful_start_does_not_report_a_stage_start_failure(self):
        reasons = []
        self.controller.signals.stage_start_failed.connect(reasons.append)

        self.assertTrue(
            self.controller.start_amplifier(
                MeasurementCommand("config.json", _PREPARED_RUN)
            )
        )

        self.assertEqual(reasons, [])

    def test_factory_failure_does_not_start_worker(self):
        def broken_factory(command, *, measurement_port=None):
            raise RuntimeError("构造失败")

        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: broken_factory}, lambda: "config.json"
        )
        controller.signals.error.connect(self.errors.append)
        reasons = []
        controller.signals.stage_start_failed.connect(reasons.append)
        self.assertFalse(controller.start_amplifier(MeasurementCommand("config.json", _PREPARED_RUN)))
        self.assertEqual(controller.state.status, MeasurementStatus.FAILED)
        self.assertEqual(self.errors, ["构造失败"])
        self.assertEqual(reasons, ["构造失败"])
        self.assertIsNone(controller.current_worker)

    def test_start_failure_cleans_worker_and_allows_restart(self):
        calls = 0
        def factory(command, *, measurement_port=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("线程启动失败")
            worker = Worker()
            self.workers.append(worker)
            return worker

        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: factory}, lambda: "config.json"
        )
        errors = []
        controller.signals.error.connect(errors.append)
        command = MeasurementCommand("config.json", _PREPARED_RUN)

        self.assertFalse(controller.start_amplifier(command))
        self.assertEqual(controller.state.status, MeasurementStatus.FAILED)
        self.assertEqual(errors, ["线程启动失败"])
        self.assertIsNone(controller.current_worker)

        self.assertTrue(controller.start_amplifier(command))

    def test_stopped_signal_cleans_worker_and_allows_restart(self):
        command = MeasurementCommand("config.json", _PREPARED_RUN)
        self.assertTrue(self.controller.start_driver_mapping(command))
        self.workers[-1].signals.stopped.emit("用户停止")

        self.assertEqual(self.controller.state.status, MeasurementStatus.CANCELLED)
        self.assertEqual(self.controller.state.view_state.stop_reason, "用户停止")
        self.assertIsNone(self.controller.current_worker)
        self.assertTrue(self.controller.start_amplifier(command))

    def test_waiting_cable_loss_can_be_stopped(self):
        self.assertTrue(
            self.controller.start_cable_loss(MeasurementCommand("config.json", _PREPARED_RUN))
        )
        worker = self.workers[-1]
        stopped = []
        self.controller.signals.stopped.connect(stopped.append)
        worker.signals.step_pause.emit("请接线")

        self.assertTrue(self.controller.stop())
        self.assertEqual(worker.stop_calls, 1)
        self.assertEqual(self.controller.state.status, MeasurementStatus.STOPPING)
        worker.signals.stopped.emit("用户停止")
        self.assertEqual(self.controller.state.status, MeasurementStatus.CANCELLED)
        self.assertEqual(stopped, ["用户停止"])
        self.assertIsNone(self.controller.current_worker)

    def test_stop_failure_is_reported_and_does_not_escape_to_page(self):
        class StopFailWorker(Worker):
            def stop(self):
                raise RuntimeError("停止失败")

        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: lambda command, measurement_port=None: StopFailWorker()},
            lambda: "config.json",
        )
        errors = []
        controller.signals.error.connect(errors.append)
        self.assertTrue(controller.start_amplifier(MeasurementCommand("config.json", _PREPARED_RUN)))
        self.assertFalse(controller.stop())
        self.assertEqual(errors, ["停止失败"])
        self.assertEqual(controller.state.status, MeasurementStatus.FAILED)
        self.assertIsNone(controller.current_worker)

    def test_finished_without_result_is_a_failure(self):
        self.assertTrue(self.controller.start_amplifier(MeasurementCommand("config.json", _PREPARED_RUN)))
        self.workers[-1].signals.finished.emit()
        self.assertEqual(self.controller.state.status, MeasurementStatus.FAILED)
        self.assertEqual(self.errors, ["worker 完成但未提供测量结果"])

    def test_finished_does_not_read_worker_service_as_result_fallback(self):
        self.assertTrue(self.controller.start_amplifier(MeasurementCommand("config.json", _PREPARED_RUN)))
        worker = self.workers[-1]
        worker.service = type("Service", (), {"last_result": {"unexpected": True}})()
        worker.signals.finished.emit()
        self.assertEqual(self.controller.state.status, MeasurementStatus.FAILED)
        self.assertEqual(self.errors, ["worker 完成但未提供测量结果"])

    def test_thread_finished_signal_is_emitted_after_worker_cleanup(self):
        events = []
        self.controller.signals.thread_finished.connect(
            lambda: events.append(self.controller.current_worker)
        )
        self.assertTrue(self.controller.start_amplifier(MeasurementCommand("config.json", _PREPARED_RUN)))
        worker = self.workers[-1]
        worker.signals.result.emit({"value": 1})
        worker.signals.finished.emit()

        self.assertEqual(events, [None])

    def test_terminal_fact_is_settled_with_identity_and_late_mismatch_is_dropped(self):
        from application.lifecycle.measurement_runtime import (
            MeasurementLaunchIdentity,
            MeasurementTerminalFact,
        )

        settlements = []
        self.controller.signals.terminal_settled.connect(settlements.append)
        events = []
        self.controller.signals.thread_finished.connect(
            lambda: events.append(self.controller.current_worker)
        )
        self.assertTrue(self.controller.start_cable_loss(MeasurementCommand("config.json", _PREPARED_RUN)))
        worker = self.workers[-1]
        run_id = _PREPARED_RUN.run_id
        sid = f"{run_id}:cable_loss"
        worker.signals.identity_bound.emit(
            MeasurementLaunchIdentity(
                mode="mock", run_id=run_id, stage="cable_loss",
                stage_task_id=sid, attempt_id=1,
            )
        )
        good = MeasurementTerminalFact(
            mode="mock", run_id=run_id, stage="cable_loss",
            stage_task_id=sid, attempt_id=1,
            outcome="stopped", reason="用户停止",
        )
        wrong = MeasurementTerminalFact(
            mode="formal", run_id="other-run", stage="cable_loss",
            stage_task_id="other-run:cable_loss", attempt_id=2,
            outcome="failed", reason="x",
        )
        # 相同 run/task 但不同 attempt 的迟到终态也必须丢弃。
        wrong_attempt = MeasurementTerminalFact(
            mode="mock", run_id=run_id, stage="cable_loss",
            stage_task_id=sid, attempt_id=2,
            outcome="stopped", reason="旧尝试",
        )
        worker.signals.terminal.emit(wrong)
        worker.signals.terminal.emit(wrong_attempt)
        worker.signals.terminal.emit(good)
        worker.signals.stopped.emit("用户停止")
        # 非线程 worker 终止后立即清理并结算：错误身份被丢弃，仅保留匹配事实。
        self.assertEqual(len(settlements), 1)
        self.assertIs(settlements[0].fact, good)
        self.assertTrue(settlements[0].thread_exited)
        self.assertEqual(settlements[0].stage, "cable_loss")
        self.assertEqual(events, [None])
        # 清理后再来的迟到终态事实被丢弃，不产生新的结算包。
        worker.signals.terminal.emit(good)
        self.assertEqual(len(settlements), 1)

    def test_completed_cable_loss_does_not_emit_terminal_settlement(self):
        settlements = []
        self.controller.signals.terminal_settled.connect(settlements.append)
        self.assertTrue(self.controller.start_cable_loss(MeasurementCommand("config.json", _PREPARED_RUN)))
        worker = self.workers[-1]
        worker.signals.result.emit({"value": 1})
        worker.signals.finished.emit()

        self.assertEqual(self.controller.state.status, MeasurementStatus.COMPLETED)
        self.assertEqual(settlements, [])

    def test_non_cable_loss_stop_does_not_emit_terminal_settlement(self):
        settlements = []
        stopped = []
        self.controller.signals.terminal_settled.connect(settlements.append)
        self.controller.signals.stopped.connect(stopped.append)
        self.assertTrue(
            self.controller.start_driver_mapping(
                MeasurementCommand("config.json", _PREPARED_RUN)
            )
        )
        worker = self.workers[-1]
        worker.signals.stopped.emit("用户停止")

        self.assertEqual(self.controller.state.status, MeasurementStatus.CANCELLED)
        self.assertEqual(settlements, [])
        self.assertEqual(stopped, ["用户停止"])

    def test_missing_or_rejected_terminal_fact_still_settles_with_launch_stage(self):
        from application.lifecycle.measurement_runtime import (
            MeasurementLaunchIdentity,
            MeasurementTerminalFact,
        )

        settlements = []
        self.controller.signals.terminal_settled.connect(settlements.append)
        self.assertTrue(self.controller.start_cable_loss(MeasurementCommand("config.json", _PREPARED_RUN)))
        worker = self.workers[-1]
        run_id = _PREPARED_RUN.run_id
        sid = f"{run_id}:cable_loss"
        worker.signals.identity_bound.emit(
            MeasurementLaunchIdentity(
                mode="mock", run_id=run_id, stage="cable_loss",
                stage_task_id=sid, attempt_id=1,
            )
        )
        late = MeasurementTerminalFact(
            mode="mock", run_id=run_id, stage="cable_loss",
            stage_task_id=sid, attempt_id=2,
            outcome="stopped", reason="旧尝试",
        )
        worker.signals.terminal.emit(late)
        worker.signals.error.emit("读数故障")

        self.assertEqual(len(settlements), 1)
        settlement = settlements[0]
        self.assertEqual(settlement.stage, "cable_loss")
        self.assertIsNone(settlement.fact)
        self.assertEqual(settlement.launch.run_id, run_id)
        self.assertEqual(settlement.launch.stage_task_id, sid)
        self.assertEqual(settlement.launch.attempt_id, 1)
        gaps = settlement.gaps()
        self.assertIn("停止/报错报告与清理事实", gaps)
        self.assertIn("端口释放未确认", gaps)

    def test_resume_action_results_are_completed_not_cancelled_and_never_settle_ports(self):
        request = SimpleNamespace(
            stage_task_id=f"{_PREPARED_RUN.run_id}:cable_loss"
        )
        for kind in ("new_task", "publish_recovery"):
            with self.subTest(kind=kind):
                created = []

                def factory(*, gate, request, stage_task_id=None, mode=None):
                    worker = Worker(MeasurementKind.CABLE_LOSS)
                    worker.is_resume_worker = True
                    worker.measurement_mode = mode
                    worker.prepared_run = SimpleNamespace(run_id=_PREPARED_RUN.run_id)
                    worker.requires_terminal_settlement = False
                    created.append(worker)
                    self.workers.append(worker)
                    return worker

                controller = MeasurementController(
                    self.factories, lambda: "runtime-config.json",
                    resume_worker_factory=factory,
                )
                stopped = []
                settlements = []
                resumed = []
                errors = []
                controller.signals.stopped.connect(stopped.append)
                controller.signals.error.connect(errors.append)
                controller.signals.terminal_settled.connect(settlements.append)
                controller.signals.resume_finished.connect(resumed.append)
                self.assertTrue(
                    controller.start_resume_cable_loss(
                        gate=object(), request=request,
                        stage_task_id=request.stage_task_id, mode="mock",
                    )
                )
                worker = created[-1]
                worker.signals.resume_result.emit(
                    {
                        "kind": kind,
                        "error": "",
                        "reason": "",
                        "stageTaskId": request.stage_task_id,
                        "attemptId": None,
                        "enteredLifecycle": False,
                        "outcome": SimpleNamespace(action=kind),
                        "terminalFact": None,
                    }
                )
                self.assertIs(controller.state.status, MeasurementStatus.COMPLETED)
                self.assertNotEqual(controller.state.status, MeasurementStatus.CANCELLED)
                self.assertEqual(stopped, [], "动作结果不得发取消事实")
                self.assertEqual(errors, [])
                self.assertEqual(settlements, [], "零尝试动作结果不得触发端口终态结算")
                self.assertEqual(len(resumed), 1)
                self.assertEqual(resumed[0]["kind"], kind)
                self.assertIsNone(controller.current_worker)
                self.assertFalse(controller.is_busy)

    def test_resume_slot_exception_still_emits_resume_finished_and_cleans_worker(self):
        request = SimpleNamespace(
            stage_task_id=f"{_PREPARED_RUN.run_id}:cable_loss"
        )
        created = []

        def factory(*, gate, request, stage_task_id=None, mode=None):
            worker = Worker(MeasurementKind.CABLE_LOSS)
            worker.is_resume_worker = True
            worker.measurement_mode = mode
            worker.prepared_run = SimpleNamespace(run_id=_PREPARED_RUN.run_id)
            worker.requires_terminal_settlement = True
            created.append(worker)
            self.workers.append(worker)
            return worker

        controller = MeasurementController(
            self.factories, lambda: "runtime-config.json",
            resume_worker_factory=factory,
        )
        resumed = []
        settlements = []
        controller.signals.resume_finished.connect(resumed.append)
        controller.signals.terminal_settled.connect(settlements.append)
        controller.signals.error.connect(
            lambda _text: (_ for _ in ()).throw(RuntimeError("error 槽抛错"))
        )
        self.assertTrue(
            controller.start_resume_cable_loss(
                gate=object(), request=request,
                stage_task_id=request.stage_task_id, mode="mock",
            )
        )
        worker = created[-1]
        worker.signals.resume_result.emit(
            {
                "kind": "failed",
                "error": "读数故障",
                "stageTaskId": request.stage_task_id,
                "attemptId": 1,
                "enteredLifecycle": True,
            }
        )
        self.assertEqual(len(resumed), 1)
        self.assertEqual(len(settlements), 1)
        self.assertIsNone(controller.current_worker)
        self.assertFalse(controller.is_busy)
        self.assertIs(controller.state.status, MeasurementStatus.FAILED)

    def test_resume_entry_fails_closed_without_factory_and_rejection_does_not_settle(self):
        request = SimpleNamespace(
            stage_task_id=f"{_PREPARED_RUN.run_id}:cable_loss"
        )
        self.assertFalse(
            self.controller.start_resume_cable_loss(gate=object(), request=request)
        )
        self.assertTrue(
            any("续测 worker 工厂" in item for item in self.errors), self.errors
        )
        self.assertFalse(self.controller.is_busy)

        created = []

        def factory(*, gate, request, stage_task_id=None, mode=None):
            worker = Worker(MeasurementKind.CABLE_LOSS)
            worker.is_resume_worker = True
            worker.measurement_mode = mode
            worker.prepared_run = SimpleNamespace(run_id=_PREPARED_RUN.run_id)
            worker.requires_terminal_settlement = False
            created.append(worker)
            self.workers.append(worker)
            return worker

        controller = MeasurementController(
            self.factories, lambda: "runtime-config.json", resume_worker_factory=factory
        )
        settlements = []
        errors = []
        controller.signals.terminal_settled.connect(settlements.append)
        controller.signals.error.connect(errors.append)
        self.assertTrue(
            controller.start_resume_cable_loss(
                gate=object(),
                request=request,
                stage_task_id=request.stage_task_id,
                mode="mock",
            )
        )
        worker = created[-1]
        worker.signals.identity_bound.emit(
            SimpleNamespace(
                mode="mock",
                run_id=_PREPARED_RUN.run_id,
                stage="cable_loss",
                stage_task_id=request.stage_task_id,
                attempt_id=1,
            )
        )
        worker.signals.resume_result.emit(
            {
                "kind": "rejected",
                "error": "安全门拒绝继续测量（已保留存档，未开测）",
                "stageTaskId": request.stage_task_id,
                "attemptId": None,
                "enteredLifecycle": False,
            }
        )
        self.assertEqual(settlements, [], "纯安全门拒绝不得进入原页终态锁页结算")
        self.assertIsNone(controller.current_worker)
        self.assertFalse(controller.is_busy)

    def test_resume_worker_completed_settles_complete_identity_fact(self):
        from application.lifecycle.measurement_runtime import (
            MeasurementLaunchIdentity,
            build_measurement_completion_fact,
        )

        run_id = _PREPARED_RUN.run_id
        sid = f"{run_id}:cable_loss"
        created = []

        def factory(*, gate, request, stage_task_id=None, mode=None):
            worker = Worker(MeasurementKind.CABLE_LOSS)
            worker.is_resume_worker = True
            worker.measurement_mode = mode
            worker.prepared_run = SimpleNamespace(run_id=run_id)
            worker.requires_terminal_settlement = True
            created.append(worker)
            return worker

        controller = MeasurementController(
            self.factories, lambda: "runtime-config.json", resume_worker_factory=factory
        )
        settlements = []
        resumed = []
        controller.signals.terminal_settled.connect(settlements.append)
        controller.signals.resume_finished.connect(resumed.append)
        self.assertTrue(
            controller.start_resume_cable_loss(
                gate=object(),
                request=SimpleNamespace(stage_task_id=sid),
                stage_task_id=sid,
                mode="mock",
            )
        )
        worker = created[-1]
        worker.signals.identity_bound.emit(
            MeasurementLaunchIdentity(
                mode="mock",
                run_id=run_id,
                stage="cable_loss",
                stage_task_id=sid,
                attempt_id=2,
            )
        )
        cleanup = SimpleNamespace(
            succeeded=True,
            rf_output="performed",
            power_supplies="skipped",
            resources="performed",
        )
        fact = build_measurement_completion_fact(
            mode="mock",
            run_id=run_id,
            stage="cable_loss",
            stage_task_id=sid,
            attempt_id=2,
            outcome="completed",
            reason="完成交付",
            cleanup_record=cleanup,
            attempt_end_confirmed=True,
            delivery_status="DELIVERED",
            port_release_confirmed=True,
        )
        worker.signals.terminal.emit(fact)
        worker.signals.resume_result.emit(
            {
                "kind": "completed",
                "error": "",
                "stageTaskId": sid,
                "attemptId": 2,
                "enteredLifecycle": True,
                "outcome": SimpleNamespace(
                    measurement_result={"status": "completed", "points": []},
                    measurement_completed=True,
                    report=SimpleNamespace(passed=True),
                ),
                "terminalFact": fact,
                "deliveryStatus": "DELIVERED",
            }
        )
        self.assertEqual(len(resumed), 1)
        self.assertEqual(len(settlements), 1)
        settlement = settlements[0]
        self.assertIs(settlement.fact, fact)
        self.assertTrue(settlement.thread_exited)
        self.assertEqual(settlement.stage, "cable_loss")
        self.assertEqual(settlement.launch.attempt_id, 2)
        self.assertEqual(settlement.launch.stage_task_id, sid)
        self.assertEqual(settlement.fact.gaps(), ())
        self.assertIsNone(controller.current_worker)

    def test_completed_worker_is_owned_until_exit_and_stale_callbacks_are_ignored(self):
        def factory(command, *, measurement_port=None):
            worker = Worker()
            worker.finished = Signal()
            self.workers.append(worker)
            return worker

        controller = MeasurementController({MeasurementKind.AMPLIFIER: factory}, lambda: "config.json")
        completions = []
        recoveries = []
        controller.signals.thread_finished.connect(lambda: completions.append(controller.current_worker))
        controller.signals.recovery_progress.connect(recoveries.append)
        command = MeasurementCommand("config.json", _PREPARED_RUN)
        self.assertTrue(controller.start_amplifier(command))
        self.assertEqual(controller.active_run_id, command.prepared_run.run_id)
        worker = self.workers[-1]
        stale_exit, = worker.finished.slots
        stale_error, = worker.signals.error.slots
        stale_recovery, = worker.signals.recovery_progress.slots
        event = SimpleNamespace(run_id=command.prepared_run.run_id, phase="reconnecting")
        worker.signals.result.emit({"value": 1})
        worker.signals.finished.emit()
        worker.signals.recovery_progress.emit(event)

        self.assertEqual(controller.state.status, MeasurementStatus.COMPLETED)
        self.assertIsNone(controller.active_run_id)
        self.assertTrue(controller.is_busy)
        self.assertFalse(controller.start_amplifier(command))
        with self.assertRaises(RuntimeError):
            controller.set_measurement_port(None)
        worker.wait_result = False
        self.assertFalse(controller.shutdown(0))
        self.assertIs(controller.current_worker, worker)
        worker.wait_result = True
        self.assertTrue(controller.shutdown(0))
        self.assertEqual(worker.stop_calls, 0)
        self.assertEqual(completions, [None])

        self.assertTrue(controller.start_amplifier(command))
        stale_error("旧线程失败")
        stale_recovery(event)
        stale_exit()
        self.assertEqual(recoveries, [])
        self.workers[-1].signals.recovery_progress.emit(event)
        self.assertEqual(recoveries, [event])
        self.assertIs(controller.current_worker, self.workers[-1])
        self.assertEqual(controller.state.status, MeasurementStatus.RUNNING)
        self.assertEqual(completions, [None])
        self.workers[-1].finished.emit()
        self.assertEqual(completions, [None, None])


class QtMeasurementThreadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def test_real_worker_keeps_signals_owned_until_thread_exit(self):
        class ControlledInstrumentWorker(InstrumentWorker):
            def __init__(self, prepared_run):
                super().__init__(prepared_run, connect_factory=Mock())
                self.allowed_to_finish = Event()

            def run(self):
                # Do not open hardware: this test only exercises Qt ownership and
                # the controller's real QThread.finished cleanup path.
                self.allowed_to_finish.wait()

        worker = ControlledInstrumentWorker(_PREPARED_RUN)
        signals = worker.signals
        self.assertIs(signals.parent(), worker)
        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: lambda *_args, **_kwargs: worker},
            lambda: "config.json",
        )
        try:
            self.assertTrue(
                controller.start_amplifier(
                    MeasurementCommand("config.json", _PREPARED_RUN)
                )
            )
            self.assertTrue(pump_until(lambda: worker.isRunning()))
            self.assertIs(controller.current_worker, worker)
            self.assertTrue(isValid(signals))
            self.assertFalse(controller.shutdown(0))
            self.assertIs(controller.current_worker, worker)
            self.assertTrue(isValid(signals))

            worker.allowed_to_finish.set()
            self.assertTrue(controller.shutdown(3000))
            self.assertIsNone(controller.current_worker)
            flush_deferred_deletes()
            self.assertFalse(isValid(worker))
            self.assertFalse(isValid(signals))
        finally:
            worker.allowed_to_finish.set()
            if isValid(worker):
                worker.stop()
            if isValid(worker):
                self.assertTrue(wait_for_thread_exit(worker, timeout_ms=3000))
            self.app.processEvents()
            flush_deferred_deletes()

    def test_shutdown_processes_queued_real_thread_terminal(self):
        class DelayedStoppedWorker(BaseWorker):
            def run(self):
                time.sleep(0.05)
                self.signals.stopped.emit("用户停止")

        worker = DelayedStoppedWorker()
        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: lambda *_args, **_kwargs: worker},
            lambda: "config.json",
        )
        errors = []
        stopped = []
        rejected = []
        reentrant = []
        controller.signals.error.connect(errors.append)
        controller.signals.stopped.connect(stopped.append)
        controller.signals.rejected.connect(rejected.append)

        def try_reenter():
            reentrant.append(controller.start_amplifier(MeasurementCommand("config.json", _PREPARED_RUN)))
            reentrant.append(controller.shutdown(0))

        try:
            self.assertTrue(
                controller.start_amplifier(
                    MeasurementCommand("config.json", _PREPARED_RUN)
                )
            )
            QTimer.singleShot(0, try_reenter)
            self.assertTrue(controller.shutdown(1000))
            self.assertEqual(reentrant, [False, False])
            self.assertEqual(rejected, ["测量正在关闭，不能开始新的测量"])
            self.assertIsNone(controller.current_worker)
            self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
            self.assertEqual(stopped, ["用户停止"])
            self.assertEqual(errors, [])
        finally:
            worker.stop()
            worker.wait(1000)
            self.app.processEvents()
            flush_deferred_deletes()

    def test_business_completion_waits_for_real_qthread_to_exit(self):
        allow_exit = Event()

        class HeldWorker(BaseWorker):
            def run(self):
                self.signals.result.emit({"value": 1})
                self.signals.finished.emit()
                allow_exit.wait(10)

        worker = HeldWorker()
        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: lambda *args, **kwargs: worker}, lambda: "config.json"
        )
        deliveries = []
        controller.signals.finished.connect(lambda: deliveries.append(QThread.currentThread()))
        completions = []
        controller.signals.thread_finished.connect(lambda: completions.append(controller.current_worker))
        try:
            self.assertTrue(controller.start_amplifier(MeasurementCommand("config.json", _PREPARED_RUN)))
            for _ in range(200):
                if deliveries:
                    break
                QTest.qWait(5)
            self.assertEqual(deliveries, [self.app.thread()])
            self.assertEqual(controller.state.status, MeasurementStatus.COMPLETED)
            self.assertTrue(worker.isRunning())
            self.assertFalse(controller.shutdown(0))
            self.assertEqual(completions, [])
        finally:
            allow_exit.set()
            self.assertTrue(worker.wait(5000))
            self.app.processEvents()
            flush_deferred_deletes()
        self.assertEqual(completions, [None])
        self.assertFalse(isValid(worker))


class ResumeCableLossWorkerQThreadTests(unittest.TestCase):
    """真实 ``ResumeCableLossWorker`` QThread 的逐终态/所有权/可重启回归。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def _ok_cleanup():
        return SimpleNamespace(
            succeeded=True,
            rf_output="performed",
            power_supplies="skipped",
            resources="performed",
        )

    @staticmethod
    def _failed_cleanup():
        return SimpleNamespace(
            succeeded=False,
            rf_output="failed",
            power_supplies="skipped",
            resources="failed",
        )

    @staticmethod
    def _report(sid, attempt_id=1, cleanup=None):
        return SimpleNamespace(
            run_id=sid.split(":", 1)[0],
            stage="cable_loss",
            stage_task_id=sid,
            attempt_id=attempt_id,
            cleanup_record=cleanup,
            time_known=True,
            ended_at="2027-01-01T00:00:00Z",
            interruption_kind="manual_stop",
            close_notes=(),
        )

    def _gate(self, kind, sid, *, owns=True, cleanup=None):
        from application.ports.cancellation import CancellationMode, MeasurementCancelled
        from application.resume.safety_gate import ResumeSafetyGateError

        port = SimpleNamespace(name="port")
        state = {"port": port, "kind": kind, "sid": sid, "owns": owns,
                 "cleanup": cleanup, "calls": []}

        class Gate:
            def explicit_continue(self_gate, request, **kwargs):
                state["calls"].append(dict(kwargs))
                if kind == "rejected":
                    raise ResumeSafetyGateError(
                        "安全门拒绝", stage_task_id=sid, reason_code="rejected",
                        blocking_reasons=("rejected",),
                    )
                ownership = kwargs.get("ownership_observer")
                if callable(ownership):
                    ownership(bool(owns))
                if kind in ("startup_failure", "reconnect_failure"):
                    if kind == "reconnect_failure":
                        session = SimpleNamespace(instrument=port)
                        observer = kwargs.get("session_observer")
                        if callable(observer):
                            observer(session)
                    observer = kwargs.get("port_observer")
                    if callable(observer):
                        observer(port)
                    error = RuntimeError("模拟启动/重连失败")
                    error.unreleased_port = port
                    error.cleanup_record = cleanup or self._failed_cleanup()
                    raise error
                session = SimpleNamespace(instrument=port)
                for name, value in (
                    ("session_observer", session),
                    ("port_observer", port),
                    ("attempt_observer", 1),
                ):
                    observer = kwargs.get(name)
                    if callable(observer):
                        observer(value)
                record = cleanup or self._ok_cleanup()
                if kind == "stopped":
                    error = MeasurementCancelled(CancellationMode.STOP, "用户停止")
                    error.stop_report = self._report(sid, 1, record)
                    error.cleanup_record = record
                    raise error
                if kind == "failed":
                    error = RuntimeError("模拟续测失败")
                    error.stop_report = self._report(sid, 1, record)
                    error.cleanup_record = record
                    raise error
                completed = kind == "completed"
                waiting = kind == "waiting"
                return SimpleNamespace(
                    action="continue",
                    stage_task_id=sid,
                    attempt_id=1,
                    measurement_result=SimpleNamespace(
                        status="completed" if completed else "waiting"
                    ),
                    measurement_completed=completed,
                    delivery_status="DELIVERED" if completed else None,
                    attempt_close_kind=None if completed else "normal_exit",
                    attempt_end_confirmed=True,
                    cleanup_record=record,
                    cleanup_error=None,
                    owns_measurement_port=bool(owns),
                )

        return Gate(), state

    def _run_once(self, kind, *, owns=True, cleanup=None, slot_raises=False):
        from presentation.qt.workers import ResumeCableLossWorker

        run_id = "20261231T000000Z_abc12345"
        sid = f"{run_id}:cable_loss"
        gate, _state = self._gate(kind, sid, owns=owns, cleanup=cleanup)
        created = []
        errors = []

        def factory(*, gate, request, stage_task_id=None, mode=None):
            worker = ResumeCableLossWorker(
                gate=gate, request=request, stage_task_id=stage_task_id, mode=mode
            )
            created.append(worker)
            return worker

        controller = MeasurementController(
            {}, lambda: "config.json", resume_worker_factory=factory
        )
        events = {
            "resume": [],
            "settlements": [],
            "stopped": [],
            "error": [],
            "finished": [],
            "thread_finished": [],
            "identity": [],
        }
        controller.signals.resume_finished.connect(
            lambda payload: events["resume"].append(payload)
        )
        controller.signals.terminal_settled.connect(
            lambda settlement: events["settlements"].append(settlement)
        )
        controller.signals.stopped.connect(lambda reason: events["stopped"].append(reason))
        controller.signals.error.connect(lambda text: events["error"].append(text))
        controller.signals.finished.connect(lambda: events["finished"].append(True))
        controller.signals.thread_finished.connect(
            lambda: events["thread_finished"].append(
                (controller.current_worker, controller.is_busy)
            )
        )
        if slot_raises:
            def _boom(*_args):
                raise RuntimeError("注入接收槽异常")

            controller.signals.error.connect(_boom)
        request = SimpleNamespace(stage_task_id=sid)
        started = controller.start_resume_cable_loss(
            gate=gate, request=request, stage_task_id=sid, mode="mock"
        )
        try:
            if started:
                self.assertTrue(pump_until(lambda: not controller.is_busy, timeout_ms=5000))
                self.app.processEvents()
        finally:
            # 若是失败路径确保真实线程与会话清理；正常路径已在 pump_until 退出后清理。
            if controller.current_worker is not None:
                controller.shutdown(3000)
            self.app.processEvents()
            flush_deferred_deletes()
        return controller, events, created, started

    def test_real_qthread_resume_completed_waiting_stopped_failed_rejected_once_and_restartable(self):
        for kind in ("completed", "waiting", "stopped", "failed", "rejected"):
            with self.subTest(kind=kind):
                controller, events, created, started = self._run_once(kind)
                self.assertTrue(started)
                self.assertEqual(len(created), 1)
                self.assertIsNone(controller.current_worker)
                self.assertFalse(controller.is_busy)
                self.assertEqual(len(events["resume"]), 1)
                self.assertEqual(events["resume"][0]["kind"], kind)
                self.assertEqual(len(events["thread_finished"]), 1)
                self.assertEqual(events["thread_finished"][0], (None, False))
                if kind in ("completed", "waiting", "stopped", "failed"):
                    self.assertEqual(len(events["settlements"]), 1)
                    settlement = events["settlements"][0]
                    self.assertIsNotNone(settlement.launch)
                    self.assertEqual(settlement.launch.stage_task_id, f"{settlement.launch.run_id}:cable_loss")
                    if settlement.fact is not None:
                        self.assertEqual(settlement.fact.gaps(), ())
                    self.assertIsNotNone(settlement.fact)
                else:
                    self.assertEqual(events["settlements"], [], "纯安全门拒绝不触发端口终态结算")
                if kind == "completed":
                    self.assertIs(controller.state.status, MeasurementStatus.COMPLETED)
                    self.assertEqual(len(events["finished"]), 1)
                    self.assertEqual(events["error"], [])
                    self.assertEqual(events["stopped"], [])
                elif kind == "waiting":
                    self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
                    self.assertTrue(controller.state.view_state.stop_reason)
                elif kind == "stopped":
                    self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
                    self.assertEqual(len(events["stopped"]), 1)
                    self.assertEqual(events["error"], [])
                elif kind == "failed":
                    self.assertIs(controller.state.status, MeasurementStatus.FAILED)
                    self.assertEqual(len(events["error"]), 1)
                    self.assertEqual(events["stopped"], [])
                else:
                    self.assertIs(controller.state.status, MeasurementStatus.FAILED)
                    self.assertEqual(events["stopped"], [])
                # worker 可重启：同一 controller 仍能用原工厂创建并运行第二个真实 worker。
                restart_kind = "completed" if kind != "completed" else "rejected"
                second_gate, _ = self._gate(
                    restart_kind, "20261231T000001Z_restart:cable_loss"
                )
                started_again = controller.start_resume_cable_loss(
                    gate=second_gate,
                    request=SimpleNamespace(
                        stage_task_id="20261231T000001Z_restart:cable_loss"
                    ),
                    stage_task_id="20261231T000001Z_restart:cable_loss",
                    mode="mock",
                )
                self.assertTrue(started_again)
                self.assertTrue(pump_until(lambda: not controller.is_busy, timeout_ms=5000))
                self.app.processEvents()
                flush_deferred_deletes()
                self.assertEqual(len(created), 2, "同一 controller 必须能重启第二个真实 worker")
                self.assertEqual(len(events["resume"]), 2)
                self.assertIsNone(controller.current_worker)
                self.assertFalse(controller.is_busy)

    def test_real_qthread_failed_slot_exception_still_emits_once_and_cleans_worker(self):
        controller, events, created, started = self._run_once("failed", slot_raises=True)
        self.assertTrue(started)
        self.assertEqual(len(created), 1)
        self.assertEqual(len(events["resume"]), 1)
        self.assertEqual(len(events["settlements"]), 1)
        self.assertEqual(len(events["thread_finished"]), 1)
        self.assertIsNone(controller.current_worker)
        self.assertFalse(controller.is_busy)

    def test_controller_illegal_transition_guard_is_idempotent_and_safe(self):
        from presentation.qt.measurement_state import MeasurementViewState

        controller = MeasurementController({}, lambda: "config.json")
        # IDLE -> FAILED 在生命周期中非法；防御降级必须得到合法终态而不抛异常。
        idle_view = MeasurementViewState(MeasurementKind.CABLE_LOSS)
        self.assertTrue(
            controller._apply_resume_terminal_state(
                idle_view, MeasurementStatus.FAILED, error_text="失败"
            )
        )
        self.assertIs(controller.state.status, MeasurementStatus.FAILED)
        self.assertEqual(controller.state.view_state.error_text, "失败")
        # 已经是终态时幂等 no-op。
        self.assertFalse(
            controller._apply_resume_terminal_state(
                controller.state.view_state, MeasurementStatus.FAILED, error_text="再次"
            )
        )
        self.assertEqual(controller.state.view_state.error_text, "失败")

    def test_explicit_ownership_rejects_borrowed_port_and_adopts_owned_cleanup_failure(self):
        from presentation.qt.workers import ResumeCableLossWorker

        run_id = "20261231T000003Z_owned"
        sid = f"{run_id}:cable_loss"
        for owns in (False, True):
            for kind in (
                "startup_failure", "reconnect_failure", "failed",
                "completed", "waiting",
            ):
                with self.subTest(owns=owns, kind=kind):
                    gate, state = self._gate(
                        kind, sid, owns=owns, cleanup=self._failed_cleanup()
                    )
                    worker = ResumeCableLossWorker(
                        gate=gate,
                        request=SimpleNamespace(stage_task_id=sid),
                        stage_task_id=sid,
                        mode="mock",
                    )
                    worker.run()
                    try:
                        self.assertIs(worker.owns_measurement_port, owns)
                        if owns:
                            self.assertIs(worker.unreleased_port, state["port"])
                        else:
                            self.assertIsNone(
                                worker.unreleased_port,
                                "借入/注入会话端口不得进入未决清理",
                            )
                    finally:
                        worker.deleteLater()
        flush_deferred_deletes()

    def test_unknown_port_ownership_without_use_case_fails_closed_and_never_adopts(self):
        from presentation.qt.workers import ResumeCableLossWorker

        port = SimpleNamespace(name="unknown-port")
        failed = self._failed_cleanup()
        sid = "20261231T000004Z_unknown:cable_loss"

        class GateWithoutOwnership:
            def explicit_continue(self, request, **kwargs):
                observer = kwargs.get("port_observer")
                if callable(observer):
                    observer(port)
                # 故意不调用 ownership_observer，也不提供 use_case（use_case_observer）。
                error = RuntimeError("启动失败且所有权来源未知")
                error.unreleased_port = port
                error.cleanup_record = failed
                raise error

        worker = ResumeCableLossWorker(
            gate=GateWithoutOwnership(),
            request=SimpleNamespace(stage_task_id=sid),
            stage_task_id=sid,
            mode="mock",
        )
        try:
            worker.run()
            self.assertIsNone(worker._use_case)
            self.assertFalse(worker._port_ownership_known)
            self.assertFalse(worker.owns_measurement_port)
            self.assertFalse(worker._resolves_owns_port())
            self.assertIsNone(
                worker.unreleased_port,
                "use_case 缺失且无显式所有权来源时不得默认按拥有端口收管",
            )
            payload = worker._resume_payload
            self.assertEqual(payload["kind"], "rejected")
            self.assertFalse(payload["enteredLifecycle"])
        finally:
            worker.deleteLater()
        flush_deferred_deletes()

        class GateWithoutOwnershipOutcome:
            def explicit_continue(self, request, **kwargs):
                session = SimpleNamespace(instrument=port)
                for name, value in (
                    ("session_observer", session),
                    ("port_observer", port),
                    ("attempt_observer", 1),
                ):
                    observer = kwargs.get(name)
                    if callable(observer):
                        observer(value)
                return SimpleNamespace(
                    action="continue",
                    stage_task_id=sid,
                    attempt_id=1,
                    measurement_result=SimpleNamespace(status="completed"),
                    measurement_completed=True,
                    delivery_status="DELIVERED",
                    attempt_close_kind=None,
                    attempt_end_confirmed=True,
                    cleanup_record=failed,
                    cleanup_error=None,
                    # 缺少 owns_measurement_port：未知所有权必须按借入处理。
                )

        worker2 = ResumeCableLossWorker(
            gate=GateWithoutOwnershipOutcome(),
            request=SimpleNamespace(stage_task_id=sid),
            stage_task_id=sid,
            mode="mock",
        )
        try:
            worker2.run()
            self.assertFalse(worker2._port_ownership_known)
            self.assertFalse(worker2._resolves_owns_port())
            self.assertIsNone(worker2.unreleased_port)
        finally:
            worker2.deleteLater()
        flush_deferred_deletes()


if __name__ == "__main__":
    unittest.main()
