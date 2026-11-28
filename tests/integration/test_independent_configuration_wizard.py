"""The independent configuration wizard, without a Widgets host or equipment."""

import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest

from infrastructure.filesystem.paths import PathService
from presentation.qt.application_coordinator import RunFlowState
from presentation.qt.config_projection import ConfigBackfillError
from presentation.qt.quick.configuration_window import build_configuration_window
from presentation.qt.workers import InstrumentWorker
from tests.integration.device_discovery.support import two_supply_factory
from tests.integration.test_gui_two_phase_flow import _fully_valid_gui_config
from tests.integration.test_main_window_flow import _ConnectedPort
from tests.support.quick_controls import click_quick_control, quick_control


class IndependentWizardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QGuiApplication.instance() or QGuiApplication([])

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        paths = PathService(Path(temporary.name))
        shutil.copy2(Path(__file__).resolve().parents[2] / "config.mock.json", paths.project_root)
        paths.config_file.write_text(json.dumps(_fully_valid_gui_config()), encoding="utf-8")
        self.engine, self.window, self.wizard = build_configuration_window(
            paths=paths, scanner_factory=two_supply_factory,
        )
        self.addCleanup(self.destroy_window)
        self.window.show()
        self.app.processEvents()

    def destroy_window(self):
        if self.window.isVisible():
            self.window.close()
            if self.wizard.closeConfirmationOpen:
                self.wizard.confirmClose(True)
            self.app.processEvents()
            self.assertFalse(self.window.isVisible(), self.wizard.message)
        self.engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def click(self, name):
        click_quick_control(self.window, name)
        self.app.processEvents()

    def test_modes_share_one_coordinator_and_publish_session_reset(self):
        coordinator = self.wizard.coordinator
        resets = []
        self.wizard.sessionReset.connect(lambda: resets.append(True))
        self.click("wizardMotion")
        self.assertFalse(self.wizard.motionEnabled)
        self.click("welcomeWithDriver")
        self.assertEqual(self.wizard.page, "discovery")
        self.assertTrue(coordinator.config["driver_mode"]["enabled"])
        self.assertTrue(coordinator.store_realtime_data({"frequency": 2.4}))
        self.click("discoveryWelcome")
        self.assertEqual(self.wizard.page, "welcome")
        self.click("welcomeWithoutDriver")
        self.assertIs(self.wizard.coordinator, coordinator)
        self.assertFalse(coordinator.config["driver_mode"]["enabled"])
        self.assertEqual(coordinator.realtime_buffer.frequencies, [])
        self.assertEqual(len(resets), 3)

    def test_scan_and_apply_stable_device_bindings(self):
        release = threading.Event()

        def delayed_factory(mode):
            release.wait(5)
            return two_supply_factory(mode)

        self.wizard.discovery.scanner_factory = delayed_factory
        self.click("welcomeWithoutDriver")
        self.click("discoveryScan")
        try:
            self.assertTrue(quick_control(self.window, "discoveryWaitDeck").isVisible())
        finally:
            release.set()
            self.assertTrue(self.wizard.discovery.worker.wait(5000))
        self.app.processEvents()
        self.assertEqual(self.wizard.discovery.rowCount(), 2)
        self.click("discoverySelectAll")
        self.click("discoveryApply")
        self.assertEqual(self.wizard.page, "rack")
        bindings = self.wizard.coordinator.config["device_bindings"]["power_supplies"]
        self.assertEqual(set(bindings), {"DP8B1519", "DP8B0885"})
        self.assertEqual(bindings["DP8B1519"]["device_key"], "rigol technologies:dp8b214901519")

    def test_return_invalidates_queued_scan_results(self):
        release = threading.Event()

        def delayed_factory(mode):
            release.wait(5)
            return two_supply_factory(mode)

        self.wizard.discovery.scanner_factory = delayed_factory
        self.click("welcomeWithDriver")
        self.click("discoveryScan")
        worker = self.wizard.discovery.worker
        try:
            self.click("discoveryScan")
            self.assertTrue(worker.cancel_event.is_set())
            self.click("discoveryWelcome")
            self.click("welcomeWithoutDriver")
        finally:
            release.set()
            self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        self.assertEqual(self.wizard.discovery.rowCount(), 0)
        self.assertTrue(self.wizard.discovery.state["ready"])

    def test_rack_drag_click_and_rebuild(self):
        self.click("welcomeWithoutDriver")
        click_quick_control(self.window, "discoveryScan")
        self.assertTrue(self.wizard.discovery.worker.wait(5000))
        self.app.processEvents()
        self.click("discoverySelectAll")
        self.click("discoveryApply")

        def center(name):
            item = quick_control(self.window, name)
            return item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()

        def drag(end):
            start = center("tray_DP8B1519")
            QTest.mousePress(self.window, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(self.window, (start + end) / 2)
            QTest.mouseMove(self.window, end)
            QTest.mouseRelease(self.window, Qt.MouseButton.LeftButton, pos=end)
            self.app.processEvents()

        drag(QPoint(2, 2))
        self.assertEqual(self.wizard.rack.slots(), {})
        drag(center("rackSlot4"))
        self.click("tray_DP8B0885")
        self.click("rackSlot6")
        self.assertEqual(self.wizard.rack.slots(), {"DP8B1519": 4, "DP8B0885": 6})
        self.click("rackBack")
        self.click("discoveryApply")
        self.assertEqual(self.wizard.rack.slots(), {})

    def test_test_form_keeps_partial_input_and_projects_without_editing(self):
        self.click("welcomeWithDriver")
        form = self.wizard.test
        self.wizard.show_page("test")
        self.app.processEvents()
        self.assertTrue(form.state["driver"])
        self.assertFalse(self.wizard.editor.is_dirty())
        self.click("addScanPlan")
        self.assertEqual(form.scanCount, 2)
        form.edit("scan_1_stop_power", "-")
        form.edit("freq_start", "")
        self.assertTrue(form.invalid["freq_start"])
        self.assertTrue(form.invalid["scan_1_stop_power"])
        self.assertFalse(form.validate())
        self.assertTrue(self.wizard.editor.is_dirty())
        self.wizard.show_page("rack")
        self.wizard.show_page("test")
        self.app.processEvents()
        self.assertEqual(quick_control(self.window, "scan_1_stop_powerInput").property("text"), "-")
        self.wizard.editor.apply_config(self.wizard.coordinator.config)
        self.assertFalse(self.wizard.editor.is_dirty())
        form.set_read_only("冻结配置")
        before = form.fields
        form.edit("freq_start", "19")
        self.assertEqual(form.fields, before)

    def test_power_plan_writeback_and_two_page_rollback(self):
        self.click("welcomeWithoutDriver")
        wizard = self.wizard
        supply = "DP8B1519"
        wizard.show_page("power")
        self.app.processEvents()
        wizard.power.role(supply, "CH1", "dut")
        wizard.power.edit(supply, "CH1", "voltage", "12.5")
        wizard.power.edit(supply, "CH1", "power_on_delay", "0.5")
        wizard.power.order(supply, "CH1", 0)
        wizard.power.toggle(supply, "CH1", "calibration", True)
        document = wizard.coordinator.build_configuration_from_ui()
        channel = document["instruments"]["power_supplies"][supply]["channels"]["CH1"]
        self.assertEqual(channel["voltage"]["value"], 12.5)
        self.assertEqual(channel["power_on_delay_s"], 0.5)
        plan = document["power_supply_assignment"]["dut_amplifier"]["power_plan"]
        self.assertEqual(plan["power_sequence"][0], {"supply_id": supply, "channel": "CH1"})
        self.assertIn({"supply_id": supply, "channel": "CH1"}, wizard.power.read_drain_channels())
        self.click("powerNext")
        self.assertEqual(wizard.page, "test")
        wizard.test.edit("freq_start", "")
        self.click("configurationBack")
        wizard.power.edit(supply, "CH1", "voltage", "-")
        before = (wizard.test.fields, wizard.power.devices)
        project = wizard.power.apply_config

        def fail_after_projection(document):
            project(document)
            raise ConfigBackfillError("power backfill failed")

        with patch.object(wizard.power, "apply_config", side_effect=fail_after_projection):
            with self.assertRaises(ConfigBackfillError):
                wizard.editor.apply_config(wizard.coordinator.config)
        self.assertEqual((wizard.test.fields, wizard.power.devices), before)
        self.assertTrue(wizard.editor.is_dirty())

    def test_rack_card_motion_reverses_and_can_be_disabled(self):
        self.click("welcomeWithoutDriver")
        click_quick_control(self.window, "discoveryScan")
        self.assertTrue(self.wizard.discovery.worker.wait(5000))
        self.app.processEvents()
        self.click("discoverySelectAll")
        self.click("discoveryApply")
        transition = quick_control(self.window, "wizardCardTransition")
        self.assertTrue(transition.property("running"))
        QTest.qWait(100)
        self.assertGreater(transition.property("progress"), 0)
        self.assertLess(transition.property("progress"), 1)
        self.click("rackBack")
        self.assertEqual(self.wizard.page, "discovery")
        self.assertTrue(transition.property("running"))
        self.click("wizardMotion")
        self.assertFalse(transition.property("running"))
        self.click("discoveryApply")
        self.assertEqual(self.wizard.page, "rack")
        self.assertFalse(transition.property("running"))

    def test_snapshot_picker_cancel_then_load_legacy_and_mock(self):
        wizard = self.wizard
        repository = wizard.coordinator.configuration_snapshots
        repository.save("Legacy", _fully_valid_gui_config())
        self.click("welcomeLoadSnapshot")
        self.click("snapshotCancel")
        self.assertEqual(wizard.page, "welcome")
        self.assertFalse(wizard.snapshotPickerOpen)

        def load(template):
            self.click("welcomeLoadSnapshot")
            index = next(i for i, snapshot in enumerate(repository.list()) if snapshot.is_template == template)
            self.click(f"snapshotRow{index}")
            self.click("snapshotLoad")
            self.assertEqual(wizard.page, "test")

        load(False)
        self.assertEqual(wizard.rack.slots(), {"DP8B1519": 0})
        self.assertEqual(wizard.power.rack_slots(), wizard.rack.slots())
        self.assertTrue(wizard.test.state["editable"])
        wizard.returnToWelcome()
        load(True)
        self.assertTrue(wizard.coordinator.is_mock_mode())
        self.assertFalse(wizard.test.state["editable"])
        self.assertTrue(wizard.test.state["simulation"])
        self.assertTrue(wizard.power.state["readOnly"])
        self.assertIsNone(wizard.coordinator.prepared_run)

    def test_named_save_cancel_overwrite_and_partial_success_without_connecting(self):
        self.click("welcomeWithoutDriver")
        wizard = self.wizard
        coordinator = wizard.coordinator
        wizard.show_page("power")
        wizard.power.role("DP8B1519", "CH2", "off")
        self.assertFalse(wizard.power.validate())
        wizard.show_page("test")
        self.app.processEvents()
        self.click("configurationSave")
        self.click("snapshotNameCancel")
        self.assertIsNone(coordinator.last_configuration_snapshot)

        def save(name):
            self.click("configurationSave")
            field = quick_control(self.window, "configurationSnapshotNameInput")
            field.forceActiveFocus()
            for character in name:
                QTest.keyClick(self.window, ord(character.upper()))
            self.click("snapshotSave")

        save("Draft")
        first = coordinator.last_configuration_snapshot
        self.assertIsNotNone(first, coordinator.last_save_error)
        wizard.test.edit("freq_start", "3")
        wizard.test.edit("freq_stop", "3")
        save("Draft")
        second = coordinator.last_configuration_snapshot
        self.assertEqual(first.directory, second.directory)
        self.assertEqual(coordinator.configuration_snapshots.load(second.configuration_path)["test_frequencies"], [3.0])
        wizard.test.edit("freq_start", "4")
        wizard.test.edit("freq_stop", "4")
        with patch.object(coordinator.configuration_snapshots, "save", side_effect=OSError("offline")):
            save("Draft")
        self.assertIn("当前工作配置已保存，但命名配置快照未保存", wizard.message)
        self.assertEqual(json.loads(coordinator.paths.config_file.read_text(encoding="utf-8"))["test_frequencies"], [4.0])
        self.assertFalse(wizard.editor.is_dirty())
        self.assertIsNone(coordinator.instrument_worker)
        self.assertIsNone(coordinator.prepared_run)

    def open_saved_test_configuration(self):
        wizard = self.wizard
        wizard.coordinator.configuration_snapshots.save("Configured", _fully_valid_gui_config())
        self.click("welcomeLoadSnapshot")
        index = next(i for i, entry in enumerate(wizard.snapshots.entries) if entry["name"] == "Configured")
        self.click(f"snapshotRow{index}")
        self.click("snapshotLoad")
        self.assertEqual(wizard.page, "test")
        return wizard.coordinator

    def test_connection_commit_and_failure_compensation(self):
        coordinator = self.open_saved_test_configuration()

        def fail(_run):
            raise RuntimeError("offline connection failure")

        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(run, connect_factory=fail)
        click_quick_control(self.window, "configurationFinalize")
        worker = coordinator.instrument_worker
        self.assertIs(coordinator.state, RunFlowState.FINALIZING)
        self.assertIsNone(coordinator.prepared_run)
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        self.assertFalse(worker.prepared_run.run_directory.exists())
        self.assertEqual(self.wizard.page, "test")
        port = _ConnectedPort()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None,
        )
        click_quick_control(self.window, "configurationFinalize")
        worker = coordinator.instrument_worker
        self.assertEqual(self.wizard.page, "test")
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        self.assertIs(coordinator.prepared_run, worker.prepared_run)
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertEqual(self.wizard.page, "cable_loss")
        self.assertFalse(coordinator.controller.is_busy)
        self.click("cableLossReturn")
        self.assertEqual(self.wizard.page, "test")
        self.assertFalse(quick_control(self.window, "freq_startInput").isEnabled())
        self.assertIn("冻结配置", self.wizard.test.state["readOnly"])
        self.click("configurationBack")
        self.assertFalse(self.wizard.power.state["editable"])
        self.click("powerBack")
        self.assertEqual(self.wizard.page, "welcome")
        self.assertEqual(port.close_calls, 1)

    def test_cancel_queued_connection_and_retry_cleanup(self):
        coordinator = self.open_saved_test_configuration()

        class Port(_ConnectedPort):
            def close_all(self, *, close_rf=False):
                super().close_all(close_rf=close_rf)
                return [RuntimeError("close unconfirmed")] if self.close_calls == 1 else []

        port = Port()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None,
        )
        click_quick_control(self.window, "configurationFinalize")
        worker = coordinator.instrument_worker
        pending = worker.prepared_run.run_directory
        self.assertTrue(worker.wait(5000))
        self.click("configurationCancelConnection")
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertTrue(pending.is_dir())
        self.assertEqual(self.wizard.page, "test")
        self.click("configurationRetryCleanup")
        self.assertEqual(port.close_calls, 2)
        self.assertFalse(pending.exists())
        self.assertIs(coordinator.state, RunFlowState.CONFIGURING)
        self.assertIsNone(coordinator.prepared_run)

    def test_close_during_scan_can_be_cancelled_then_releases_worker(self):
        release = threading.Event()

        def delayed_factory(mode):
            release.wait(5)
            return two_supply_factory(mode)

        self.wizard.discovery.scanner_factory = delayed_factory
        self.click("welcomeWithoutDriver")
        self.click("discoveryScan")
        worker = self.wizard.discovery.worker
        try:
            self.assertFalse(self.window.close())
            self.app.processEvents()
            self.click("cancelWizardClose")
            self.assertTrue(self.window.isVisible())
            self.assertFalse(worker.cancel_event.is_set())
            self.assertFalse(self.wizard.closeConfirmationOpen)
            self.assertFalse(self.window.close())
            self.app.processEvents()
            release.set()
            self.click("confirmWizardClose")
            QTest.qWait(30)
        finally:
            release.set()
        self.assertFalse(self.window.isVisible(), self.wizard.message)
        self.assertIsNone(self.wizard.discovery.worker)
        self.assertEqual(self.wizard.discovery.rowCount(), 0)

    def test_close_reclaims_queued_connection_and_retries_failed_cleanup(self):
        coordinator = self.open_saved_test_configuration()

        class Port(_ConnectedPort):
            def close_all(self, *, close_rf=False):
                super().close_all(close_rf=close_rf)
                return [RuntimeError("close unconfirmed")] if self.close_calls == 1 else []

        port = Port()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None,
        )
        click_quick_control(self.window, "configurationFinalize")
        worker = coordinator.instrument_worker
        pending = worker.prepared_run.run_directory
        self.assertTrue(worker.wait(5000))
        invalidations = []
        self.wizard.wiringInvalidated.connect(lambda: invalidations.append(True))
        self.assertFalse(self.window.close())
        self.assertTrue(self.wizard.closeConfirmationOpen)
        self.wizard.confirmClose(True)
        self.app.processEvents()
        self.assertTrue(self.window.isVisible())
        self.assertEqual(self.wizard.page, "test")
        self.assertEqual(port.close_calls, 1)
        self.assertTrue(pending.is_dir())
        self.assertTrue(coordinator.has_unreleased_ports())

        self.assertFalse(self.window.close())
        self.wizard.confirmClose(True)
        self.app.processEvents()
        self.assertFalse(self.window.isVisible())
        self.assertEqual(port.close_calls, 2)
        self.assertEqual(len(invalidations), 2)
        self.assertFalse(pending.exists())
        self.assertIsNone(coordinator.instrument_ctrl)

    def test_power_card_morph_uses_rack_and_form_rectangles_in_both_directions(self):
        self.open_saved_test_configuration()
        self.click("configurationBack")
        self.click("powerBack")
        transition = quick_control(self.window, "wizardCardTransition")
        self.assertTrue(transition.property("running"))
        self.click("rackNext")
        self.assertEqual(self.wizard.page, "power")
        self.assertTrue(transition.property("running"))
        QTest.qWait(100)
        self.assertGreater(transition.property("progress"), 0)
        self.assertLess(transition.property("progress"), 1)
        self.click("powerBack")
        self.assertEqual(self.wizard.page, "rack")
        self.assertTrue(transition.property("running"))
        self.click("wizardMotion")
        self.assertFalse(transition.property("running"))
        self.click("rackNext")
        self.assertEqual(self.wizard.page, "power")
        self.assertFalse(transition.property("running"))
        self.assertEqual(self.wizard.power.rack_slots(), {"DP8B1519": 0})
