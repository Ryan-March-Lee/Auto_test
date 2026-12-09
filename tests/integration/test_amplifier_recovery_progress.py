"""离屏验证主功放恢复进度事件和普通停止，测量用例使用线程内替身。"""

import os
import unittest
from pathlib import Path
from queue import Empty, Queue
from unittest.mock import patch
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

import shiboken6
from PySide6.QtWidgets import QApplication, QWidget

from application.dto.measurement_events import RecoveryProgressEvent
from app.gui_runtime import _CallbackEventSink
from infrastructure.filesystem.paths import PathService
from presentation.qt.amplifier_page import AmplifierPage
from presentation.qt.measurement_controller import MeasurementController
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus
from presentation.qt.quick.configuration_window import build_configuration_window
from presentation.qt.workers import AmplifierWorker
from tests.contract_doubles import contract_run
from tests.support.qt_cleanup import destroy_qml_window, destroy_widgets, flush_deferred_deletes
from tests.support.quick_controls import click_quick_control, quick_control
from tests.support.quick_stage_rail import wait_for_quick


class _RecoveryService:
    def __init__(self, callbacks):
        self.sink = _CallbackEventSink(callbacks)
        self.cancellation_token = callbacks["cancellation_token"]
        self.events = Queue()

    def measure_all_frequencies(self):
        while True:
            self.cancellation_token.raise_if_cancelled()
            try:
                event = self.events.get(timeout=0.05)
            except Empty:
                continue
            self.sink.publish(event)


class AmplifierRecoveryProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.errors = []
        self.received = []
        self.run = contract_run()
        self.services = Queue()

    def _worker(self, command, *, measurement_port=None):
        def make_service(**callbacks):
            service = _RecoveryService(callbacks)
            self.services.put(service)
            return service

        return AmplifierWorker(prepared_run=command.prepared_run, measurement_factory=make_service)

    def _exercise_recovery(self, controller, owner, parent, close_owner):
        controller.signals.error.connect(self.errors.append)
        controller.signals.recovery_progress.connect(self.received.append)
        self.addCleanup(controller.shutdown)
        self.assertTrue(controller.start_amplifier(MeasurementCommand("config.json", self.run)))
        worker = controller.current_worker
        events = self.services.get(timeout=5).events
        recovery = owner._recovery

        def publish(phase, *, run_id=self.run.run_id, done=0, total=0, device_kind="power_supply", attempt=0):
            event = RecoveryProgressEvent(run_id, phase=phase, device_kind=device_kind,
                                          supply_id="PS1" if device_kind == "power_supply" else "",
                                          message=phase, done=done, total=total, attempt=attempt)
            events.put(event)
            return event

        publish("reconnecting", run_id="expired-run")
        reconnecting = publish("reconnecting")
        self.assertTrue(wait_for_quick(lambda: recovery.window is not None))
        window = recovery.window
        self.assertTrue(window.isVisible())
        self.assertIs(window.transientParent(), parent)
        self.assertEqual(self.received, [reconnecting])
        self.assertTrue(quick_control(window, "recoveryProgress").property("indeterminate"))

        publish("reconnecting", device_kind="spectrum_analyzer", attempt=4)
        self.assertTrue(wait_for_quick(lambda: recovery.phaseText == "正在重新连接频谱仪"))
        self.assertEqual(recovery.supply, "")
        self.assertEqual(recovery.attempt, 4)
        self.assertEqual(quick_control(window, "recoveryAttempt").property("text"), "已尝试重连：4 次")
        self.assertEqual(quick_control(window, "stopRecoveryMeasurement").property("text"), "停止重连")

        publish("scanning", done=3, total=5)
        self.assertTrue(wait_for_quick(lambda: recovery.done == 3))
        self.assertIs(recovery.window, window)
        progress = quick_control(window, "recoveryProgress")
        self.assertEqual(progress.property("value"), 3)
        self.assertEqual(progress.property("to"), 5)

        publish("verifying", done=1, total=2)
        self.assertTrue(wait_for_quick(lambda: recovery.message == "verifying"))
        self.assertIs(recovery.window, window)

        publish("recovered")
        self.assertTrue(wait_for_quick(lambda: not window.isVisible()))
        self.assertTrue(worker.isRunning())
        self.assertIs(controller.state.status, MeasurementStatus.RUNNING)

        publish("failed")
        self.assertTrue(wait_for_quick(window.isVisible))
        self.assertEqual(quick_control(window, "recoveryMessage").property("text"), "failed")
        self.assertEqual(self.errors, [])
        self.assertIs(controller.state.status, MeasurementStatus.RUNNING)

        click_quick_control(window, "stopRecoveryMeasurement")
        self.assertTrue(recovery.stopping)
        self.assertFalse(quick_control(window, "stopRecoveryMeasurement").isEnabled())
        self.assertIs(controller.state.status, MeasurementStatus.STOPPING)
        self.assertTrue(wait_for_quick(lambda: not controller.is_busy))
        self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
        self.assertFalse(window.isVisible())
        self.assertEqual(self.errors, [])

        # 分别经过 Widgets 页面和 Quick 测量会话的公开关闭入口。
        close_owner()
        close_owner()
        self.assertTrue(recovery.closed)
        recovery.receive(reconnecting, controller.state)
        recovery.sync_state(controller.state)
        self.assertIsNone(recovery.window)

    def test_widget_amplifier_page(self):
        controller = MeasurementController({MeasurementKind.AMPLIFIER: self._worker},
                                           lambda: "config.json")
        page = AmplifierPage(
            config_path_provider=lambda: "config.json", run_provider=lambda: self.run,
            driver_mode_provider=lambda: False, connection_dialog_factory=lambda *_: None,
            plot_widget_factory=QWidget,
        )
        host = QWidget()
        page.setParent(host)

        def cleanup():
            page.close()  # 页面生命周期入口，控件由宿主一并销毁。
            destroy_widgets(host)

        self.addCleanup(cleanup)
        page.bind_controller(controller)
        host.show()
        page.show()
        self._exercise_recovery(controller, page, host.windowHandle(), page.close)

    def test_quick_amplifier_session(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: self._worker}, lambda: "config.json"
        )
        engine, window, wizard = build_configuration_window(
            paths=PathService(Path(temporary.name)), scanner_factory=lambda: None,
            controller=controller,
        )

        def cleanup():
            window = wizard.workspace.window
            wizard.workspace.release_sessions()
            if window is not None and not engine.is_destroyed:
                destroy_qml_window(window, engine)
            else:
                engine.destroy()
                flush_deferred_deletes()

        self.addCleanup(cleanup)
        window.show()
        self._exercise_recovery(
            controller, wizard.workspace.amplifier_page, window,
            wizard.workspace.amplifier_page.close,
        )

    def test_quick_close_failure_retry_keeps_recovery_engine_until_success(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        controller = MeasurementController(
            {MeasurementKind.AMPLIFIER: self._worker}, lambda: "config.json"
        )
        self.addCleanup(controller.shutdown)
        engine, window, wizard = build_configuration_window(
            paths=PathService(Path(temporary.name)), scanner_factory=lambda: None,
            controller=controller,
        )
        self.addCleanup(self._destroy_quick_window, window, engine, wizard)
        window.show()
        recovery = wizard.workspace.amplifier_page._recovery
        self.assertTrue(controller.start_amplifier(MeasurementCommand("config.json", self.run)))
        self.services.get(timeout=5)
        running = controller.state
        self.assertEqual(running.status, MeasurementStatus.RUNNING)
        recovery.receive(RecoveryProgressEvent(
            self.run.run_id, phase="reconnecting", device_kind="power_supply", supply_id="PS1",
            message="reconnecting", done=0, total=0,
        ), running)
        recovery_window = recovery.window
        recovery_engine = recovery.engine
        self.assertIsNotNone(recovery_window)

        wizard._close_approved = True
        try:
            with patch.object(wizard, "shutdown", side_effect=[False, True]):
                self.assertFalse(wizard._request_close())
                self.assertFalse(engine.is_destroyed)
                self.assertTrue(shiboken6.isValid(engine))
                self.assertIs(recovery.window, recovery_window)
                self.assertIs(recovery.engine, recovery_engine)
                self.assertIs(wizard.workspace.window, window)
                self.assertTrue(shiboken6.isValid(window))
                self.assertTrue(recovery_window.isVisible())
                self.assertFalse(recovery.closed)
                self.assertTrue(wizard._request_close())
                wizard.workspace.release_sessions()
        finally:
            wizard._close_approved = False

        self.assertTrue(recovery.closed)
        self.assertIsNone(recovery.window)
        self.assertIs(wizard.workspace.window, window)
        self.assertFalse(engine.is_destroyed)
        self.assertTrue(shiboken6.isValid(engine))

    @staticmethod
    def _destroy_quick_window(window, engine, wizard):
        wizard.coordinator.controller.shutdown()
        wizard.workspace.release_sessions()
        if window is not None and not engine.is_destroyed:
            destroy_qml_window(window, engine, close=False)
        else:
            engine.destroy()
            flush_deferred_deletes()
