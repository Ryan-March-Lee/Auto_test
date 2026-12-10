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
            "stopped", "error", "step_pause", "recovery_progress",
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


if __name__ == "__main__":
    unittest.main()
