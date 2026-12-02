"""离屏验证主功放恢复进度事件和普通停止，测量用例使用线程内替身。"""

import os
import unittest
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtWidgets import QApplication, QWidget

from app.cancellation import CancellationMode, MeasurementCancelled
from app.events import RecoveryProgressEvent
from app.gui_runtime import _CallbackEventSink
from infrastructure.filesystem.paths import PathService
from presentation.qt.amplifier_page import AmplifierPage
from presentation.qt.measurement_controller import MeasurementController
from presentation.qt.measurement_controller_contract import MeasurementCommand
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus
from presentation.qt.quick.configuration_window import build_configuration_window
from presentation.qt.workers import AmplifierWorker
from tests.contract_doubles import contract_run
from tests.support.qt_cleanup import destroy_widgets, flush_deferred_deletes
from tests.support.quick_controls import click_quick_control, quick_control
from tests.support.quick_stage_rail import wait_for_quick


class _RecoveryService:
    def __init__(self, callbacks):
        self.sink = _CallbackEventSink(callbacks)
        self.events = Queue()

    def measure_all_frequencies(self):
        while True:
            event = self.events.get(timeout=10)
            if event is None:
                raise MeasurementCancelled(CancellationMode.STOP, "用户停止")
            self.sink.publish(event)

    def stop_measurement(self):
        self.events.put(None)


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

    def _exercise_recovery(self, controller, owner, parent):
        controller.signals.error.connect(self.errors.append)
        controller.signals.recovery_progress.connect(self.received.append)
        self.addCleanup(controller.shutdown)
        self.assertTrue(controller.start_amplifier(MeasurementCommand("config.json", self.run)))
        worker = controller.current_worker
        events = self.services.get(timeout=5).events
        recovery = owner._recovery

        def publish(phase, *, run_id=self.run.run_id, done=0, total=0, device_kind="power_supply"):
            event = RecoveryProgressEvent(run_id, phase=phase, device_kind=device_kind,
                                          supply_id="PS1" if device_kind == "power_supply" else "",
                                          message=phase, done=done, total=total)
            events.put(event)
            return event

        publish("reconnecting", run_id="expired-run")
        reconnecting = publish("reconnecting")
        self.assertTrue(wait_for_quick(lambda: recovery._window is not None))
        window = recovery._window
        self.assertTrue(window.isVisible())
        self.assertIs(window.transientParent(), parent)
        self.assertEqual(self.received, [reconnecting])
        self.assertTrue(quick_control(window, "recoveryProgress").property("indeterminate"))

        publish("reconnecting", device_kind="spectrum_analyzer")
        self.assertTrue(wait_for_quick(lambda: recovery.phaseText == "正在重新连接频谱仪"))
        self.assertEqual(recovery.supply, "")

        publish("scanning", done=3, total=5)
        self.assertTrue(wait_for_quick(lambda: recovery.done == 3))
        self.assertIs(recovery._window, window)
        progress = quick_control(window, "recoveryProgress")
        self.assertEqual(progress.property("value"), 3)
        self.assertEqual(progress.property("to"), 5)

        publish("verifying", done=1, total=2)
        self.assertTrue(wait_for_quick(lambda: recovery.message == "verifying"))
        self.assertIs(recovery._window, window)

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
        self._exercise_recovery(controller, page, host.windowHandle())

    def test_quick_amplifier_session(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        engine, window, wizard = build_configuration_window(
            paths=PathService(Path(temporary.name)), scanner_factory=lambda: None,
        )

        def cleanup():
            wizard.workspace.release_sessions()
            engine.deleteLater()
            flush_deferred_deletes()

        self.addCleanup(cleanup)
        window.show()
        controller = wizard.workspace.controller
        controller._config_path_provider = lambda: "config.json"
        controller._worker_factories[MeasurementKind.AMPLIFIER] = self._worker
        self._exercise_recovery(controller, wizard.workspace.amplifier_page, window)
