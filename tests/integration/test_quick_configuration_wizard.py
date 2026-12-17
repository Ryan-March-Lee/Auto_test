"""Drive the opt-in full Quick wizard through its embedded Qt Quick controls."""

import copy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QPoint, QPointF, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox
from shiboken6 import isValid

from infrastructure.filesystem.paths import PathService
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.config_projection import ConfigBackfillError
from presentation.qt.main_window import MainWindow, build_application
from presentation.qt.quick.host import QuickHost
from presentation.qt.workers import InstrumentWorker
from tests.integration.device_discovery.support import two_supply_factory
from tests.support.gui_contract_doubles import (
    ConnectedPort as _ConnectedPort,
    RecordingConnectionWorker as _RecordingConnectionWorker,
    fully_valid_gui_config as _fully_valid_gui_config,
)
from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import click_quick_control, quick_control


class QuickWizardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = build_application([])

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        paths = PathService(Path(temporary.name))
        paths.config_file.write_text(json.dumps(_fully_valid_gui_config()), encoding="utf-8")
        self.window = MainWindow(paths=paths, quick_configuration_wizard=True)
        self.window._confirm_exit = lambda: True
        for method in ("warning", "critical", "information"):
            patcher = patch.object(QMessageBox, method)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.destroy_window)
        self.window.show()
        self.app.processEvents()

    def destroy_window(self):
        window = self.window
        destroy_widgets(window)
        self.assertFalse(
            isValid(window),
            "Quick 配置主窗口关闭后 C++ 对象仍有效；close() 不能作为销毁证明",
        )

    def host(self, page):
        host = page.findChild(QuickHost)
        self.assertEqual(host.status(), QuickHost.Status.Ready, host.errors())
        return host

    def type_field(self, host, name, text):
        field = quick_control(host, name)
        host.setFocus()
        field.forceActiveFocus()
        QTest.keyClick(host, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        if text:
            QTest.keyClicks(host, text)
        else:
            QTest.keyClick(host, Qt.Key.Key_Backspace)
        self.assertEqual(field.property("text"), text)

    def drag_card(self, host, card, end):
        start = card.mapToScene(QPointF(card.width() / 2, card.height() / 2)).toPoint()
        QTest.mousePress(host, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(host, (start + end) / 2)
        QTest.mouseMove(host, end)
        QTest.mouseRelease(host, Qt.MouseButton.LeftButton, pos=end)
        self.app.processEvents()

    def test_discovery_binding_rack_slots_and_navigation(self):
        window = self.window
        click_quick_control(self.host(window.welcome_page), "welcomeWithoutDriver")
        self.app.processEvents()
        page = window.connection_page
        self.assertIs(window.view_stack.currentWidget(), page)
        discovery = page.discovery
        discovery.scanner_factory = two_supply_factory
        discovery_host = self.host(page)
        click_quick_control(discovery_host, "discoveryScan")
        self.assertIsNotNone(discovery.worker)
        self.assertTrue(discovery.worker.wait(5000))
        self.app.processEvents()
        self.assertIn(discovery.phase().value, ("dealing", "interactive"))
        self.assertEqual(page._quick_view.rowCount(), 2)
        # QML 发牌覆盖层还在翻牌时动作行是藏起来的（与 Widgets 的 DEALING 一致）。
        deal = quick_control(discovery_host, "discoveryDeal")
        for _ in range(100):
            if not deal.property("running"):
                break
            QTest.qWait(20)
            self.app.processEvents()
        self.assertFalse(deal.property("running"))
        click_quick_control(discovery_host, "discoverySelectAll")
        click_quick_control(discovery_host, "discoveryApply")
        self.app.processEvents()
        rack = self.host(window.rack_page)
        # 卡片飞入的 700ms 内电源卡不可拖动（与 Widgets 的过渡门禁一致）。
        deadline = __import__("time").monotonic() + 5
        while True:
            root = quick_control(rack, "rackOverviewRoot")
            if not root.property("introRunning") and root.property("showTiles"):
                break
            self.assertLess(__import__("time").monotonic(), deadline,
                            "排布页入场动画一直未结束")
            QTest.qWait(20)
            self.app.processEvents()
        source = quick_control(rack, "tray_DP8B1519")
        target = quick_control(rack, "rackSlot4")
        source_position = source.mapToScene(QPointF()).toPoint()
        self.drag_card(rack, source, QPoint(2, 2))
        self.assertEqual(source.mapToScene(QPointF()).toPoint(), source_position)
        self.assertEqual(window.rack_page.slot_assignments(), {})
        end = target.mapToScene(QPointF(target.width() / 2, target.height() / 2)).toPoint()
        start = source.mapToScene(QPointF(source.width() / 2, source.height() / 2)).toPoint()
        QTest.mousePress(rack, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(rack, (start + end) / 2)
        QTest.mouseMove(rack, end)
        rack.hide()
        QTest.mouseRelease(rack, Qt.MouseButton.LeftButton, pos=end)
        rack.show()
        self.app.processEvents()
        self.assertEqual(window.rack_page.slot_assignments(), {})
        source = quick_control(rack, "tray_DP8B1519")
        self.assertEqual(source.mapToScene(QPointF()).toPoint(), source_position)
        self.drag_card(rack, source, end)
        placed = quick_control(rack, "slot_DP8B1519")
        self.drag_card(rack, placed, end + QPoint(15, 0))
        self.assertEqual(window.rack_page.slot_assignments(), {"DP8B1519": 4})
        click_quick_control(rack, "tray_DP8B0885")
        click_quick_control(rack, "rackSlot6")
        self.app.processEvents()
        self.assertEqual(window.rack_page.slot_assignments(), {"DP8B1519": 4, "DP8B0885": 6})
        click_quick_control(rack, "rackNext")
        self.app.processEvents()
        # The rack page fades its chrome for 260 ms before handing over to the power page.
        for _ in range(150):
            if window.view_stack.currentWidget() is window.power_page:
                break
            QTest.qWait(20)
            self.app.processEvents()
        self.assertIs(window.view_stack.currentWidget(), window.power_page)
        self.assertEqual(window.power_page.rack_slots(), window.rack_page.slot_assignments())
        self.assertFalse(window.test_config_page.test_mode_enabled)
        click_quick_control(self.host(window.power_page), "powerNext")
        self.app.processEvents()
        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)

    def test_leaving_a_cancelled_scan_resets_the_next_mode(self):
        window = self.window
        welcome = self.host(window.welcome_page)
        click_quick_control(welcome, "welcomeWithDriver")
        self.app.processEvents()
        page = window.connection_page
        discovery = self.host(page)

        scanner_started = threading.Event()
        release_scan = threading.Event()

        def delayed_factory(mode):
            scanner = two_supply_factory(mode)
            scanner_started.set()
            release_scan.wait(3)
            return scanner

        page.discovery.scanner_factory = delayed_factory
        click_quick_control(discovery, "discoveryScan")
        worker = page.discovery.worker
        self.assertTrue(scanner_started.wait(2))
        try:
            click_quick_control(discovery, "discoveryScan")
            self.assertTrue(worker.cancel_event.is_set())
            window._return_to_welcome()
            self.app.processEvents()
            click_quick_control(welcome, "welcomeWithoutDriver")
        finally:
            release_scan.set()
            self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        self.assertFalse(window.test_config_page.driver_mode_requested())
        self.assertEqual(page._quick_view.rowCount(), 0)
        self.assertTrue(page._quick_view.state["ready"])
        self.assertIs(window.view_stack.currentWidget(), page)

    def test_minimizing_does_not_cancel_a_scan(self):
        window = self.window
        click_quick_control(self.host(window.welcome_page), "welcomeWithoutDriver")
        self.app.processEvents()
        page = window.connection_page
        release = threading.Event()

        def delayed_factory(mode):
            release.wait(5)
            return two_supply_factory(mode)

        page.discovery.scanner_factory = delayed_factory
        click_quick_control(self.host(page), "discoveryScan")
        worker = page.discovery.worker
        self.assertIsNotNone(worker)
        try:
            window.showMinimized()
            self.app.processEvents()
            self.assertFalse(worker.cancel_event.is_set())
            self.assertTrue(page._quick_view.state["scanning"])
        finally:
            release.set()
            self.assertTrue(worker.wait(5000))
            window.showNormal()
            self.app.processEvents()
        self.assertIn(page.discovery.phase().value, ("dealing", "interactive"))
        self.assertEqual(page._quick_view.rowCount(), 2)

    def test_partial_field_edits_survive_failed_two_page_backfill(self):
        window = self.window
        window._open_workspace_configuration()
        self.app.processEvents()
        page = window.test_config_page
        form = self.host(page)
        self.type_field(form, "freq_startInput", "")
        self.type_field(form, "scan_0_stop_powerInput", "-")
        self.assertTrue(page._quick_form.previews["frequencyWarning"])
        self.assertEqual(page._quick_form.previews["frequency"], "")
        self.assertEqual(page._quick_form.previews["scanWarning"], [True])
        self.assertNotIn("目标点", page._quick_form.previews["scan"][0])
        self.assertFalse(page.validate())
        self.assertTrue(window.configuration_editor.is_dirty())
        self.assertTrue(window.configuration_editor.view_model.dirty)
        fields_before = page._quick_form.fields
        previews_before = page._quick_form.previews
        error_before = page._quick_form.state["error"]

        original = window.power_page.apply_config
        replacement = copy.deepcopy(window.config)
        replacement["test_frequencies"] = [19.0]

        def fail_once(document):
            original(document)
            if document is replacement:
                raise ConfigBackfillError("power projection failed")

        with patch.object(window.power_page, "apply_config", side_effect=fail_once):
            with self.assertRaises(ConfigBackfillError):
                window.configuration_editor.apply_config(replacement)
        self.assertEqual(page._quick_form.fields, fields_before)
        self.assertEqual(page._quick_form.previews, previews_before)
        self.assertEqual(page._quick_form.state["error"], error_before)
        self.assertTrue(window.configuration_editor.is_dirty())
        self.assertTrue(window.configuration_editor.view_model.dirty)
        window.configuration_editor.apply_config(replacement)
        self.assertEqual(quick_control(form, "freq_startInput").property("text"), "19")
        self.assertFalse(window.configuration_editor.is_dirty())

    def test_power_channel_plan_and_drain_share_the_configuration_draft(self):
        window = self.window
        page = window.power_page
        window.view_stack.setCurrentWidget(page)
        self.app.processEvents()
        form = self.host(page)
        supply = "DP8B1519"
        binding = page._quick_form
        binding.role(supply, "CH1", "dut")
        self.type_field(form, f"{supply}_CH1_voltageInput", "12.5")
        self.type_field(form, f"{supply}_CH1_currentInput", "1.2")
        self.type_field(form, f"{supply}_CH1_power_on_delayInput", "0.5")
        click_quick_control(form, f"{supply}_CH1_calibration")
        self.assertFalse(binding.input_errors())
        document = window.coordinator.build_configuration_from_ui()
        channel = document["instruments"]["power_supplies"][supply]["channels"]["CH1"]
        self.assertEqual(channel["voltage"]["value"], 12.5)
        self.assertEqual(channel["current"]["value"], 1.2)
        self.assertEqual(channel["power_on_delay_s"], 0.5)
        self.assertEqual(document["dut_config"]["drain_channel"], [
            {"supply_id": supply, "channel": "CH1"},
            {"supply_id": supply, "channel": "CH2"},
        ])
        self.assertTrue(window.configuration_editor.view_model.state.dirty)

    def test_power_card_reel_wraps_upward_and_calibration_uses_oriented_progress(self):
        window = self.window
        page = window.power_page
        window.view_stack.setCurrentWidget(page)
        self.app.processEvents()
        host = self.host(page)
        supply = "DP8B1519"
        page._quick_form.role(supply, "CH1", "off")
        self.app.processEvents()
        name = f"{supply}_CH1_role"

        def role_position():
            return quick_control(host, name).property("reelPosition")

        self.assertEqual(quick_control(host, name).property("reelMode"), "off")
        click_quick_control(host, name)
        self.app.processEvents()
        QTest.qWait(100)
        self.assertGreater(role_position(), 0)
        self.assertLess(role_position(), 1)
        QTest.qWait(700)
        self.assertEqual(quick_control(host, name).property("reelMode"), "dut")
        self.assertAlmostEqual(role_position(), 1, places=3)

        click_quick_control(host, name)
        self.app.processEvents()
        QTest.qWait(100)
        # DUT → OFF 继续向上滚到下一圈（位置 1 → 2），而不是从 1 倒回到 0。
        self.assertGreater(role_position(), 1)
        QTest.qWait(700)
        self.assertEqual(quick_control(host, name).property("reelMode"), "off")
        self.assertAlmostEqual(role_position(), 0, places=3)

        page._quick_form.role(supply, "CH1", "dut")
        QTest.qWait(800)
        calibration = f"{supply}_CH1_calibration"
        self.assertEqual(quick_control(host, calibration).property("calibrationValue"), 0)
        click_quick_control(host, calibration)
        self.app.processEvents()
        QTest.qWait(100)
        progress = quick_control(host, calibration).property("calibrationValue")
        self.assertGreater(progress, 0)
        self.assertLess(progress, 1)
        QTest.qWait(300)
        self.assertEqual(quick_control(host, calibration).property("calibrationValue"), 1)

    def test_invalid_power_input_blocks_snapshot_save_without_requiring_a_complete_plan(self):
        window = self.window
        coordinator = window.coordinator
        page = window.power_page
        window.view_stack.setCurrentWidget(page)
        self.app.processEvents()
        host = self.host(page)
        source = coordinator.paths.config_file
        original_config = copy.deepcopy(coordinator.config)
        original_bytes = source.read_bytes()
        original_snapshots = tuple(coordinator.configuration_snapshots.list())
        supply = "DP8B1519"
        for field in ("voltage", "current", "power_on_delay"):
            with self.subTest(field=field):
                name = f"{supply}_CH2_{field}Input"
                original_text = quick_control(host, name).property("text")
                self.type_field(host, name, "-")
                self.assertTrue(window.configuration_editor.view_model.dirty)
                outcome = coordinator.save_named_configuration("Incomplete numbers")
                self.assertFalse(outcome.configuration_saved)
                self.assertEqual(coordinator.config, original_config)
                self.assertEqual(source.read_bytes(), original_bytes)
                self.assertEqual(tuple(coordinator.configuration_snapshots.list()), original_snapshots)
                self.type_field(host, name, original_text)
        page._quick_form.role(supply, "CH2", "off")
        self.assertFalse(page.validate())
        outcome = coordinator.save_named_configuration("Incomplete plan")
        self.assertTrue(outcome.configuration_saved, outcome.error)
        self.assertIsNotNone(outcome.snapshot)

    def test_unbound_supply_leaves_the_card_wall_but_stays_in_the_plan_in_qml(self):
        """设备选择整批替换后，失去绑定的电源卡片离开页面，计划引用留在文档里。

        ``6b7213ab`` 把本次绑定定为电源集合的权威来源：未重新选择的电源连同卡片一起
        从页面上移除，所以它的滚筒不再可切换。这并不等于静默把它从计划里删掉——旧路由
        仍按原顺序保留，由正式校验报告“引用了不存在的电源”；仍被绑定的电源保留自己的
        顺序与通道间隔。
        """
        window = self.window
        page = window.power_page
        document = copy.deepcopy(window.config)
        second = "DP8B0885"
        supplies = document["instruments"]["power_supplies"]
        supplies[second] = copy.deepcopy(supplies["DP8B1519"])
        supplies[second].update(label=second, address="sim::ps2", full_code="DP8B174400885",
                                device_key="rigol technologies:dp8b174400885")
        supplies[second]["channels"]["CH1"]["power_on_delay_s"] = 3.5
        bindings = document["device_bindings"]["power_supplies"]
        bindings[second] = {"device_key": supplies[second]["device_key"],
                            "full_code": supplies[second]["full_code"],
                            "visa_address": "sim::ps2", "source": "scan"}
        plan = document["power_supply_assignment"]["dut_amplifier"]["power_plan"]
        plan["power_sequence"].append({"supply_id": second, "channel": "CH1"})
        document["dut_config"]["drain_channel"] = [document["dut_config"]["drain_channel"],
                                                   {"supply_id": second, "channel": "CH1"}]
        window.configuration_editor.apply_config(document)
        window.view_stack.setCurrentWidget(page)
        bindings.pop("DP8B1519")
        page.apply_device_bindings(document["device_bindings"])
        self.app.processEvents()
        host = self.host(page)
        # 失去绑定的电源不再有卡片：它的滚筒既不存在也不可切换，页面只留重新选择的电源。
        self.assertEqual([cell.supply_id for cell in page.card_wall.cards()], [second])
        self.assertEqual(page._quick_form.supplies, [second])
        remaining = page._quick_form.devices[second]["channels"]["CH1"]
        self.assertEqual(remaining["order"], 2, "仍被绑定的通道保住自己的上电位次")
        self.assertEqual(remaining["power_on_delay"], "3.5")
        # 失去绑定的引用不静默消失：计划按原顺序保留，由正式校验报告。
        self.assertEqual(
            page.dut_power_plan_editor.checked_routes(),
            (("DP8B1519", "CH1"), ("DP8B1519", "CH2"), (second, "CH1")),
            "整批替换不能改写已有上电顺序",
        )
        self.assertIn(("DP8B1519", "CH2"), page.dut_power_plan_editor.routes())
        self.assertEqual(page.read_drain_channels(), [{"supply_id": second, "channel": "CH1"}])
        failures = []
        page.validation_failed.connect(failures.append)
        self.assertFalse(page.validate())
        self.assertIn("上电顺序引用了不存在的电源", "；".join(failures))
        self.assertIsNone(
            page.card_wall.supply_card("DP8B1519"),
            "失去绑定的电源已没有卡片，因此也不存在它的滚筒",
        )

    def test_snapshot_name_picker_and_rack_round_trip(self):
        window = self.window
        window._open_workspace_configuration()
        window.power_page.set_rack_slots({"DP8B1519": 4})
        self.app.processEvents()

        def interact(action):
            def interact_with_dialog():
                dialog = self.app.activeModalWidget()
                if dialog is not None:
                    action(dialog.findChild(QuickHost))
            QTimer.singleShot(50, interact_with_dialog)

        def name_snapshot(host):
            field = quick_control(host, "configurationSnapshotNameInput")
            host.setFocus()
            field.forceActiveFocus()
            QTest.keyClicks(host, "Phase Four")
            click_quick_control(host, "snapshotSave")

        with patch.object(QMessageBox, "information"), patch.object(QMessageBox, "warning"):
            interact(name_snapshot)
            click_quick_control(self.host(window.test_config_page), "configurationSave")
            self.assertIsNotNone(window.coordinator.last_configuration_snapshot, window.coordinator.last_save_error)
            self.assertIsNone(window.prepared_run)
            window._return_to_welcome()
            self.app.processEvents()
            welcome = self.host(window.welcome_page)
            interact(lambda host: click_quick_control(host, "snapshotCancel"))
            click_quick_control(welcome, "welcomeLoadSnapshot")
            self.assertIs(window.view_stack.currentWidget(), window.welcome_page)

            def load_snapshot(host):
                click_quick_control(host, "snapshotRow0")
                click_quick_control(host, "snapshotLoad")

            interact(load_snapshot)
            click_quick_control(welcome, "welcomeLoadSnapshot")
        self.assertIs(window.view_stack.currentWidget(), window.workspace_page)
        self.assertEqual(window.rack_page.slot_assignments(), {"DP8B1519": 4})

    def test_cancelled_connection_compensates_then_retry_hands_over(self):
        window = self.window
        window._open_workspace_configuration()
        window.coordinator.begin_configuration()
        self.app.processEvents()
        coordinator = window.coordinator
        coordinator._instrument_worker_factory = _RecordingConnectionWorker
        config = self.host(window.test_config_page)

        click_quick_control(config, "configurationFinalize")
        self.assertIs(coordinator.state, RunFlowState.FINALIZING)
        self.assertIsNone(window.prepared_run)
        worker = coordinator.instrument_worker
        abandoned = worker.run.run_directory
        click_quick_control(config, "configurationCancelConnection")
        self.assertTrue(worker.stopped)
        late_port = _ConnectedPort()
        window.on_instrument_controller_ready(late_port)
        window.on_instrument_connected()
        self.assertEqual(late_port.close_calls, 1)
        self.assertFalse(Path(abandoned).exists())
        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)
        self.assertIs(coordinator.state, RunFlowState.CONFIGURING)

        click_quick_control(config, "configurationFinalize")
        self.assertIs(coordinator.state, RunFlowState.FINALIZING)
        port = _ConnectedPort()
        window.on_instrument_controller_ready(port)
        window.on_instrument_connected()
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertIs(window.tab_widget.currentWidget(), window.cable_loss_page)
        self.assertFalse(window.measurement_controller.state.is_active)

    def test_cancelling_a_queued_result_keeps_run_until_port_cleanup_succeeds(self):
        window = self.window
        coordinator = window.coordinator
        window._open_workspace_configuration()
        coordinator.begin_configuration()
        self.app.processEvents()
        config = self.host(window.test_config_page)
        close_observations = []

        class Port(_ConnectedPort):
            def close_all(self, *, close_rf=False):
                close_observations.append((pending.exists(), close_rf))
                return [RuntimeError("close unconfirmed")] if len(close_observations) == 1 else []

        port = Port()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None
        )
        click_quick_control(config, "configurationFinalize")
        worker = coordinator.instrument_worker
        pending = worker.prepared_run.run_directory
        self.assertTrue(worker.wait(5000))
        self.assertIs(coordinator.state, RunFlowState.FINALIZING)
        click_quick_control(config, "configurationCancelConnection")
        self.app.processEvents()
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertEqual(close_observations, [(True, True)])
        self.assertTrue(coordinator.has_pending_run())
        self.assertTrue(pending.is_dir())
        self.assertFalse(quick_control(config, "configurationFinalize").isVisible())
        click_quick_control(config, "configurationRetryCleanup")
        self.assertEqual(close_observations, [(True, True), (True, True)])
        self.assertFalse(pending.exists())
        self.assertFalse(coordinator.has_pending_run())
        self.assertIs(coordinator.state, RunFlowState.CONFIGURING)
        self.assertIs(window.tab_widget.currentWidget(), window.test_config_page)
        self.assertTrue(quick_control(config, "configurationFinalize").isVisible())

    def test_invalid_driver_text_is_marked_in_qml(self):
        window = self.window
        window._enter_test_mode(True)
        window._open_workspace_configuration()
        self.app.processEvents()
        page = window.test_config_page
        host = self.host(page)
        self.type_field(host, "driver_gainInput", "nan")
        self.type_field(host, "driver_max_input_powerInput", "-")
        self.assertTrue(page._quick_form.invalid["driver_gain"])
        self.assertTrue(page._quick_form.invalid["driver_max_input_power"])
        self.assertFalse(page.validate())
        self.assertTrue(window.configuration_editor.view_model.dirty)

    def test_closing_window_reclaims_a_queued_connection_result_once(self):
        window = self.window
        coordinator = window.coordinator
        window._open_workspace_configuration()
        coordinator.begin_configuration()
        self.app.processEvents()
        port = _ConnectedPort()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None
        )
        click_quick_control(self.host(window.test_config_page), "configurationFinalize")
        worker = coordinator.instrument_worker
        pending = worker.prepared_run.run_directory
        self.assertTrue(worker.wait(5000))
        self.assertIs(coordinator.state, RunFlowState.FINALIZING)
        self.assertTrue(window.close())
        self.app.processEvents()
        self.assertEqual(port.close_calls, 1)
        self.assertFalse(pending.exists())
        self.assertIsNone(coordinator.instrument_ctrl)

    def test_scan_rows_keep_order_and_preview_an_invalid_boundary(self):
        window = self.window
        window._open_workspace_configuration()
        self.app.processEvents()
        page = window.test_config_page
        config = self.host(page)
        click_quick_control(config, "addScanPlan")
        self.assertEqual(page._quick_form.scanCount, 2)
        page._quick_form.edit("scan_1_stop_power", "3")
        page._quick_form.edit("scan_1_start_power", "2")
        self.assertTrue(page._quick_form.previews["summaryWarning"])
        self.assertFalse(page.validate())
        page._quick_form.edit("scan_1_start_power", "0")
        self.assertFalse(page._quick_form.previews["summaryWarning"])
        self.assertTrue(page.validate())
        outcome = window.coordinator.save_named_configuration("Two scan segments")
        self.assertTrue(outcome.configuration_saved)
        self.assertIsNotNone(outcome.snapshot, outcome.error)
        self.assertTrue(window.coordinator.load_named_configuration(outcome.snapshot.configuration_path))
        self.assertEqual(page._quick_form.scanCount, 2)
        self.assertEqual([row.values() for row in page.power_scan_plan_rows], [(-10, 1, 0), (0, 1, 3)])
