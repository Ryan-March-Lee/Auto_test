"""The independent configuration wizard, without a Widgets host or equipment."""

import copy
import csv
from hashlib import sha256
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from time import monotonic, sleep
import traceback
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import weakref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QEvent, QMetaObject, QObject, QPoint, QPointF, QRectF, Qt, QTimer, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from shiboken6 import isValid

from application.run_stages import RunStageRecorder
from application.dto.configuration_migration import (
    ConfigurationMigrationFailureReason,
    ConfigurationMigrationFailureStage,
    ConfigurationMigrationIssue,
    ConfigurationMigrationResult,
    ConfigurationMigrationResultStatus,
)
from application.dto import (
    AmplifierFrequencyResult, AmplifierMeasurementResult, CableLossMeasurementResult,
    CableLossRow, DriverMappingRawPoint, DriverMappingTargetPoint,
    DriverPowerMappingMeasurementResult, generate_measurement_id,
)
from application.ports.gui_data_service import LoadedResultDto, ResultFileDto
from application.dto.run_history import ResultReportLocation, ResultReportState
from application.export_service import ResultExportUseCase
from domain.instruments.models import InstrumentIdentity
from infrastructure.discovery.instrument_discovery import (
    SCAN_MODE_NETWORK,
    SCAN_MODE_SIMULATED,
    InstrumentScanner,
    build_scanner,
)
from infrastructure.filesystem.line_endings import canonical_file_sha256
from infrastructure.filesystem.paths import MockDataPathService, PathService
from infrastructure.persistence.cleanup_events import FileCleanupEvents
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    CABLE_LOSS_INPUT_PATH,
    DRIVER_MAPPING_INPUT_PATH,
    ArtifactKind,
    ArtifactStatus,
    RunStatus,
    StageStatus,
)
from presentation.qt.run_flow_state import RunFlowState
from presentation.qt.discovery_flow import DiscoveryPhase
from presentation.qt.config_projection import DEFAULT_POWER_ON_DELAY_S
from presentation.qt.config_projection import ConfigBackfillError
from presentation.qt.history_view_model import result_plot_series
from presentation.qt.measurement_controller_contract import ControllerState
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus, MeasurementViewState
from presentation.qt.plot_figure import compression_target_bands
from presentation.qt.test_mode import apply_test_mode
from presentation.qt.quick.configuration_window import build_configuration_window
from presentation.qt.workers import InstrumentRecoveryWorker, InstrumentWorker
from tests.integration.device_discovery.support import (
    CEYEAR_IDN, DP832A_IDN, SMW_IDN, migrated_registry, two_supply_factory,
)
from tests.support.gui_contract_doubles import fully_valid_gui_config as _fully_valid_gui_config
from tests.support.gui_contract_doubles import ConnectedPort as _ConnectedPort
from tests.support.qt_cleanup import destroy_qml_window, flush_deferred_deletes
from tests.support.quick_controls import click_quick_control, quick_control
from tests.support.quick_stage_rail import wait_for_quick


def _wait_for_worker_quick(predicate, timeout_ms=1500):
    """等待后台测量 worker 事件：处理 Qt 事件后让出 GIL。

    Mock 线损启用持久断点后，worker 内 SQLite 提交是纯 Python/磁盘工作；
    测试里若只用 ``QTest.qWait`` 忙等会饿死后台线程，导致本机慢盘上误超时。
    """
    deadline = monotonic() + timeout_ms / 1000
    app = QCoreApplication.instance()
    while not predicate():
        if monotonic() >= deadline:
            return False
        if app is not None:
            app.processEvents()
        sleep(0.005)
    return True


class _SingleIdnProbe:
    def __init__(self, host, port, idn):
        self.key = (host, port)
        self.idn = idn
        self.queried = []

    def query_idn(self, host, port, timeout_s):
        self.queried.append((host, port))
        if (host, port) != self.key:
            raise TimeoutError("no device")
        return self.idn


def _registration_scanner_factory(paths, idn=DP832A_IDN, *, host="192.0.2.1", port=5555):
    from infrastructure.persistence.instrument_registry import InstrumentRegistry

    probe = _SingleIdnProbe(host, port, idn)

    def factory(mode):
        registry = InstrumentRegistry.load(paths.instruments_file)
        if mode == SCAN_MODE_NETWORK:
            return InstrumentScanner(
                registry=registry,
                probe=probe,
                ports=(5025, 5555),
                timeout_s=0.02,
                max_workers=4,
                mode=SCAN_MODE_NETWORK,
            )
        return build_scanner(
            registry=registry,
            mode=SCAN_MODE_SIMULATED,
            responses={},
            timeout_s=0.02,
        )
    return factory


class _BlockingRegistrationService:
    def __init__(self, inner, started, release):
        self.inner = inner
        self.started = started
        self.release = release
        self.register_calls = []
        self.lookup_calls = []

    def preview(self, *, identity, raw_idn, role):
        return self.inner.preview(identity=identity, raw_idn=raw_idn, role=role)

    def register(self, request):
        self.register_calls.append(request)
        self.started.set()
        if not self.release.wait(5):
            raise TimeoutError("registration test worker was not released")
        return self.inner.register(request)

    def lookup(self, request, *, label):
        self.lookup_calls.append((request, label))
        return self.inner.lookup(request, label=label)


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
        if self.wizard is None:
            return
        window = self.wizard.workspace.window
        if window is not None and window.isVisible():
            window.close()
            if self.wizard.closeConfirmationOpen:
                self.wizard.confirmClose(True)
            self.app.processEvents()
            self.assertFalse(window.isVisible(), self.wizard.message)
        if not self.engine.is_destroyed:
            destruction = destroy_qml_window(window, self.engine, close=False)
            self.window = None
            self.engine = None
            self.wizard = None
            del window
            import gc

            gc.collect()
            destruction.assert_released()

    def visible_control(self, name):
        deadline = monotonic() + 5
        while True:
            try:
                item = quick_control(self.window, name)
            except AssertionError:
                pass
            else:
                if item.isVisible() and item.width() > 0 and item.height() > 0:
                    return item
            if monotonic() >= deadline:
                self.fail(f"控件未就绪：{name}（页面 {self.wizard.page}，窗口 {self.window.size()}）")
            self.app.processEvents()
            sleep(0.01)

    def click(self, name):
        control = self.visible_control(name)
        if name in ("rackNext", "powerBack", "powerNext"):
            # 入场动画结束前“下一步/上一步”保持禁用（与 Widgets 的门禁一致）。
            deadline = monotonic() + 5
            while not control.isEnabled():
                if monotonic() >= deadline:
                    self.fail(f"控件一直不可用：{name}（页面 {self.wizard.page}）")
                self.app.processEvents()
                sleep(0.01)
            control = self.visible_control(name)
        click_quick_control(self.window, name)
        self.app.processEvents()
        if name == "rackNext":
            # 排布页先淡出除电源卡片外的内容（260ms），再切到电源页播放卡片展开。
            self.wait_for_page("power")
            self.app.processEvents()
        if name == "rackBack":
            self.wait_for_page("discovery" if not self.wizard.write_block_reason() else "welcome")

    def _wait_for_background(self, predicate, timeout_ms=1500):
        """等待后台 Python 工作线程；推进 Qt 事件的同时让出执行机会。"""
        deadline = monotonic() + timeout_ms / 1000
        while not predicate():
            remaining = deadline - monotonic()
            if remaining <= 0:
                return False
            # 让工作线程运行，醒来先投递结果，再判断是否超时。
            sleep(min(0.01, remaining))
            self.app.processEvents()
        return True

    def wait_for_resume_worker(self, controller, *, timeout_ms=60000):
        """等待原页异步续测 worker 线程退出、终态事件全部投递完成。"""
        completed = self._wait_for_background(
            lambda: controller.current_worker is None and not controller.is_busy,
            timeout_ms=timeout_ms,
        )
        self.app.processEvents()
        self.assertTrue(
            completed,
            f"续测 worker 未在有界时间内结束（busy={controller.is_busy}，status={controller.state.status}）",
        )

    def wait_for_history(self, view, *, timeout_ms=15000):
        """等待真实历史线程及其后续报告定位任务结束。"""
        for _ in range(2):
            completed = self._wait_for_background(lambda: not view.busy, timeout_ms)
            if not completed:
                loaded = view.history.loaded
                thread = view._runner._thread
                diagnostics = (
                    view.errorText, None if loaded is None else loaded.result_id,
                    view._generation, view._runner._generation, thread,
                    None if thread is None or not isValid(thread) else thread.isRunning(),
                )
                self.fail(f"历史任务未在有界时间内结束：{diagnostics}")
            self.app.processEvents()

    def wait_for_page(self, page, timeout=3):
        deadline = monotonic() + timeout
        while self.wizard.page != page:
            if monotonic() >= deadline:
                self.fail(f"页面未切到 {page}：当前 {self.wizard.page}（{self.wizard.message}）")
            self.app.processEvents()
            sleep(0.01)

    def scan_devices(self):
        click_quick_control(self.window, "discoveryScan")
        self.assertTrue(self.wizard.discovery.worker.wait(5000))
        self.app.processEvents()
        self.wait_for_scan_results()

    def wait_for_scan_results(self, timeout_ms=5000):
        """扫描结论要等等待牌堆完整走完一轮才落位（与 Widgets 同一规则）。"""
        self.assertTrue(
            wait_for_quick(
                lambda: not self.wizard.discovery.state["scanning"], timeout_ms
            ),
            "扫描结论在等待牌堆一轮结束后仍未落位",
        )
        deal = quick_control(self.window, "discoveryDeal")
        if self.wizard.motionEnabled and self.wizard.discovery.dealCards:
            self.assertTrue(
                wait_for_quick(lambda: deal.property("running"), 2000),
                "结果落位后没有开始发牌",
            )
            self.assertTrue(
                wait_for_quick(lambda: not deal.property("running"), 3000),
                "发牌动画没有在结果落位后结束",
            )

    def test_new_session_resets_power_once_after_binding(self):
        self.click("welcomeWithoutDriver")
        self.scan_devices()
        self.click("discoverySelectAll")
        self.click("discoveryApply")
        wizard = self.wizard
        for slot, supply in enumerate(wizard.rack.tray):
            wizard.rack.place(supply, slot)
        self.click("rackNext")
        self.assertEqual(wizard.page, "power")
        self.assertEqual(set(wizard.power.supplies), {"DP8B1519", "DP8B0885"})
        for device in wizard.power.devices.values():
            for channel in device["channels"].values():
                self.assertEqual(channel["mode"], "off")
                self.assertEqual(float(channel["voltage"]), 0)
                self.assertEqual(float(channel["current"]), 0)
                self.assertEqual(float(channel["power_on_delay"]), DEFAULT_POWER_ON_DELAY_S)
                self.assertFalse(channel["voltageProtection"] or channel["currentProtection"])
        self.assertEqual(wizard.power.read_drain_channels(), [])
        document = wizard.coordinator.build_configuration_from_ui()
        self.assertEqual(document["power_supply_assignment"]["dut_amplifier"]["power_plan"]["power_sequence"], [])
        wizard.power.role("DP8B1519", "CH1", "dut")
        wizard.power.edit("DP8B1519", "CH1", "voltage", "12.5")
        self.click("powerBack")
        self.click("rackNext")
        self.assertEqual(wizard.power.devices["DP8B1519"]["channels"]["CH1"]["voltage"], "12.5")

    def test_numeric_input_cannot_save_unrepresentable_precision(self):
        coordinator = self.open_saved_test_configuration()
        wizard = self.wizard
        wizard.test.edit("max_input_power", "32.345")
        self.assertIn("max_input_power", wizard.test.invalid)
        self.click("configurationSave")
        self.assertFalse(wizard.snapshotNameOpen)
        self.click("configurationFinalize")
        self.assertIsNone(coordinator.prepared_run)
        self.assertIsNone(coordinator.instrument_worker)
        wizard.test.edit("max_input_power", "32.35")
        for name in ("freq_start", "freq_stop"):
            wizard.test.edit(name, "3.0000001")
            self.assertIn(name, wizard.test.invalid)
            wizard.test.edit(name, "3.000001")
        self.click("configurationBack")
        wizard.power.edit("DP8B1519", "CH1", "voltage", "2.812")
        self.assertTrue(wizard.power.devices["DP8B1519"]["channels"]["CH1"]["voltageInvalid"])
        wizard.power.edit("DP8B1519", "CH1", "voltage", "2.81")
        self.click("powerNext")
        self.click("configurationSave")
        wizard.snapshot_name.submit("Precision")
        saved = coordinator.last_configuration_snapshot
        self.assertIsNotNone(saved, wizard.message)
        before = coordinator.configuration_snapshots.load(saved.configuration_path)
        wizard.returnToWelcome()
        wizard.load_snapshot(saved)
        self.click("configurationSave")
        wizard.snapshot_name.submit("Precision")
        after = coordinator.configuration_snapshots.load(saved.configuration_path)
        self.assertEqual(before, after)

    def test_modes_share_one_coordinator_and_publish_session_reset(self):
        coordinator = self.wizard.coordinator
        resets = []
        self.wizard.sessionReset.connect(lambda: resets.append(True))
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

    def test_welcome_hides_motion_toggle_and_accepts_keyboard_mode_selection(self):
        welcome = self.visible_control("welcomeWithoutDriver")
        motion_toggle = quick_control(self.window, "wizardMotion")
        self.assertFalse(motion_toggle.isVisible())

        names = ("welcomeWithoutDriver", "welcomeWithDriver", "welcomeLoadSnapshot")
        self.window.requestActivate()
        self.app.processEvents()
        QTest.keyClick(self.window, Qt.Key.Key_Tab)
        self.assertIs(self.window.activeFocusItem(), welcome)
        for name in names[1:]:
            QTest.keyClick(self.window, Qt.Key.Key_Tab)
            self.assertIs(self.window.activeFocusItem(), quick_control(self.window, name))
        for name in reversed(names[:-1]):
            QTest.keyClick(self.window, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
            self.assertIs(self.window.activeFocusItem(), quick_control(self.window, name))
        self.assertTrue(welcome.property("visualFocus"))
        QTest.keyClick(self.window, Qt.Key.Key_Return)
        self.app.processEvents()

        self.assertEqual(self.wizard.page, "discovery")
        self.assertTrue(motion_toggle.isVisible())
        self.click("wizardMotion")
        self.assertFalse(self.wizard.motionEnabled)

        self.click("discoveryWelcome")
        self.assertEqual(self.wizard.page, "welcome")
        self.assertFalse(motion_toggle.isVisible())
        self.assertFalse(self.wizard.motionEnabled)

    def test_welcome_hover_motion_reverses_and_can_be_disabled_immediately(self):
        button = self.visible_control("welcomeWithoutDriver")
        center = button.mapToScene(QPointF(button.width() / 2, button.height() / 2)).toPoint()
        outside = QPoint(2, 2)

        def progress():
            return button.property("sweep"), button.property("foregroundProgress")

        QTest.mouseMove(self.window, outside)
        QTest.mouseMove(self.window, center)
        self.assertTrue(wait_for_quick(lambda: all(0 < axis < 1 for axis in progress())))
        before_reverse = progress()
        QTest.mouseMove(self.window, outside)
        self.assertTrue(wait_for_quick(lambda: progress()[0] < before_reverse[0]))
        self.assertTrue(wait_for_quick(lambda: progress() == (0, 0)))

        QTest.mouseMove(self.window, center)
        self.assertTrue(wait_for_quick(lambda: all(0 < axis < 1 for axis in progress())))
        self.wizard.motionEnabled = False
        self.assertEqual(progress(), (1, 1))
        QTest.mouseMove(self.window, outside)
        self.assertEqual(progress(), (0, 0))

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
        self.wait_for_scan_results()
        self.assertEqual(self.wizard.discovery.rowCount(), 2)
        self.click("discoverySelectAll")
        self.click("discoveryApply")
        self.assertEqual(self.wizard.page, "rack")
        bindings = self.wizard.coordinator.config["device_bindings"]["power_supplies"]
        self.assertEqual(set(bindings), {"DP8B1519", "DP8B0885"})
        self.assertEqual(bindings["DP8B1519"]["device_key"], "rigol technologies:dp8b214901519")

    def test_discovery_rejects_duplicate_role_without_writing_bindings(self):
        """QML 发现页按角色拒绝歧义选择：留在本页显示原因，不写半份绑定。"""
        from infrastructure.persistence.instrument_registry import InstrumentRegistry

        second_smw_idn = "Rohde&Schwarz,SMW200A,1412.0000K02/200001,5.20.043.47"
        registry = InstrumentRegistry()
        registry.upsert(InstrumentIdentity.from_idn(SMW_IDN), role="signal_generator")
        registry.upsert(
            InstrumentIdentity.from_idn(second_smw_idn), role="signal_generator"
        )
        self.wizard.discovery.scanner_factory = lambda _mode: build_scanner(
            registry=registry, mode=SCAN_MODE_SIMULATED, timeout_s=0.02,
            responses={
                ("192.168.1.201", 5025): SMW_IDN,
                ("192.168.1.203", 5025): second_smw_idn,
            },
        )
        self.click("welcomeWithoutDriver")
        bindings_before = copy.deepcopy(
            self.wizard.coordinator.config["device_bindings"]
        )
        self.scan_devices()
        self.assertEqual(self.wizard.discovery.rowCount(), 2)
        self.click("discoverySelectAll")
        self.click("discoveryApply")
        self.app.processEvents()

        self.assertEqual(self.wizard.page, "discovery")
        self.assertIn("重复", self.wizard.discovery.state["status"])
        self.assertEqual(
            self.wizard.coordinator.config["device_bindings"], bindings_before
        )

    def _start_network_discovery(self, factory):
        wizard = self.wizard
        wizard.motionEnabled = False
        self.click("welcomeWithoutDriver")
        wizard.discovery.scanner_factory = factory
        wizard.discovery.editSubnet("192.0.2.0/30")
        wizard.discovery.chooseMode(1)
        self.scan_devices()

    def test_discovery_registration_round_trip_and_manual_apply(self):
        from infrastructure.persistence.instrument_registry import InstrumentRegistry

        paths = self.wizard.coordinator.paths
        config_before = paths.config_file.read_bytes()
        snapshot_dir = paths.configuration_snapshots_dir
        snapshots_before = {
            path.relative_to(snapshot_dir): path.read_bytes()
            for path in snapshot_dir.rglob("*") if path.is_file()
        } if snapshot_dir.exists() else {}
        self._start_network_discovery(_registration_scanner_factory(paths))
        session = self.wizard.discovery
        self.assertEqual(session.rowCount(), 1)
        card = session.dealCards[0]
        self.assertEqual(card["model"], "DP832A")
        self.assertTrue(card["registrable"])
        self.assertEqual(card["modelSupportText"], "")
        key = card["key"]

        session.openRegister(key)
        session.chooseRegisterRole("power_supply")
        self.assertEqual(session.registerModelSupportText, "型号规则已支持")
        button = self.visible_control("registerConfirmButton")
        self.assertTrue(button.property("enabled"))
        session.confirmRegister()
        self.assertTrue(
            self._wait_for_background(lambda: not session.registration_busy, timeout_ms=3000)
        )
        self.app.processEvents()
        self.assertTrue(session._devices[key].registered)
        self.assertEqual(session._devices[key].role, "power_supply")
        label = session._devices[key].label
        self.assertTrue(label)
        self.assertEqual(session._devices[key].supply_id, label)
        self.assertEqual(session.dealCards[0]["key"], key)
        self.assertEqual(session.dealCards[0]["modelSupportText"], "型号规则已支持")
        self.assertFalse(session.dealCards[0]["selected"])
        self.assertEqual(session.selectedCards, [])

        registry = InstrumentRegistry.load(paths.instruments_file)
        stored = registry.get_by_device_key(session._devices[key].identity.device_key)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.role, "power_supply")
        self.assertEqual(stored.label, label)
        self.assertEqual(paths.config_file.read_bytes(), config_before)
        self.assertEqual(
            {path.relative_to(snapshot_dir): path.read_bytes()
             for path in snapshot_dir.rglob("*") if path.is_file()}
            if snapshot_dir.exists() else {},
            snapshots_before,
        )

        self.click("discovered_" + key)
        self.assertTrue(session._devices[key].registered)
        self.assertIn(key, session._selected)
        self.assertIsNone(self.wizard.coordinator.instrument_ctrl)
        self.assertIsNone(self.wizard.coordinator.prepared_run)
        self.click("discoveryApply")
        self.wait_for_page("rack")
        bindings = self.wizard.coordinator.config["device_bindings"]["power_supplies"]
        self.assertIn(label, bindings)
        self.assertEqual(bindings[label]["device_key"], session._devices[key].identity.device_key)
        self.assertEqual(bindings[label]["visa_address"], "TCPIP0::192.0.2.1::inst0::INSTR")
        self.assertIsNone(self.wizard.coordinator.instrument_ctrl)
        self.assertIsNone(self.wizard.coordinator.prepared_run)

    def _start_blocked_network_registration(self):
        paths = self.wizard.coordinator.paths
        started, release = threading.Event(), threading.Event()
        blocking = _BlockingRegistrationService(
            self.wizard.device_registration, started, release
        )
        session = self.wizard.discovery
        session.device_registration = blocking
        self._start_network_discovery(_registration_scanner_factory(paths))
        key = session.dealCards[0]["key"]
        session.openRegister(key)
        session.chooseRegisterRole("power_supply")
        session.confirmRegister()
        self.assertTrue(started.wait(3), "登记后台任务未启动")
        self.assertTrue(session.registration_busy)
        return session, blocking, release, key, paths

    def test_ordinary_close_during_registration_waits_without_invalidating_result(self):
        from infrastructure.persistence.instrument_registry import InstrumentRegistry

        session, blocking, release, key, paths = self._start_blocked_network_registration()
        try:
            self.assertFalse(self.window.close())
            self.app.processEvents()
            self.assertTrue(self.window.isVisible())
            self.assertIn("等待", self.wizard.message)
            self.assertFalse(self.wizard.closeConfirmationOpen)
            self.assertTrue(session.registration_busy)
            self.assertFalse(session.registration_shutdown_confirmed)
            self.assertEqual(len(blocking.lookup_calls), 0)
        finally:
            release.set()
        self.assertTrue(
            self._wait_for_background(lambda: not session.registration_busy, timeout_ms=3000)
        )
        self.app.processEvents()
        self.assertTrue(session._devices[key].registered)
        registry = InstrumentRegistry.load(paths.instruments_file)
        stored = registry.get_by_device_key(session._devices[key].identity.device_key)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.role, "power_supply")
        self.assertEqual(len(blocking.register_calls), 1)
        self.assertFalse(self.wizard.closeConfirmationOpen)

    def test_shutdown_timeout_retry_window_feedback_and_second_close_release(self):
        from infrastructure.persistence.instrument_registry import InstrumentRegistry

        session, blocking, release, key, paths = self._start_blocked_network_registration()
        runner = session._runner
        thread = runner._thread
        snapshot = session.registration_task_snapshot
        try:
            first = session.shutdown()
            self.assertFalse(first)
            self.assertTrue(session.registration_shutdown_retry_required)
            self.assertIs(runner.parent(), session)
            self.assertIs(runner._thread, thread)
            self.assertIs(session.registration_task_snapshot, snapshot)

            # 首次关窗重试不被普通 busy 门禁死锁；线程仍阻塞时窗口保持打开。
            self.assertFalse(self.window.close())
            self.app.processEvents()
            self.assertTrue(self.window.isVisible())
            self.assertIn("窗口保持打开", self.wizard.message)
            self.assertTrue(runner.busy)
            self.assertIs(session.registration_task_snapshot, snapshot)

            release.set()
            self.assertTrue(
                self._wait_for_background(lambda: not thread.isRunning(), timeout_ms=3000)
            )
            self.assertTrue(runner.busy)

            # 线程退出后再次关窗：只读核盘匹配反馈，本次仍失败、窗口保持打开。
            self.assertFalse(self.window.close())
            self.app.processEvents()
            self.assertTrue(self.window.isVisible())
            self.assertIn("匹配", self.wizard.message)
            self.assertIn("不代表", self.wizard.message)
            self.assertEqual(
                quick_control(self.window, "wizardMessage").property("text"),
                self.wizard.message,
            )
            self.assertEqual(len(blocking.register_calls), 1)
            self.assertEqual(len(blocking.lookup_calls), 1)
            self.assertIs(session.registration_task_snapshot, snapshot)
            self.assertTrue(paths.instruments_file.exists())
            registry = InstrumentRegistry.load(paths.instruments_file)
            stored = registry.get_by_device_key(session._devices.get(key).identity.device_key
                if key in session._devices else snapshot.identity.device_key)
            self.assertIsNotNone(stored)
            self.assertEqual(stored.role, "power_supply")
        finally:
            release.set()

        # 用户再次发起关闭后才释放 session 并关闭窗口。
        self.window.close()
        self.assertTrue(
            wait_for_quick(lambda: not self.window.isVisible(), 5000),
            self.wizard.message,
        )
        self.assertIsNone(session.registration_task_snapshot)
        self.assertEqual(len(blocking.register_calls), 1)

    def test_shutdown_timeout_unconfirmed_feedback_keeps_window_open_until_next_close(self):
        session, blocking, release, key, paths = self._start_blocked_network_registration()
        runner = session._runner
        try:
            self.assertFalse(session.shutdown())
            self.assertTrue(session.registration_shutdown_retry_required)
            release.set()
            self.assertTrue(
                self._wait_for_background(
                    lambda: not runner._thread.isRunning(), timeout_ms=3000
                )
            )
            data = json.loads(paths.instruments_file.read_text(encoding="utf-8"))
            data["instruments"][0]["role"] = "signal_generator"
            paths.instruments_file.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            self.assertFalse(self.window.close())
            self.app.processEvents()
            self.assertTrue(self.window.isVisible())
            self.assertIn("提交结果未确认", self.wizard.message)
            self.assertIn("检查设备表", self.wizard.message)
            self.assertEqual(
                quick_control(self.window, "wizardMessage").property("text"),
                self.wizard.message,
            )
            self.assertTrue(session.registration_shutdown_confirmed)
            self.assertIn("提交结果未确认", session.registration_shutdown_message)
            self.assertEqual(len(blocking.register_calls), 1)
            self.assertEqual(len(blocking.lookup_calls), 1)
            self.assertIs(session._runner, runner)
        finally:
            release.set()

        self.window.close()
        self.assertTrue(
            wait_for_quick(lambda: not self.window.isVisible(), 5000),
            self.wizard.message,
        )
        self.assertIsNone(session.registration_task_snapshot)
        self.assertEqual(len(blocking.register_calls), 1)

    def test_discovery_waits_for_one_wait_cycle_then_deals_cards(self):
        """扫描结论要等牌堆完整走完一轮，再从牌堆发牌；返回时反向收牌。"""
        self.wizard.discovery.scanner_factory = two_supply_factory
        self.window.resize(1280, 820)
        self.click("welcomeWithoutDriver")
        self.click("discoveryScan")
        self.assertTrue(self.wizard.discovery.worker.wait(5000))
        self.app.processEvents()
        deal = quick_control(self.window, "discoveryDeal")
        # 扫描线程已经结束，但牌堆还没复原：结论挂起，卡片与动作都还没进页面。
        self.assertTrue(self.wizard.discovery.state["scanning"])
        self.assertIs(self.wizard.discovery.phase(), DiscoveryPhase.RESULT_PENDING)
        self.assertEqual(self.wizard.discovery.rowCount(), 0)
        self.assertFalse(deal.property("running"))
        deck = quick_control(self.window, "discoveryWaitDeck")
        self.assertTrue(deck.isVisible())
        deck_centre = deck.mapToItem(deal, QPointF(deck.width() / 2, deck.height() / 2))
        self.assertTrue(
            wait_for_quick(lambda: deal.property("running"), 4000),
            "牌堆走完一轮后没有开始发牌",
        )
        self.assertIs(self.wizard.discovery.phase(), DiscoveryPhase.DEALING)
        self.assertEqual(deal._scene().deck, deck_centre, "发牌起点偏离等待牌堆中心")
        self.assertEqual(deal.property("cardCount"), 2)
        for index, card in enumerate(self.wizard.discovery.dealCards):
            item = quick_control(self.window, "discovered_" + card["key"])
            position = item.mapToItem(deal, QPointF())
            self.assertEqual(deal.targetRect(index), {
                "x": position.x(), "y": position.y(),
                "width": item.width(), "height": item.height(),
            })
        self.assertTrue(self.wizard.discovery.state["selectable"])
        self.assertTrue(
            wait_for_quick(lambda: not deal.property("running"), 3000),
            "发牌动画没有在预期时间内结束",
        )
        self.assertIs(self.wizard.discovery.phase(), DiscoveryPhase.INTERACTIVE)
        key = self.wizard.discovery.dealCards[0]["key"]
        self.assertEqual(quick_control(self.window, "discovered_" + key).opacity(), 1)
        # 返回：先翻回背面再飞回牌堆；收牌期间“查找设备”卡面先藏着。
        self.click("discoveryClear")
        self.assertTrue(wait_for_quick(lambda: deal.property("running"), 1500))
        self.assertEqual(deal._scene().deck, deck_centre, "收牌落点偏离等待牌堆中心")
        self.assertEqual(self.wizard.discovery.rowCount(), 0)
        self.assertFalse(quick_control(self.window, "discoveryScanStage").isVisible())
        self.assertFalse(quick_control(self.window, "discoveryTitle").isVisible())
        self.assertTrue(wait_for_quick(lambda: not deal.property("running"), 2500))
        self.assertTrue(quick_control(self.window, "discoveryScanStage").isVisible())
        self.assertTrue(quick_control(self.window, "discoveryTitle").isVisible())

    def test_stopping_while_the_result_is_pending_discards_it(self):
        """等待牌堆还没走完就按“停止扫描”：挂起结论作废，之后不会自己发牌。"""
        self.wizard.discovery.scanner_factory = two_supply_factory
        self.window.resize(1280, 820)
        self.click("welcomeWithoutDriver")
        self.click("discoveryScan")
        self.assertTrue(self.wizard.discovery.worker.wait(5000))
        self.app.processEvents()
        self.assertIs(self.wizard.discovery.phase(), DiscoveryPhase.RESULT_PENDING)

        self.click("discoveryScan")
        self.app.processEvents()
        self.assertFalse(self.wizard.discovery.state["scanning"])
        self.assertIs(self.wizard.discovery.phase(), DiscoveryPhase.IDLE)
        self.assertEqual(self.wizard.discovery.rowCount(), 0)
        self.assertEqual(self.wizard.discovery.dealCards, [])
        self.assertIn("扫描已取消", self.wizard.discovery.state["status"])
        # 迟到的“这一轮走完了”不能把已丢弃的结论补回来。
        self.wizard.discovery.waitCycleFinished()
        self.app.processEvents()
        self.assertIs(self.wizard.discovery.phase(), DiscoveryPhase.IDLE)
        self.assertEqual(self.wizard.discovery.rowCount(), 0)
        self.assertFalse(quick_control(self.window, "discoveryDeal").property("running"))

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
        self.wait_for_scan_results()
        self.click("discoverySelectAll")
        self.click("discoveryApply")
        # 卡片飞入排布页的 700ms 内电源卡不可拖动（与 Widgets 的过渡门禁一致）。
        deadline = monotonic() + 5
        while not quick_control(self.window, "tray_DP8B1519").isEnabled():
            if monotonic() >= deadline:
                self.fail("排布页电源卡一直不可用")
            self.app.processEvents()
            sleep(0.01)
        self.assertTrue(wait_for_quick(
            lambda: quick_control(self.window, "rackTitle").opacity() == 1,
        ))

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
        self.click("slot_DP8B1519")
        self.click("slot_DP8B0885")
        self.assertEqual(self.wizard.rack.slots(), {"DP8B1519": 6, "DP8B0885": 4})
        self.click("slot_DP8B1519")
        self.click("rackEmptyTray")
        self.assertEqual(self.wizard.rack.slots(), {"DP8B0885": 4})
        self.assertFalse(quick_control(self.window, "rackNext").isEnabled())
        quick_control(self.window, "tray_DP8B1519").forceActiveFocus()
        QTest.keyClick(self.window, Qt.Key.Key_Space)
        quick_control(self.window, "rackSlot6").forceActiveFocus()
        QTest.keyClick(self.window, Qt.Key.Key_Return)
        self.assertEqual(self.wizard.rack.slots(), {"DP8B1519": 6, "DP8B0885": 4})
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
        self.wait_for_scan_results()
        self.click("discoverySelectAll")
        self.click("discoveryApply")
        transition = quick_control(self.window, "wizardCardTransition")
        self.assertTrue(transition.property("running"))
        QTest.qWait(100)
        self.assertGreater(transition.property("progress"), 0)
        self.assertLess(transition.property("progress"), 1)
        click_quick_control(self.window, "rackBack")
        self.assertEqual(self.wizard.page, "rack")
        self.assertTrue(transition.property("running"))
        self.assertTrue(transition.property("reverse"))
        rack = quick_control(self.window, "rackOverviewRoot")
        self.assertTrue(wait_for_quick(lambda: rack.property("middleShift") > 0))
        self.assertEqual(quick_control(self.window, "rackTitle").opacity(), 0)
        self.click("wizardMotion")
        self.assertEqual(self.wizard.page, "discovery")
        self.assertFalse(transition.property("running"))
        self.click("discoveryApply")
        self.assertEqual(self.wizard.page, "rack")
        self.assertFalse(transition.property("running"))

    def test_snapshot_picker_cancel_then_load_legacy_and_mock(self):
        wizard = self.wizard
        coordinator = wizard.coordinator
        repository = coordinator.configuration_snapshots
        adapter = coordinator.gui_data_service.configuration
        legacy = repository.save("Legacy", _fully_valid_gui_config())
        legacy_path = Path(legacy.configuration_path)
        legacy_raw = legacy_path.read_bytes()
        self.assertEqual(json.loads(legacy_raw)["schema_version"], "1.2")
        entries_before = repository.list()
        root_path = coordinator.paths.config_file
        root_raw = root_path.read_bytes()

        def load(template):
            self.click("welcomeLoadSnapshot")
            index = next(i for i, snapshot in enumerate(repository.list()) if snapshot.is_template == template)
            self.click(f"snapshotRow{index}")
            self.click("snapshotLoad")
            self.assertEqual(wizard.page, "test")

        with patch.object(repository, "save", wraps=repository.save) as snapshot_save_spy, \
                patch.object(adapter, "save", wraps=adapter.save) as root_save_spy:
            self.click("welcomeLoadSnapshot")
            self.click("snapshotCancel")
            self.assertEqual(wizard.page, "welcome")
            self.assertFalse(wizard.snapshotPickerOpen)
            snapshot_save_spy.assert_not_called()
            root_save_spy.assert_not_called()
            self.assertEqual(legacy_path.read_bytes(), legacy_raw)
            self.assertEqual(repository.list(), entries_before)
            self.assertEqual(root_path.read_bytes(), root_raw)

            load(False)
            self.assertEqual(wizard.rack.slots(), {"DP8B1519": 0})
            self.assertEqual(wizard.power.rack_slots(), wizard.rack.slots())
            self.assertTrue(wizard.test.state["editable"])
            before_fields = copy.deepcopy(wizard.test.fields)
            wizard.test.edit("freq_start", "3")
            self.assertNotEqual(wizard.test.fields, before_fields)
            self.assertTrue(wizard.editor.is_dirty())
            wizard.returnToWelcome()
            self.assertEqual(wizard.page, "welcome")
            snapshot_save_spy.assert_not_called()
            root_save_spy.assert_not_called()
            self.assertEqual(legacy_path.read_bytes(), legacy_raw)
            self.assertEqual(repository.list(), entries_before)
            self.assertEqual(root_path.read_bytes(), root_raw)

            load(True)
            self.assertTrue(coordinator.is_mock_mode())
            self.assertFalse(wizard.test.state["editable"])
            self.assertTrue(wizard.test.state["simulation"])
            self.assertTrue(wizard.power.state["readOnly"])
            self.assertIsNone(coordinator.prepared_run)
            snapshot_save_spy.assert_not_called()
            root_save_spy.assert_not_called()

    def test_read_only_snapshots_cannot_change_bindings_or_rack_slots(self):
        wizard = self.wizard
        coordinator = wizard.coordinator
        repository = coordinator.configuration_snapshots
        snapshot = next(entry for entry in repository.list() if entry.is_template)
        self.assertTrue(snapshot.is_template)
        self.assertEqual(
            [entry.display_name for entry in repository.list() if entry.is_template],
            [snapshot.display_name],
        )
        wizard.load_snapshot(snapshot)
        self.app.processEvents()
        original_config = repository.load(snapshot.configuration_path)
        original_slots = wizard.rack.slots()
        self.click("configurationBack")
        self.click("powerBack")
        self.assertEqual(wizard.page, "rack")
        supply = next(iter(original_slots))
        self.assertFalse(quick_control(self.window, f"slot_{supply}").isEnabled())
        wizard.rack.place(supply, 8)
        self.assertEqual(wizard.rack.slots(), original_slots)
        # A delayed/programmatic apply must be rejected even without going through the UI.
        scan = two_supply_factory("simulated").scan("192.168.1.0/24")
        self.assertEqual(len(scan.devices), 2)
        self.assertEqual(wizard.apply_discovery(scan.devices, simulated=True), wizard.write_block_reason())
        self.assertEqual(coordinator.config, original_config)
        self.click("rackNext")
        self.click("powerNext")
        self.assertEqual(wizard.page, "test")
        self.assertFalse(wizard.test.state["editable"])
        coordinator._mock_paths = MockDataPathService(Path(__file__).resolve().parents[2])
        with patch.object(coordinator._instrument_workers, "_connection_worker_factory") as real_worker:
            self.click("configurationFinalize")
            real_worker.assert_not_called()
        self.assertEqual(wizard.page, "cable_loss", wizard.message)
        self.assertTrue(coordinator.is_simulated_run_active())
        wizard.returnToWelcome()
        self.assertEqual(wizard.page, "welcome")

    def test_snapshot_projects_one_driver_mode_and_keeps_state_on_failure(self):
        wizard = self.wizard
        coordinator = wizard.coordinator
        repository = coordinator.configuration_snapshots
        for mode in ({"enabled": False}, None, "false", {"enabled": 0}, ...):
            with self.subTest(mode=mode):
                config = _fully_valid_gui_config()
                if mode is ...:
                    config.pop("driver_mode", None)
                else:
                    config["driver_mode"] = mode
                wizard.load_snapshot(repository.save("Driver mode", config))
                self.assertEqual(wizard.page, "test", wizard.message)
                expected = not (isinstance(mode, dict) and mode.get("enabled") is False)
                self.assertEqual(wizard.rack.state["driver"], expected)
                self.assertEqual(wizard.power.state["driver"], expected)
                self.assertEqual(wizard.test.state["driver"], expected)
                wizard.returnToWelcome()

        original = (coordinator.config, wizard.test.fields, wizard.power.devices, wizard.rack.state)
        resets = []
        wizard.sessionReset.connect(lambda: resets.append(True))
        self.assertTrue(coordinator.store_realtime_data({"frequency": 2.4}))
        snapshot = repository.save("Failed projection", _fully_valid_gui_config(), rack_slots={"DP8B1519": 3})
        for target, method in ((wizard.rack, "project"), (wizard.power, "apply_config")):
            with self.subTest(target=method), patch.object(
                target, method, side_effect=ConfigBackfillError("projection failed"),
            ):
                wizard.load_snapshot(snapshot)
                self.assertIn("projection failed", wizard.message)
                self.assertEqual(wizard.page, "welcome")
                self.assertEqual((coordinator.config, wizard.test.fields, wizard.power.devices, wizard.rack.state), original)
                self.assertEqual(resets, [])
                self.assertEqual(coordinator.realtime_buffer.frequencies, [2.4])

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
        save_error = OSError("offline")
        with patch.object(coordinator.configuration_snapshots, "save", side_effect=save_error):
            save("Draft")
        # 已消费的异常 traceback 会持有 QML 控件查找帧及根窗口；清理测试夹具引用，
        # 让后续销毁断言只检测真正的宿主泄漏。
        save_error.__traceback__ = None
        self.assertIn("当前工作配置已保存，但命名配置快照未保存", wizard.message)
        self.assertEqual(json.loads(coordinator.paths.config_file.read_text(encoding="utf-8"))["test_frequencies"], [4.0])
        self.assertFalse(wizard.editor.is_dirty())
        self.assertIsNone(coordinator.instrument_worker)
        self.assertIsNone(coordinator.prepared_run)

    def open_saved_test_configuration(self, config=None):
        wizard = self.wizard
        wizard.coordinator.configuration_snapshots.save("Configured", config or _fully_valid_gui_config())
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

    def test_workbench_navigation_keeps_selection_on_refusal_and_resets_summaries(self):
        coordinator = self.open_saved_test_configuration()
        workspace = self.wizard.workspace
        self.wizard.show_page("cable_loss")
        workspace.rail.requestStage("driver_mapping")
        self.assertEqual(workspace.rail.current_key(), "cable_loss")
        workspace.rail.requestStage("amplifier")
        self.assertEqual(self.wizard.page, "amplifier")
        self.wizard.motionEnabled = False
        workspace.rail.requestStage("cable_loss")
        self.assertEqual(quick_control(self.window, "measurementStageContent").opacity(), 1)
        coordinator.controller.signals.message.emit("公共状态")
        self.assertEqual(workspace.status.text, "公共状态")
        workspace.rail.set_summary("cable_loss", "旧结果")
        self.wizard.returnToWelcome()
        self.assertEqual(workspace.rail.item("cable_loss").summary, "")
        self.assertIsNone(workspace.rail.current_key())

    def test_configuration_returns_to_same_stage_of_bound_run(self):
        for driver_mode in (True, False):
            with self.subTest(driver_mode=driver_mode):
                coordinator = self.open_saved_test_configuration(_fully_valid_gui_config(driver_enabled=driver_mode))
                port = _ConnectedPort()
                coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
                    run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None,
                )
                self.click("configurationFinalize")
                self.assertTrue(self._wait_for_background(lambda: self.wizard.page == "cable_loss"))
                workspace = self.wizard.workspace
                stage = "driver_mapping" if driver_mode else "amplifier"
                workspace.navigate(stage)
                run = coordinator.prepared_run
                self.click("cableLossReturn")
                self.assertEqual(self.wizard.page, "test")
                self.click("configurationReturnToMeasurement")
                self.assertEqual(workspace.stage, stage)
                self.assertIs(coordinator.prepared_run, run)
                self.assertIs(coordinator.instrument_ctrl, port)
                self.assertEqual(port.close_calls, 0)
                self.wizard.returnToWelcome()

    def configure_new_no_driver_run(self):
        wizard = self.wizard
        self.click("welcomeWithoutDriver")
        self.wait_for_page("discovery")
        self.scan_devices()
        self.click("discoverySelectAll")
        self.click("discoveryApply")
        self.wait_for_page("rack")
        bindings = wizard.coordinator.config["device_bindings"]
        self.assertEqual(set(bindings["power_supplies"]), {"DP8B1519"})
        for slot, supply in enumerate(wizard.rack.tray):
            wizard.rack.place(supply, slot)
        self.assertEqual(wizard.rack.slots(), {"DP8B1519": 0})
        self.click("rackNext")
        self.visible_control("powerCard_DP8B1519")
        wizard.power.role("DP8B1519", "CH2", "dut")
        wizard.power.edit("DP8B1519", "CH2", "voltage", "5.0")
        wizard.power.edit("DP8B1519", "CH2", "current", "2.0")
        wizard.power.toggle("DP8B1519", "CH2", "calibration", True)
        channel = wizard.power.devices["DP8B1519"]["channels"]["CH2"]
        self.assertEqual(channel["mode"], "dut")
        self.assertTrue(channel["calibration"])
        self.click("powerNext")
        self.assertEqual(wizard.page, "test")
        self.assertFalse(wizard.test.state["driver"])

    def install_scripted_discovery(self, *, formal_binding=False):
        registry = migrated_registry()
        registry.upsert(InstrumentIdentity.from_idn(SMW_IDN), role="signal_generator")
        registry.upsert(InstrumentIdentity.from_idn(CEYEAR_IDN), role="spectrum_analyzer")
        scanner = build_scanner(registry=registry, mode=SCAN_MODE_SIMULATED, timeout_s=0.02, responses={
            ("192.168.1.201", 5025): SMW_IDN,
            ("192.168.1.202", 5025): CEYEAR_IDN,
            ("192.168.1.102", 5555): DP832A_IDN,
        })
        scan = scanner.scan
        if formal_binding:
            # The connection double requires a formal binding; the probe still uses scripted responses.
            scanner.scan = lambda *args, **kwargs: replace(scan(*args, **kwargs), mode=SCAN_MODE_NETWORK)
        self.wizard.discovery.scanner_factory = lambda _mode: scanner

    def test_new_configuration_and_legacy_snapshot_round_trip_without_resubmission(self):
        wizard = self.wizard
        wizard.motionEnabled = False
        coordinator = wizard.coordinator
        self.install_scripted_discovery(formal_binding=True)
        self.configure_new_no_driver_run()
        repository = coordinator.configuration_snapshots
        repository.save("Legacy", _fully_valid_gui_config())
        for from_snapshot in (False, True):
            with self.subTest(from_snapshot=from_snapshot):
                if from_snapshot:
                    self.click("welcomeLoadSnapshot")
                    index = next(i for i, row in enumerate(wizard.snapshots.entries) if row["name"] == "Legacy")
                    self.click(f"snapshotRow{index}")
                    self.click("snapshotLoad")
                    self.assertEqual(wizard.rack.slots(), {"DP8B1519": 0})
                    self.assertEqual(wizard.power.rack_slots(), wizard.rack.slots())
                fields = wizard.test.fields
                port = _ConnectedPort()
                coordinator._instrument_worker_factory = Mock(side_effect=lambda run: InstrumentWorker(
                    run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None,
                ))
                with patch.object(coordinator, "finalize_configuration", wraps=coordinator.finalize_configuration) as submit:
                    self.click("configurationFinalize")
                    self.assertTrue(self._wait_for_background(lambda: wizard.page == "cable_loss"),
                                    (wizard.message, wizard.test.state["error"], wizard.workspace.status.text))
                    run = coordinator.prepared_run
                    wizard.workspace.navigate("visualization")
                    for _ in range(2):
                        self.click("cableLossReturn")
                        self.assertEqual(wizard.test.fields, fields)
                        self.click("configurationReturnToMeasurement")
                        self.assertEqual(wizard.page, "visualization")
                        self.assertIs(coordinator.prepared_run, run)
                        self.assertIs(coordinator.instrument_ctrl, port)
                    submit.assert_called_once()
                    coordinator._instrument_worker_factory.assert_called_once()
                    if from_snapshot:
                        view = wizard.workspace.history
                        with patch.object(view.history.query, "list_results", return_value=[
                            ResultFileDto("formal-only", "formal-only.json", "功放", datetime(2026, 10, 1)),
                        ]):
                            view.openPicker()
                            self.wait_for_history(view)
                            self.assertEqual([row["filename"] for row in view.rows], ["formal-only.json"])
                            view.cancel()
                wizard.returnToWelcome()
                self.assertEqual(wizard.page, "welcome")
                self.assertEqual(port.close_calls, 1)
        # A formal result projection must not survive entering a simulated workbench.
        self.assertEqual([row["filename"] for row in view.rows], ["formal-only.json"])
        self.enter_mock_measurement()
        self.assertEqual(view.rows, [])
        self.assertIsNone(view.history.loaded)
        self.assertIs(view.history.query, wizard.workspace._simulation_history_services.results)

    def test_history_selection_groups_by_type_and_preserves_loaded_result_on_error(self):
        self.enter_mock_measurement()
        self.wizard.motionEnabled = False
        workspace = self.wizard.workspace
        coordinator = self.wizard.coordinator
        workspace.navigate("visualization")
        view = workspace.history
        run = coordinator.prepared_run
        amplifier = workspace.amplifier_page
        calibration = (amplifier.cable_loss_selection, amplifier.driver_mapping_selection)
        rows = [
            ResultFileDto(key, key + ".json", kind, datetime(2026, 10, day))
            for key, kind, day in (("current", "功放", 3), ("broken", "线损", 2), ("older", "功放", 1))
        ]
        result = AmplifierMeasurementResult(run_id=run.run_id, frequencies=(
            AmplifierFrequencyResult(frequency_ghz="4.8", sweep_data={"input_power_dut": [-20]}),
        ))
        view.history.query = SimpleNamespace(
            list_results=lambda: rows,
            load=lambda key: LoadedResultDto(key, key + ".json", result) if key != "broken" else self.missing_history(),
        )
        self.click("loadHistory")
        self.wait_for_history(view)
        self.assertEqual([row["group"] for row in view.rows], ["功放", "", "线损"])
        self.assertEqual([row["filename"] for row in view.rows], ["current.json", "older.json", "broken.json"])
        self.click("historyRow1")
        self.click("historyLoad")
        self.wait_for_history(view)
        self.assertEqual(view.history.loaded.result_id, "older")
        self.assertEqual(self.visible_control("historyLoadedName").property("text"), "older.json")
        self.click("loadHistory")
        self.wait_for_history(view)
        self.click("historyRow2")
        self.click("historyLoad")
        self.wait_for_history(view)
        self.assertIn("读取失败", self.visible_control("historyPickerError").property("text"))
        workspace.navigate("cable_loss")
        self.assertEqual(workspace.stage, "visualization")
        self.click("historyCancel")
        self.click("loadHistory")
        self.wait_for_history(view)
        view.history.query.list_results = lambda: [object()]
        view.refresh()
        self.wait_for_history(view)
        self.assertFalse(view.hasSelection)
        self.assertEqual(view.rows, [])
        self.assertIn("读取历史结果失败", view.errorText)
        self.click("historyCancel")
        workspace.navigate("cable_loss")
        self.assertEqual(workspace.stage, "cable_loss")
        workspace.navigate("visualization")
        self.wait_for_history(view)
        view.history.query.list_results = lambda: rows
        self.click("loadHistory")
        self.wait_for_history(view)
        self.assertEqual(len(view.rows), 3)
        self.click("historyCancel")
        self.assertEqual(view.history.loaded.result_id, "older")
        self.assertIs(coordinator.prepared_run, run)
        self.assertEqual((amplifier.cable_loss_selection, amplifier.driver_mapping_selection), calibration)

    @staticmethod
    def missing_history():
        raise FileNotFoundError("读取失败")

    def load_sample_history(self, view, result_ids):
        result = AmplifierMeasurementResult(run_id=self.wizard.coordinator.current_run_id(), frequencies=(
            AmplifierFrequencyResult(frequency_ghz="4.8", sweep_data={"input_power_dut": [-20]}),
        ))
        view.history.query = SimpleNamespace(
            list_results=lambda: [ResultFileDto(key, key + ".json", "功放", datetime(2026, 10, 1))
                                  for key in result_ids],
            load=lambda key: LoadedResultDto(key, key + ".json", result),
        )
        view.openPicker()
        self.wait_for_history(view)
        view.select(0)
        view.loadSelected()
        self.wait_for_history(view)
        self.assertEqual(view.history.loaded.result_id, result_ids[0],
                         (view.errorText, view.reportHint, view._generation, view.busy))

    def test_history_opens_only_loaded_report_and_rechecks_missing_file(self):
        self.enter_mock_measurement()
        self.wizard.motionEnabled = False
        workspace = self.wizard.workspace
        workspace.navigate("visualization")
        view = workspace.history
        self.assertFalse(self.visible_control("openReport").isEnabled())
        path = Path(self.wizard.coordinator.paths.project_root) / "历史 报告.html"
        available = ResultReportLocation("loaded", ResultReportState.AVAILABLE, str(path))
        missing = ResultReportLocation("loaded", ResultReportState.MISSING, reason="归档报告文件缺失")
        reports = view._reports
        with (patch.object(reports, "report_for_result", return_value=available) as locate,
              patch("presentation.qt.quick.history_session.QDesktopServices.openUrl", return_value=True) as open_url):
            self.load_sample_history(view, ("loaded", "other"))
            view.openPicker()
            self.wait_for_history(view)
            view.select(1)
            view.cancel()
            self.click("openReport")
            self.wait_for_history(view)
            locate.return_value = missing
            self.click("openReport")
            self.wait_for_history(view)
            self.assertIs(view._reports, reports, (view.reportHint, view._generation, view.busy))
            self.assertEqual([call.args for call in locate.call_args_list], [("loaded",)] * 3,
                             (view.reportHint, view._generation, view.busy))
            open_url.assert_called_once_with(QUrl.fromLocalFile(str(path)))
            self.assertEqual(self.visible_control("historyFeedback").property("text"), "归档报告文件缺失")
            self.assertFalse(view.reportAvailable, (view.reportHint, view.busy))
            self.assertFalse(self.visible_control("openReport").isEnabled())
            locate.return_value = available
            workspace.navigate("cable_loss")
            workspace.navigate("visualization")
            self.wait_for_history(view)
            self.assertTrue(self.visible_control("openReport").isEnabled())

            started = threading.Event()
            release = threading.Event()
            self.addCleanup(release.set)

            def delayed_report(result_id):
                started.set()
                release.wait(3.0)
                return available

            locate.side_effect = delayed_report
            view.openReport()
            self.assertTrue(started.wait(1.0))
            workspace.navigate("cable_loss")
            release.set()
            self.wait_for_history(view)
            open_url.assert_called_once_with(QUrl.fromLocalFile(str(path)))

    def test_history_exports_use_local_dialog_destination_and_loaded_identity(self):
        self.enter_mock_measurement()
        self.wizard.motionEnabled = False
        workspace = self.wizard.workspace
        workspace.navigate("visualization")
        view = workspace.history
        self.load_sample_history(view, ("loaded", "other"))
        base = self.wizard.coordinator.paths.project_root
        report_copy = base / "测试报告.html"
        exports = Mock()
        exports.export_report.return_value = str(report_copy)
        view._exports = ResultExportUseCase(history=view.history.query, exports=exports)
        self.app.processEvents()
        self.click("saveAs")
        documents = "presentation.qt.quick.history_session.QStandardPaths.writableLocation"
        with patch(documents, return_value=str(base)):
            self.click("saveJson")
        dialog = self.window.findChild(QObject, "historySaveDialog")
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.property("defaultSuffix"), "json")
        target = base / "loaded.json"
        self.assertEqual(dialog.property("selectedFile").toLocalFile(), target.as_posix())
        self.assertTrue(QMetaObject.invokeMethod(dialog, "accept"))
        self.wait_for_history(view)
        exports.export_json.assert_called_once_with("loaded", target.as_posix())
        with patch(documents, return_value=str(base)):
            view.requestExport("csv")
        dialog = next(dialog for dialog in self.window.findChildren(QObject, "historySaveDialog")
                      if dialog.property("revision") == view.exportRevision)
        self.assertEqual(dialog.property("defaultSuffix"), "csv")
        old_revision = view.exportRevision
        workspace.navigate("cable_loss")
        workspace.returnToConfiguration()
        self.assertEqual(workspace.stage, "visualization")
        self.assertTrue(QMetaObject.invokeMethod(dialog, "reject"))
        self.app.processEvents()
        view.requestExport("report")
        self.wait_for_history(view)
        exports.export_report.assert_called_once_with("loaded")
        self.assertIn("测试报告.html", view.feedback)
        with patch(documents, return_value=str(base)):
            view.requestExport("csv")
        revision = view.exportRevision
        self.assertNotEqual(revision, old_revision)
        view.acceptExport(old_revision, QUrl.fromLocalFile(str(base / "stale.csv")))
        view.cancelExport(old_revision)
        self.assertEqual(view.exportRevision, revision)
        exports.export_csv.assert_not_called()
        target = base / "loaded.csv"
        dialog = next(dialog for dialog in self.window.findChildren(QObject, "historySaveDialog")
                      if dialog.property("revision") == view.exportRevision)
        self.assertEqual(dialog.property("selectedFile").toLocalFile(), target.as_posix())
        self.assertTrue(QMetaObject.invokeMethod(dialog, "accept"))
        self.wait_for_history(view)
        view.acceptExport(revision, QUrl.fromLocalFile(str(base / "second.csv")))
        exports.export_csv.assert_called_once_with("loaded", target.as_posix())
        view.requestExport("pdf")
        self.assertIn("未知导出格式", view.feedback)
        for url in ("https://example.invalid/result.json", "file://server/share/result.json",
                    "file:////server/share/result.json"):
            view.requestExport("json")
            view.acceptExport(view.exportRevision, QUrl(url))
            self.assertIn("请选择本机文件", view.feedback)
            self.app.processEvents()
        exports.export_json.assert_called_once()

    def test_history_curves_match_archived_values_and_keep_frequency_across_navigation(self):
        self.enter_mock_measurement()
        self.wizard.motionEnabled = False
        workspace = self.wizard.workspace
        workspace.navigate("visualization")
        self.assertEqual(workspace.stage, "visualization")
        view = workspace.history
        self.assertEqual(self.visible_control("frequencyLabel").property("text"), "未加载数据")
        # 空态不显示已加载文件名行（Widgets 基线也不渲染该元素）。
        empty_name = quick_control(self.window, "historyLoadedName")
        self.assertEqual(empty_name.property("text"), "")
        self.assertFalse(empty_name.isVisible())
        run_id = self.wizard.coordinator.current_run_id()
        samples = {
            "cable": CableLossMeasurementResult(run_id=run_id, points=(
                CableLossRow("3500 MHz", {"cable1": 2, "cable2": 3, "cable3": 4, "cable4": 5}),
                CableLossRow("2.40", {"cable1": 1}),
            )),
            "driver": DriverPowerMappingMeasurementResult(run_id=run_id, raw_points=(
                DriverMappingRawPoint(frequency_ghz="2400 MHz", source_power_dbm=-20, driver_output_power_dbm=-10),
                DriverMappingRawPoint(frequency_ghz="2400 MHz", source_power_dbm=-15, driver_output_power_dbm=-3),
            )),
            "amplifier": AmplifierMeasurementResult(run_id=run_id, frequencies=(
                AmplifierFrequencyResult(frequency_ghz="3.5", sweep_data={"input_power_dut": [-20], "gain": [11]}),
                AmplifierFrequencyResult(frequency_ghz="2400 MHz", compression_type="3dB", small_signal_gain_db=30,
                    sweep_data={"input_power_dut": [-20, -10], "output_power_dut": [10, 17],
                                "gain": [30, 27], "efficiency": [10, 20], "dc_power": [2, 3]}),
            )),
        }
        plot = view.plot
        for name, sample in samples.items():
            with self.subTest(name=name):
                view.history.query = SimpleNamespace(
                    list_results=lambda: [ResultFileDto(name, f"{name}.json", name, datetime(2026, 10, 1))],
                    load=lambda key: LoadedResultDto(key, f"{key}.json", sample),
                )
                view.openPicker()
                self.wait_for_history(view)
                view.select(0)
                view.loadSelected()
                self.wait_for_history(view)
                self.assertEqual(view.loadedName, f"{name}.json", view.errorText)
                self.click("saveAs")
                self.assertTrue(self.visible_control("saveJson").isEnabled())
                # 共享 HistoryActions.qml 的导出项与 Widgets 入口一致：始终可点，
                # 不适用格式由共享会话的导出入口拒绝并给出反馈。
                self.assertTrue(self.visible_control("saveCsv").isEnabled())
                self.assertTrue(self.visible_control("saveReport").isEnabled())
                if name != "amplifier":
                    view.requestExport("csv")
                    self.assertIn("只有功放测试结果支持", view.feedback)
                    # 报告副本也由共享会话拒绝，且不进入另存对话框。
                    view.requestExport("report")
                    self.assertIn("只有功放测试结果支持", view.feedback)
                    self.assertEqual(view.exportRevision, 0)
                QTest.keyClick(self.window, Qt.Key.Key_Escape)
                self.app.processEvents()
                self.visible_control("plotFrame")
                plot.flush_pending()
                axes = plot.figure.axes
                self.assertIn("2.4 GHz", self.visible_control("frequencyLabel").property("text"))
                if name == "cable":
                    self.assertEqual(len(axes), 4)
                    self.assertEqual(list(axes[0].lines[0].get_xdata()), [2.4, 3.5])
                    self.assertEqual(list(axes[0].lines[0].get_ydata()), [1, 2])
                    self.assertEqual(list(axes[0].lines[1].get_xdata()), [2.4])
                    self.assertFalse(axes[3].lines[1].get_visible())
                    self.assertIn("GHz", axes[0].get_xlabel())
                    for axis, expected in zip(axes[1:], (3, 4, 5), strict=True):
                        self.assertEqual(list(axis.lines[0].get_ydata()), [expected])
                        self.assertIn("dB", axis.get_ylabel())
                    plot.adapter.nextFrequency()
                    plot.flush_pending()
                    self.assertEqual(list(axes[3].lines[1].get_ydata()), [5])
                elif name == "driver":
                    self.assertEqual(len(axes), 2)
                    self.assertEqual(list(axes[0].lines[0].get_xdata()), [-20, -15])
                    self.assertEqual(list(axes[0].lines[0].get_ydata()), [-10, -3])
                    self.assertEqual(list(axes[1].lines[0].get_ydata()), [10, 12])
                    self.assertIn("dBm", axes[0].get_ylabel())
                    self.assertIn("(dB)", axes[1].get_ylabel())
                else:
                    self.assertEqual(len(axes), 4)
                    for axis, values, unit in zip(axes, ([10, 17], [30, 27], [10, 20], [2, 3]),
                                                  ("dBm", "dB", "%", "W"), strict=True):
                        self.assertEqual(list(axis.lines[0].get_ydata()), values)
                        self.assertIn(f"({unit})", axis.get_ylabel())
                    self.assertEqual(plot.target_bands(), compression_target_bands(30, "3dB"))
                    self.visible_control("measurementFrequency3.5")
                    plot.adapter.selectFrequency(3.5)
                    plot.flush_pending()
                    self.assertEqual(plot.target_bands(), ())
                    self.assertFalse(axes[2].lines[0].get_visible())
                    workspace.navigate("cable_loss")
                    workspace.navigate("visualization")
                    self.assertEqual(self.visible_control("frequencyLabel").property("text"), "3.5 GHz (2/2)")
        self.wait_for_history(view)
        view.openPicker()
        self.wait_for_history(view)
        view.select(0)
        def load_corrupt(_key):
            AmplifierFrequencyResult(frequency_ghz="2.4", sweep_data={"gain": [float("nan")]})
        view.history.query.load = load_corrupt
        view.loadSelected()
        self.wait_for_history(view)
        self.assertIn("加载历史结果失败", view.errorText,
                      (view.busy, view.history.loaded, view._generation, view._runner._generation))
        self.assertEqual(view.frequencyText, "3.5 GHz (2/2)")
        view.cancel()

    def test_switching_stages_during_measurement_preserves_worker_and_subscriptions(self):
        release = threading.Event()
        self.addCleanup(release.set)
        with patch("presentation.qt.measurement_worker_factories.simulation_sleep_fn", return_value=lambda _seconds: release.wait(15)):
            controller = self.enter_mock_measurement(motion=True)
            workspace = self.wizard.workspace
            self.click("startCableLoss")
            self.wait_for_wiring("路径 1")
            self.click("acceptWiring")
            worker = controller.current_worker
            self.assertIsNotNone(worker)
            workspace.navigate("visualization")
            self.assertEqual(workspace.stage, "visualization")
            # Widgets 的“加载测试数据”在测量运行中保持可用；是否真的打开选择器由
            # 共享会话的 actionsEnabled 拒绝，因此这里直接点一次并断言选择器未打开。
            self.assertTrue(self.visible_control("loadHistory").isEnabled())
            self.click("loadHistory")
            self.assertFalse(workspace.history.pickerOpen)
            for _ in range(3):
                workspace.navigate("amplifier")
                self.assertEqual(workspace.stage, "amplifier")
                self.assertEqual(quick_control(self.window, "measurementStageContent").opacity(), 1)
                self.click("cableLossReturn")
                self.assertEqual(workspace.stage, "amplifier")
                workspace.navigate("cable_loss")
            self.assertIs(controller.current_worker, worker)
            before = len(workspace.status.messages_list)
            controller.signals.message.emit("切页后公共日志")
            self.assertEqual(len(workspace.status.messages_list), before + 1)
            release.set()
            self.wait_for_wiring("路径 2")
            self.click("rejectWiring")
            # 停止收尾现在全部在 worker 内执行，包含持久化安全路径复核；慢盘上
            # 不能再用 GUI 同步收尾的 5 秒预算，等待的是真实终态而非固定睡眠。
            self.assertTrue(self._wait_for_background(lambda: not controller.is_busy, timeout_ms=15000))
            self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
            session = workspace.cable_loss_page
            self.assertTrue(session.result["frequencies"])
            self.assertTrue(session.resumeLoaded)
            self.assertEqual(session.controls.startText, "继续测量")
            metrics = session.result["metrics"]
            self.assertEqual(metrics[0]["value"], "2.392 dB")
            self.assertEqual(metrics[1]["value"], "—")
            self.assertEqual(metrics[3]["value"], "—")
            detail = session.resumeDetail
            self.assertEqual(detail["stage"], "cable_loss")
            self.assertEqual(detail["committedValidPoints"], 11)
            self.assertEqual(detail["plannedPointsTotal"], 22)
            self.assertEqual(detail["series"]["path2_x"], [])
            self.assertEqual(detail["series"]["path2_y"], [])
            self.assertEqual(len(detail["series"]["path1_x"]), 11)
            self.assertTrue(session.result["rows"])
            self.assertEqual(len(session.result["rows"]), 11)
            self.assertTrue(
                all(row[0] == "路径 1（path1）" for row in session.result["rows"])
            )
            # 不选档：原页勾选当前作用域确认后点击唯一主按钮继续，完成路径 2。
            resume = session.resume_session_obj
            scope_token = resume.confirmationScopeToken
            for field in list(resume.confirmationMap):
                self.assertTrue(
                    resume.setScopedConfirmation(scope_token, field, True)
                )
            self.click("startCableLoss")
            self.app.processEvents()
            self.wait_for_resume_worker(controller)
            outcome = session.resume_session_obj.view_model._last_safety_outcome
            self.assertIsNotNone(outcome)
            self.assertTrue(outcome.report.passed)
            self.assertTrue(outcome.measurement_started)
            self.assertTrue(outcome.measurement_completed)
            result = outcome.measurement_result
            self.assertIs(result.status, MeasurementStatus.COMPLETED)
            self.assertEqual(len(result.points), 11)
            for point in result.points:
                losses = point.cable_losses.to_mapping()
                self.assertTrue({"cable1", "cable2", "cable3", "cable4"} <= set(losses))
            archive_path = Path(result.result_reference["archive_path"])
            self.assertTrue(archive_path.is_file())
            self.assertEqual(
                len(list(archive_path.parent.glob("cable_loss_*.json"))), 1
            )
            # 运行控制台组件已删除：执行会话的运行标识与就绪状态直接查共享会话，
            # 不再经由页面发布的控制台快照。
            session_state = self.wizard.coordinator.measurement_session
            self.assertFalse(session_state.measurement_session_ready())
            run_id = session_state.current_run_id()
            self.click("cableLossReturn")
            self.click("configurationFinalize")
            self.assertEqual(session_state.current_run_id(), run_id)
            self.assertTrue(session_state.measurement_session_ready())

    def _mock_cable_loss_baseline(self):
        """在不中断的同输入 Mock 运行上记录完整读序列、已提交点集与正式结果。"""
        from app.gui_runtime import create_cable_loss_measurement, open_resume_store
        from app.qt_composition import build_runtime_factories
        from application.configuration_authoring import (
            ConfigurationAuthoringService,
            ConfigurationEditingDocument,
        )
        from application.dto.measurement_results import MeasurementType
        from application.inputs.mock_scenario import load_mock_scenario
        from application.mock_configuration_matcher import MockConfigurationMatcher
        from infrastructure.filesystem.paths import DEFAULT_MOCK_DATA_PATHS
        from presentation.qt.simulated_run import SimulatedRunContext

        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        paths = PathService(Path(temporary.name) / "baseline")
        raw = json.loads(
            (Path(__file__).resolve().parents[2] / "config.mock.json").read_text(
                encoding="utf-8"
            )
        )
        candidate = ConfigurationAuthoringService().author_document(
            ConfigurationEditingDocument.from_mapping(raw)
        )
        scenarios = tuple(
            load_mock_scenario(
                DEFAULT_MOCK_DATA_PATHS.require_scenario_path_for(kind.value),
                expected_measurement_type=kind,
            )
            for kind in (MeasurementType.CABLE_LOSS,)
        )
        match = MockConfigurationMatcher(scenarios).match("Mock", candidate)
        factories = build_runtime_factories(paths, simulation_time_scale=10_000.0)
        assembly = factories.simulation_preparation.prepare(
            candidate, match, mock_paths=DEFAULT_MOCK_DATA_PATHS, paths=paths
        )
        context = SimulatedRunContext.from_assembly(
            assembly, port_factory=factories.simulation_port
        )
        context.port.activate(MeasurementType.CABLE_LOSS)
        reads = []
        original_read = context.port.measure_power_with_average

        def logged_read():
            index = int(context.port.cable_index)
            frequency = getattr(context.port, "_frequency_ghz", None)
            value = original_read()
            reads.append(
                (
                    index,
                    float(frequency) if frequency is not None else None,
                    float(value),
                )
            )
            return value

        context.port.measure_power_with_average = logged_read
        use_case = create_cable_loss_measurement(
            prepared_run=assembly.prepared_run,
            enable_resume_archive=True,
            paths=assembly.paths,
            measurement_port=context.port,
            sleep_fn=lambda _seconds: None,
        )
        use_case.measure_all_frequencies()
        result = use_case.continue_to_step2(confirmed_path="path2")
        run_id = assembly.prepared_run.run_id
        sid = f"{run_id}:cable_loss"
        store = open_resume_store(
            assembly.run_repository, run_id, read_only=True, create_schema=False
        )
        return {
            "reads": reads,
            "points": self._cable_point_set(store, sid),
            "result": result,
            "losses": result.cable_losses(),
        }

    @staticmethod
    def _cable_point_set(store, sid):
        detail = store.load_task(sid)
        rows = []
        for item in detail.points:
            if item.point.kind != "target" or not item.is_counted_valid_point:
                continue
            rows.append(
                (
                    item.point.path,
                    round(float(item.point.frequency_ghz), 6),
                    round(float(item.values["loss_db"]), 6),
                    round(float(item.values["raw_dbm"]), 6),
                )
            )
        return tuple(sorted(rows))

    @staticmethod
    def _archive_fingerprint(store, sid):
        summary = store.read_summary(sid)
        progress = store.read_progress(sid)
        detail = store.load_task(sid)
        return (
            summary.delivery_status,
            summary.resume_state,
            progress,
            tuple(
                (item.attempt_id, item.outcome, item.ended_at, item.interruption.kind if item.interruption else None)
                for item in detail.attempts
            ),
            tuple(
                (item.attempt_id, item.start_position.path, item.start_position.frequency_ghz)
                for item in detail.recoveries
            ),
            tuple(
                (
                    item.point.path,
                    round(float(item.point.frequency_ghz), 6),
                    item.is_counted_valid_point,
                )
                for item in detail.points
            ),
            tuple(store.read_publish_intents(sid)),
        )

    def test_mock_page_stop_read_failure_repeated_interruption_and_baseline_parity(self):
        from app.gui_runtime import open_resume_store
        from application.errors import PowerCommunicationError, ProtocolError
        from instrument.simulation_port import SimulationRunPort

        baseline = self._mock_cable_loss_baseline()
        expected_reads = baseline["reads"]
        self.assertEqual([item[0] for item in expected_reads], list(range(22)))

        blocked = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        sleep_calls = {"n": 0}

        def gated_sleep(_seconds):
            sleep_calls["n"] += 1
            if sleep_calls["n"] == 3:
                blocked.set()
                self.assertTrue(release.wait(15), "测试未释放第 3 个点等待阻塞")

        with patch(
            "presentation.qt.measurement_worker_factories.simulation_sleep_fn",
            return_value=gated_sleep,
        ):
            controller = self.enter_mock_measurement(motion=False)
            workspace = self.wizard.workspace
            coordinator = self.wizard.coordinator
            run = coordinator.prepared_run
            run_id = run.run_id
            sid = f"{run_id}:cable_loss"
            services = coordinator.resume_services
            port = coordinator.simulated_run.port
            session = workspace.cable_loss_page
            self.assertTrue(
                Path(run.run_directory).is_relative_to(
                    coordinator.paths.simulation_resume_runs_root
                ),
                run.run_directory,
            )

            # 第 1 段：执行中阻塞在第 3 个读数前的等待，实际点击停止按钮并快速补点两次。
            phase1_reads = []
            original_read = port.measure_power_with_average

            def gated_read():
                index = int(port.cable_index)
                frequency = getattr(port, "_frequency_ghz", None)
                value = original_read()
                phase1_reads.append(
                    (index, float(frequency) if frequency is not None else None, float(value))
                )
                return value

            port.measure_power_with_average = gated_read
            self.click("startCableLoss")
            self.wait_for_wiring("路径 1")
            self.click("acceptWiring")
            self.assertTrue(blocked.wait(5), "线损 worker 未执行到第 3 个点")
            self.assertTrue(controller.is_busy)
            worker = controller.current_worker
            self.assertIsNotNone(worker)
            # 快速连续点击停止，并在收尾中尝试点击开始：不得产生第二个 worker/请求。
            click_quick_control(self.window, "stopCableLoss")
            click_quick_control(self.window, "stopCableLoss")
            self.app.processEvents()
            click_quick_control(self.window, "startCableLoss")
            self.app.processEvents()
            self.assertIs(controller.current_worker, worker)
            self.assertEqual(len(phase1_reads), 2)
            release.set()
            self.assertTrue(
                self._wait_for_background(lambda: not controller.is_busy, timeout_ms=15000)
            )
            self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
            self.assertIsNone(controller.current_worker)
            self.assertTrue(session.resumeLoaded)
            self.assertEqual(session.controls.startText, "继续测量")
            self.assertEqual(phase1_reads, expected_reads[:2])
            store = open_resume_store(
                run.run_repository, run_id, read_only=True, create_schema=False
            )
            progress = store.read_progress(sid)
            self.assertEqual(progress.committed_valid_points, 2)
            self.assertEqual(session.resumeDetail["committedValidPoints"], 2)
            self.assertEqual(session.resumeDetail["currentFrequencyGhz"], expected_reads[2][1])
            self.assertEqual(self._archive_fingerprint(store, sid)[3][0][1].value, "stopped")
            settlement = coordinator.last_terminal_settlement()
            self.assertIsNotNone(settlement)
            self.assertEqual(settlement.gaps(), ())
            self.assertTrue(settlement.thread_exited)
            self.assertTrue(settlement.port_released)
            self.assertIsNone(coordinator.instrument_ctrl)
            self.assertFalse(
                list(self.wizard.coordinator.paths.simulation_resume_paths.cable_loss_results_dir.glob("*.json"))
            )

            frozen_before_failed_reconnect = self._archive_fingerprint(store, sid)
            resumed_reads = []
            attempted_reads = []
            failure_index = 5
            original_class_read = SimulationRunPort.measure_power_with_average
            fail_reads = {"enabled": False}

            def scoped_read(port_self):
                index = int(port_self.cable_index)
                frequency = getattr(port_self, "_frequency_ghz", None)
                if fail_reads["enabled"] and index == failure_index:
                    attempted_reads.append(
                        (
                            index,
                            float(frequency) if frequency is not None else None,
                        )
                    )
                    raise PowerCommunicationError(
                        "SA1/GPIB", ProtocolError("注入模拟读数故障")
                    )
                value = original_class_read(port_self)
                resumed_reads.append(
                    (index, float(frequency) if frequency is not None else None, float(value))
                )
                return value

            # 模拟重连/端口重建失败：保留原任务与存档，零读数且不得产生新结果。
            resume = session.resume_session_obj
            token = resume.confirmationScopeToken
            for field in list(resume.confirmationMap):
                self.assertTrue(resume.setScopedConfirmation(token, field, True))
            with patch.object(SimulationRunPort, "measure_power_with_average", scoped_read):
                with patch.object(
                    SimulationRunPort,
                    "activate",
                    side_effect=RuntimeError("注入仿真重连失败"),
                ):
                    self.click("startCableLoss")
                    self.app.processEvents()
                    self.wait_for_resume_worker(controller)
                self.assertEqual(resumed_reads, [])
                self.assertEqual(attempted_reads, [])
                self.assertEqual(
                    self._archive_fingerprint(store, sid), frozen_before_failed_reconnect
                )
                self.assertTrue(session.resumeLoaded)
                self.assertEqual(session.resumeDetail["committedValidPoints"], 2)
                self.assertTrue(session.resumeLastError)

                # 第 2 段：恢复后在同一真实页继续，读到第 6 个绝对下标前注入读数故障；
                # 失败读数不计入进度，页面必须刷新到最新 SQLite 进度 5。
                fail_reads["enabled"] = True
                resume = session.resume_session_obj
                token = resume.confirmationScopeToken
                for field in list(resume.confirmationMap):
                    self.assertTrue(resume.setScopedConfirmation(token, field, True))
                self.click("startCableLoss")
                self.app.processEvents()
                self.wait_for_resume_worker(controller)
            self.assertEqual(
                [item[0] for item in resumed_reads], [2, 3, 4], "失败点之前已提交读数应来自下标 2、3、4"
            )
            self.assertEqual(attempted_reads, [(5, expected_reads[5][1])])
            progress2 = store.read_progress(sid)
            self.assertEqual(progress2.committed_valid_points, 5)
            self.assertEqual(session.resumeDetail["committedValidPoints"], 5)
            self.assertEqual(session.resumeDetail["currentFrequencyGhz"], expected_reads[5][1])
            self.assertTrue(session.resumeLoaded)
            self.assertFalse(
                list(self.wizard.coordinator.paths.simulation_resume_paths.cable_loss_results_dir.glob("*.json"))
            )

            # 第 2b 段：续测 worker 运行期间由真实停止按钮再次停止；仍在 worker 内
            # 提取停止报告与清理事实，原页按末次提交进度刷新且不产生新读数。
            stop_seen = threading.Event()
            original_set_frequency = SimulationRunPort.set_frequency

            def stop_point_set_frequency(port_self, frequency):
                stop_seen.set()
                return original_set_frequency(port_self, frequency)

            resume = session.resume_session_obj
            token = resume.confirmationScopeToken
            for field in list(resume.confirmationMap):
                self.assertTrue(resume.setScopedConfirmation(token, field, True))
            with patch.object(SimulationRunPort, "set_frequency", stop_point_set_frequency):
                self.click("startCableLoss")
                self.app.processEvents()
                self.assertTrue(stop_seen.wait(5), "续测 worker 未进入频点配置")
                click_quick_control(self.window, "stopCableLoss")
                self.app.processEvents()
                self.wait_for_resume_worker(controller)
            self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
            self.assertEqual([item[0] for item in resumed_reads], [2, 3, 4])
            self.assertEqual(attempted_reads, [(5, expected_reads[5][1])])
            progress_stop = store.read_progress(sid)
            self.assertEqual(progress_stop.committed_valid_points, 5)
            self.assertEqual(session.resumeDetail["committedValidPoints"], 5)
            self.assertTrue(session.resumeLoaded)
            stop_settlement = coordinator.last_terminal_settlement()
            self.assertIsNotNone(stop_settlement)
            self.assertEqual(stop_settlement.gaps(), ())
            self.assertTrue(stop_settlement.thread_exited)
            self.assertTrue(stop_settlement.port_released)
            stop_attempt = store.load_task(sid).attempts[-1]
            self.assertEqual(stop_attempt.outcome.value, "stopped")
            self.assertIsNotNone(stop_attempt.interruption)
            self.assertEqual(stop_attempt.interruption.kind.value, "manual_stop")

            # 第 3 段：再次原页继续直至完成，完整读序列与不中断基准逐项一致，只发布一次。
            fail_reads["enabled"] = False
            resume = session.resume_session_obj
            token = resume.confirmationScopeToken
            for field in list(resume.confirmationMap):
                self.assertTrue(resume.setScopedConfirmation(token, field, True))
            with patch.object(SimulationRunPort, "measure_power_with_average", scoped_read):
                self.click("startCableLoss")
                self.app.processEvents()
                self.wait_for_resume_worker(controller)
            self.assertEqual(resumed_reads, expected_reads[2:])
            self.assertEqual(phase1_reads + resumed_reads, expected_reads)
            outcome = resume.view_model._last_safety_outcome
            self.assertIsNotNone(outcome)
            self.assertTrue(outcome.report.passed)
            self.assertTrue(outcome.measurement_started)
            self.assertTrue(outcome.measurement_completed)
            final_result = outcome.measurement_result
            self.assertIs(final_result.status, MeasurementStatus.COMPLETED)
            self.assertEqual(final_result.points, baseline["result"].points)
            self.assertEqual(final_result.cable_losses(), baseline["losses"])
            self.assertEqual(self._cable_point_set(store, sid), baseline["points"])
            final_summary = store.read_summary(sid)
            self.assertEqual(final_summary.delivery_status.value, "DELIVERED")
            self.assertEqual(final_summary.progress.committed_valid_points, 22)
            final_files = list(
                self.wizard.coordinator.paths.simulation_resume_paths.cable_loss_results_dir.glob(
                    "cable_loss_*.json"
                )
            )
            self.assertEqual(len(final_files), 1)
            self.assertFalse(session.resumeLoaded, "成功交付后必须退出续测加载态")
            self.assertNotEqual(session.controls.startText, "继续测量")
            self.assertNotIn(sid, {item.stage_task_id for item in resume.items})

    def test_mock_page_unconfirmed_path2_blocks_reads_until_confirmed_then_publishes_once(self):
        from app.gui_runtime import open_resume_store
        from instrument.simulation_port import SimulationRunPort

        with patch(
            "presentation.qt.measurement_worker_factories.simulation_sleep_fn",
            return_value=lambda _seconds: None,
        ):
            controller = self.enter_mock_measurement(motion=False)
            workspace = self.wizard.workspace
            coordinator = self.wizard.coordinator
            run = coordinator.prepared_run
            run_id = run.run_id
            sid = f"{run_id}:cable_loss"
            session = workspace.cable_loss_page

            self.click("startCableLoss")
            self.wait_for_wiring("路径 1")
            self.click("acceptWiring")
            self.wait_for_wiring("路径 2")
            self.click("rejectWiring")
            self.assertTrue(
                self._wait_for_background(lambda: not controller.is_busy, timeout_ms=15000)
            )
            self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
            port = coordinator.simulated_run.port
            self.assertEqual(int(port.cable_index), 11)
            store = open_resume_store(
                run.run_repository, run_id, read_only=True, create_schema=False
            )
            self.assertEqual(store.read_progress(sid).committed_valid_points, 11)
            self.assertTrue(session.resumeLoaded)
            self.assertEqual(session.resumeDetail["committedValidPoints"], 11)
            results_dir = coordinator.paths.simulation_resume_paths.cable_loss_results_dir
            self.assertFalse(list(results_dir.glob("cable_loss_*.json")))

            resumed_reads = []
            original_read = SimulationRunPort.measure_power_with_average

            def counted_read(port_self):
                resumed_reads.append(int(port_self.cable_index))
                return original_read(port_self)

            resume = session.resume_session_obj
            token = resume.confirmationScopeToken
            self.assertIn("path2_confirmed", list(resume.confirmationMap))
            for field in list(resume.confirmationMap):
                if field == "path2_confirmed":
                    self.assertFalse(resume.confirmationValue(field))
                    continue
                self.assertTrue(resume.setScopedConfirmation(token, field, True))

            with patch.object(SimulationRunPort, "measure_power_with_average", counted_read):
                # 其余确认全部勾选但唯独未确认路径 2：不得产生任何路径 2 读数或推进进度。
                self.click("startCableLoss")
                self.app.processEvents()
                self.wait_for_resume_worker(controller)
                self.assertEqual(resumed_reads, [], "未确认路径 2 不得读取任何频点")
                self.assertEqual(int(port.cable_index), 11)
                self.assertEqual(store.read_progress(sid).committed_valid_points, 11)
                self.assertEqual(session.resumeDetail["committedValidPoints"], 11)
                self.assertTrue(session.resumeLoaded)
                self.assertFalse(
                    list(results_dir.glob("cable_loss_*.json")),
                    "未确认路径 2 不得生成正式结果",
                )
                # 补齐路径 2 确认后在同一真实页面继续，从下标 11 读完路径 2 并只发布一次。
                resume = session.resume_session_obj
                token = resume.confirmationScopeToken
                for field in list(resume.confirmationMap):
                    self.assertTrue(resume.setScopedConfirmation(token, field, True))
                self.click("startCableLoss")
                self.app.processEvents()
                self.wait_for_resume_worker(controller)

            self.assertEqual(resumed_reads, list(range(11, 22)))
            outcome = resume.view_model._last_safety_outcome
            self.assertIsNotNone(outcome)
            self.assertTrue(outcome.report.passed)
            self.assertTrue(outcome.measurement_started)
            self.assertTrue(outcome.measurement_completed)
            result = outcome.measurement_result
            self.assertIs(result.status, MeasurementStatus.COMPLETED)
            self.assertEqual(len(result.points), 11)
            self.assertEqual(store.read_summary(sid).delivery_status.value, "DELIVERED")
            self.assertEqual(store.read_progress(sid).committed_valid_points, 22)
            self.assertEqual(len(list(results_dir.glob("cable_loss_*.json"))), 1)
            self.assertFalse(session.resumeLoaded, "成功交付后必须退出续测加载态")
            self.assertNotEqual(session.controls.startText, "继续测量")
            self.assertNotIn(sid, {item.stage_task_id for item in resume.items})

    def test_mock_page_resume_cleanup_failure_blocks_until_explicit_cleanup_confirmed(self):
        from app.gui_runtime import open_resume_store
        from application.errors import PowerCommunicationError, ProtocolError
        from instrument.simulation_port import SimulationRunPort
        from presentation.qt.run_flow_state import RunFlowState

        with patch(
            "presentation.qt.measurement_worker_factories.simulation_sleep_fn",
            return_value=lambda _seconds: None,
        ):
            controller = self.enter_mock_measurement(motion=False)
            workspace = self.wizard.workspace
            coordinator = self.wizard.coordinator
            run = coordinator.prepared_run
            run_id = run.run_id
            sid = f"{run_id}:cable_loss"
            session = workspace.cable_loss_page

            self.click("startCableLoss")
            self.wait_for_wiring("路径 1")
            self.click("acceptWiring")
            self.wait_for_wiring("路径 2")
            self.click("rejectWiring")
            self.assertTrue(
                self._wait_for_background(lambda: not controller.is_busy, timeout_ms=15000)
            )
            self.assertTrue(session.resumeLoaded)
            store = open_resume_store(
                run.run_repository, run_id, read_only=True, create_schema=False
            )
            self.assertEqual(store.read_progress(sid).committed_valid_points, 11)

            attempted_reads = []
            resumed_ports = []
            original_read = SimulationRunPort.measure_power_with_average
            original_close = SimulationRunPort.close_all
            fail_close = {"enabled": False}

            def fault_read(port_self):
                index = int(port_self.cable_index)
                if index == 11:
                    attempted_reads.append(index)
                    raise PowerCommunicationError(
                        "SA1/GPIB", ProtocolError("注入续测读数故障")
                    )
                return original_read(port_self)

            def failing_close(port_self, *, close_rf=False, timeout_s=30.0):
                if fail_close["enabled"]:
                    if not any(item is port_self for item in resumed_ports):
                        resumed_ports.append(port_self)
                    return [RuntimeError("注入端口关闭失败")]
                return original_close(port_self, close_rf=close_rf, timeout_s=timeout_s)

            resume = session.resume_session_obj
            token = resume.confirmationScopeToken
            self.assertIn("path2_confirmed", list(resume.confirmationMap))
            for field in list(resume.confirmationMap):
                self.assertTrue(resume.setScopedConfirmation(token, field, True))

            fail_close["enabled"] = True
            with patch.object(SimulationRunPort, "measure_power_with_average", fault_read), \
                 patch.object(SimulationRunPort, "close_all", failing_close):
                self.click("startCableLoss")
                self.app.processEvents()
                self.wait_for_resume_worker(controller)

            self.assertEqual(attempted_reads, [11], "失败读数不得计为有效读数")
            self.assertEqual(store.read_progress(sid).committed_valid_points, 11)
            settlement = coordinator.last_terminal_settlement()
            self.assertIsNotNone(settlement)
            self.assertTrue(session.terminalBlocked, "清理失败必须锁住原页")
            self.assertIn("清理", session.terminalBlockMessage)
            self.assertIn("端口", session.terminalBlockMessage)
            self.assertTrue(session.resumeLoaded)
            self.assertIs(
                coordinator.state,
                RunFlowState.MANUAL_CLEANUP_REQUIRED,
                {
                    "gaps": settlement.gaps(),
                    "unreleased": coordinator.has_unreleased_ports(),
                    "message": session.terminalBlockMessage,
                    "fact": settlement.fact,
                },
            )
            self.assertTrue(coordinator.has_unreleased_ports(), settlement.gaps())
            self.assertFalse(settlement.port_released)
            self.assertTrue(
                any("清理" in gap or "端口" in gap for gap in settlement.gaps()),
                settlement.gaps(),
            )
            self.assertEqual(len(resumed_ports), 1)
            self.assertFalse(getattr(resumed_ports[0], "closed", False))

            # 阻断期间再次点击主按钮不得重连端口或产生任何读数。
            resumed_reads = []
            with patch.object(
                SimulationRunPort,
                "activate",
                side_effect=AssertionError("终态阻断期间不得重连端口"),
            ):
                self.click("startCableLoss")
                self.app.processEvents()
            self.assertEqual(resumed_reads, [])
            self.assertEqual(attempted_reads, [11])
            self.assertTrue(session.terminalBlocked)
            self.assertEqual(store.read_progress(sid).committed_valid_points, 11)

            # 仅当显式重试清理真正关闭端口后才解除阻断并恢复原任务可继续。
            fail_close["enabled"] = False
            self.assertTrue(session.retry_terminal_cleanup())
            self.assertFalse(session.terminalBlocked)
            self.assertFalse(coordinator.has_unreleased_ports())
            self.assertIsNot(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self.assertTrue(getattr(resumed_ports[0], "closed", False))
            self.assertTrue(session.resumeLoaded)
            self.assertEqual(store.read_progress(sid).committed_valid_points, 11)

    def enter_mock_measurement(self, *, bundled_data=True, motion=False):
        self.wizard.motionEnabled = motion
        coordinator = self.wizard.coordinator
        if bundled_data:
            coordinator._mock_paths = MockDataPathService(Path(__file__).resolve().parents[2])
        self.click("welcomeLoadSnapshot")
        index = next(i for i, entry in enumerate(self.wizard.snapshots.entries) if entry["name"] == "Mock")
        self.click(f"snapshotRow{index}")
        self.click("snapshotLoad")
        self.wizard.test.request("finalize")
        self.assertEqual(self.wizard.page, "cable_loss", self.wizard.message)
        self.app.processEvents()
        return coordinator.controller

    def install_no_driver_readings(self, root, configuration):
        source = Path(__file__).resolve().parents[2] / "mock_data"
        shutil.copytree(source, root / "mock_data")
        for stage in ("cable_loss", "driver_mapping", "amplifier"):
            folder = root / "mock_data" / stage
            scenario_path = folder / "scenario.json"
            scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
            scenario["source_config"]["driver_enabled"] = False
            scenario["source_config"]["driver_estimated_gain_db"] = configuration["driver_mode"]["estimated_gain_db"]
            scenario["source_config"]["driver_max_input_power_dbm"] = configuration["driver_mode"]["max_input_power"]
            scenario_path.write_text(json.dumps(scenario, ensure_ascii=False), encoding="utf-8")
            readings_path = folder / "readings.json"
            readings = json.loads(readings_path.read_text(encoding="utf-8"))
            readings["source"]["scenario_sha256"] = canonical_file_sha256(scenario_path)
            if stage == "amplifier":
                readings["source"].update(driver_mapping_result=None, driver_mapping_sha256=None)
                # Direct drive uses a different source-power range. Supply synthetic
                # readings with a linear region followed by compression in that range.
                for bucket in readings["payload"]["frequencies"].values():
                    point = bucket["points"][0]
                    bucket["points"] = [dict(point, sg_power_dbm=power, raw_output_dbm=output)
                                        for power, output in ((-30, -43), (0, -13), (10, -16))]
            readings_path.write_text(json.dumps(readings, ensure_ascii=False), encoding="utf-8")

    def run_no_driver_mock_path(self):
        wizard = self.wizard
        coordinator = wizard.coordinator
        paths = coordinator.paths
        wizard.motionEnabled = False
        self.wait_for_page("welcome")
        self.install_scripted_discovery()
        self.configure_new_no_driver_run()
        fields = wizard.test.fields
        self.click("configurationSave")
        wizard.snapshot_name.submit("Mock")
        snapshot = coordinator.last_configuration_snapshot
        self.assertIsNotNone(snapshot, wizard.message)
        self.assertEqual(snapshot.rack_slots, {"DP8B1519": 0})
        self.install_no_driver_readings(paths.project_root, coordinator.config)
        wizard.returnToWelcome()
        self.wait_for_page("welcome")
        self.click("welcomeLoadSnapshot")
        index = next(i for i, row in enumerate(wizard.snapshots.entries) if row["name"] == "Mock")
        self.assertNotEqual(wizard.snapshots.entries[index]["savedAt"], "项目内置模板")
        self.click(f"snapshotRow{index}")
        self.click("snapshotLoad")
        self.wait_for_page("test")
        self.assertEqual(wizard.test.fields, fields)
        self.assertEqual(wizard.rack.slots().get("DP8B1519"), snapshot.rack_slots["DP8B1519"])
        self.assertFalse(wizard.test.state["driver"])

        self.click("configurationFinalize")
        self.wait_for_page("cable_loss")
        run = coordinator.prepared_run
        controller = coordinator.controller
        port = coordinator.instrument_ctrl
        self.assertTrue(run.run_directory.is_relative_to(paths.simulation_resume_runs_root))
        workspace = wizard.workspace
        self.assertFalse(self.visible_control("stage_driver_mapping").isEnabled())
        cable = self.run_cable_loss(controller)
        self.click("stage_amplifier")
        self.wait_for_page("amplifier")
        self.assertEqual(workspace.amplifier_page.cable_loss_selection.path,
                         cable.result_reference["archive_path"])
        self.assertIsNone(workspace.amplifier_page.driver_mapping_selection)
        self.click("startCableLoss")
        self.wait_for_wiring("主功放")
        self.click("acceptWiring")
        amplifier = self.finish_measurement(controller, timeout_ms=60000)

        self.click("stage_visualization")
        self.wait_for_page("visualization")
        view = workspace.history
        self.wait_for_history(view, timeout_ms=60000)
        self.click("loadHistory")
        self.wait_for_history(view, timeout_ms=60000)
        cable_path = Path(cable.result_reference["archive_path"])
        amplifier_path = Path(amplifier.result_reference["archive_path"])
        self.assertCountEqual([row["filename"] for row in view.rows],
                              [cable_path.name, amplifier_path.name])
        index = next(i for i, row in enumerate(view.rows) if row["filename"] == amplifier_path.name)
        self.click(f"historyRow{index}")
        self.click("historyLoad")
        self.wait_for_history(view, timeout_ms=60000)
        self.assertEqual(view.history.loaded.result.measurement_id, amplifier.measurement_id)
        self.assertEqual(self.visible_control("historyLoadedName").property("text"), amplifier_path.name)
        with patch("presentation.qt.quick.history_session.QDesktopServices.openUrl", return_value=True) as open_url:
            report_loc = view._reports.report_for_result(view.history.loaded.result_id)
            self.assertIs(report_loc.state, ResultReportState.AVAILABLE, report_loc.reason)
            self.assertIsNotNone(report_loc.location)
            report_path = Path(report_loc.location)
            expected_manifest_report = Path(run.run_directory) / "artifacts" / "amplifier_report.html"
            self.assertEqual(report_path.resolve(), expected_manifest_report.resolve())
            self.click("openReport")
            self.wait_for_history(view, timeout_ms=60000)
            open_url.assert_called_once_with(QUrl.fromLocalFile(str(report_path)))
        self.assertEqual(coordinator.gui_data_service.results.list_results(), [])
        archive = self.check_no_driver_archive(run, paths, cable_path, amplifier_path, amplifier, report_path)
        artifact_hashes = self.stage_archive_hashes(paths)

        self.assertFalse(port.closed)
        self.window.close()
        self.assertTrue(wait_for_quick(lambda: not self.window.isVisible(), 5000), wizard.message)
        cleanup = {
            "port_closed": port.closed,
            "port_detached": coordinator.instrument_ctrl is None,
            "no_unreleased_ports": not coordinator.has_unreleased_ports(),
            "no_connection_worker": not coordinator.has_instrument_worker(),
            "no_measurement_worker": not controller.is_busy and controller.current_worker is None,
            "no_discovery_worker": wizard.discovery.worker is None,
            "history_closed": view._closed and not view.busy,
        }
        self.assertTrue(all(cleanup.values()), cleanup)
        self.assertEqual(self.stage_archive_hashes(paths), artifact_hashes)
        self.assertEqual(self.check_no_driver_archive(run, paths, cable_path, amplifier_path, amplifier, report_path),
                         archive)
        return dict(archive, cleanup=cleanup, history_count=2)

    def check_no_driver_archive(self, run, paths, cable_path, amplifier_path, amplifier, report_path):
        manifest = run.run_repository.verify_manifest_files(run.run_id)
        self.assertIs(manifest.status, RunStatus.COMPLETED)
        statuses = {name: stage.status.value for name, stage in manifest.stages.items()}
        self.assertEqual(statuses, {"cable_loss": "completed", "driver_mapping": "skipped", "amplifier": "completed"})
        self.assertIsNone(manifest.stages["driver_mapping"].result)
        events = FileCleanupEvents(paths.simulation_resume_runs_root).list_cleanup(run_id=run.run_id)
        stage_cleanup = sorted((event.stage, event.cleanup.state.value) for event in events)
        self.assertEqual(stage_cleanup, [("amplifier", "succeeded"), ("cable_loss", "succeeded")])
        losses = json.loads(cable_path.read_text(encoding="utf-8"))["cable_losses"]
        self.assertTrue(losses)
        for profile in losses.values():
            self.assertNotIn("cable3", profile)
            self.assertAlmostEqual(profile["cable4"], profile["total_path2"] - profile["total_path1"])
        # S4.2/S4.3：权威 CSV/报告位于运行目录 manifest 登记的 artifacts/ 下，阶段目录无 sidecar。
        manifest_full = run.run_repository.load_manifest(run.run_id)
        csv_rec = manifest_full.find_artifact(ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH)
        self.assertIsNotNone(csv_rec)
        self.assertIs(csv_rec.status, ArtifactStatus.COMPLETED)
        csv_path = Path(run.run_repository.verify_artifact(run.run_id, csv_rec))
        self.assertEqual(csv_path.resolve(), (Path(run.run_directory) / "artifacts" / "amplifier.csv").resolve())
        self.assertEqual(csv_path.parent, report_path.parent)
        with csv_path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertTrue(rows)
        self.assertEqual(len(rows), len(amplifier.report_rows()))
        for actual, expected in zip(rows, amplifier.report_rows()):
            for key, value in expected.items():
                self.assertAlmostEqual(float(actual[key]), float(value))

        html = report_path.read_text(encoding="utf-8")
        self.assertIn(f'href="{csv_path.name}"', html)
        images = re.findall(r'<img src="([^"]+)"', html)
        expected_plots = (
            "p_in_vs_p_out", "p_out_vs_gain", "p_out_vs_efficiency", "p_out_vs_eff_gain_combined",
            "freq_vs_sat_efficiency", "freq_vs_sat_pout_gain", "freq_vs_all_sat_metrics",
        )
        self.assertCountEqual(
            [name.split(".", 1)[0] for name in images],
            [f"{csv_path.stem}_{plot}" for plot in expected_plots],
        )
        for image in images:
            self.assertTrue((report_path.parent / image).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"), image)

        stage_root = paths.simulation_resume_paths.test_results_dir
        files = {path.relative_to(stage_root).as_posix() for path in stage_root.rglob("*") if path.is_file()}
        self.assertFalse(list(stage_root.rglob("*.csv")), "阶段目录不得生成 CSV sidecar")
        self.assertFalse(list(stage_root.rglob("*_report.html")), "阶段目录不得生成报告 sidecar")
        artifacts = [cable_path, amplifier_path]
        self.assertEqual(files, {path.relative_to(stage_root).as_posix() for path in artifacts})
        run_files = sorted(path.relative_to(run.run_directory).as_posix()
                           for path in run.run_directory.rglob("*") if path.is_file())
        artifact_names = sorted(name.replace(cable_path.stem, "<cable-id>").replace(
            amplifier_path.stem, "<amplifier-id>") for name in files)
        return {"stages": statuses, "stage_cleanup": stage_cleanup, "cable_losses": losses, "amplifier_csv": rows,
                "stage_files": artifact_names, "run_files": run_files}

    @staticmethod
    def stage_archive_hashes(paths):
        root = paths.simulation_resume_paths.test_results_dir
        return {path.relative_to(root).as_posix(): sha256(path.read_bytes()).hexdigest()
                for path in root.rglob("*") if path.is_file()}

    def test_no_driver_simulation_archives_completed_results_without_exposing_stopped_results(self):
        wizard = self.wizard
        wizard.motionEnabled = False
        coordinator = wizard.coordinator
        root = coordinator.paths.project_root
        # Start a new configuration with the bundled test grid, then save it as a
        # Mock snapshot matched by the test-only direct-drive readings.
        shutil.copy2(root / "config.mock.json", coordinator.paths.config_file)
        self.install_scripted_discovery()
        self.configure_new_no_driver_run()
        self.click("configurationSave")
        wizard.snapshot_name.submit("Mock")
        snapshot = coordinator.last_configuration_snapshot
        self.assertIsNotNone(snapshot, (wizard.message, wizard.test.state["error"]))
        self.install_no_driver_readings(root, coordinator.config)
        wizard.returnToWelcome()
        with (patch("presentation.qt.measurement_worker_factories.simulation_sleep_fn", return_value=lambda _seconds: None),
              patch("infrastructure.persistence.stage_artifact_repository._default_report_plots", return_value=({}, ())),
              patch.object(coordinator._instrument_workers, "_connection_worker_factory", side_effect=AssertionError("仿真不得连接仪器"))):
            controller = self.enter_mock_measurement(bundled_data=False)
            run = coordinator.prepared_run
            self.assertTrue(run.run_directory.is_relative_to(coordinator.paths.simulation_resume_runs_root))
            workspace = wizard.workspace
            workspace.navigate("driver_mapping")
            self.assertEqual(workspace.stage, "cable_loss")
            with patch.object(workspace.wiring, "open", wraps=workspace.wiring.open) as open_wiring:
                self.click("viewCableDiagram")
                self.assertFalse(self.wait_for_wiring("连接图").confirmation)
                self.assertEqual(open_wiring.call_args.args[0], "cable_loss_paths_no_driver")
                self.click("rejectWiring")
                self.click("startCableLoss")
                self.wait_for_wiring("路径 1")
                self.click("acceptWiring")
                self.wait_for_wiring("路径 2")
                self.assertEqual(open_wiring.call_args.args[0], "cable_loss_path2_no_driver")
            self.click("rejectWiring")
            # 停止收尾全部在 worker 内执行，包含持久化安全路径复核与终态记账；
            # 慢盘上不能沿用 GUI 同步收尾预算，等待真实终态而非固定睡眠。
            self.assertTrue(
                self._wait_for_background(lambda: not controller.is_busy, timeout_ms=30000),
                (controller.state.status, wizard.message, workspace.status.messages_list[-5:]),
            )
            self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)
            # Mock 线损启用持久断点后，路径 2 等待中的手动停止只关闭本次尝试并保留
            # 可续测容器；阶段不写入终止的 CANCELLED 结果，也不暴露停止的部分结果。
            self.assertIs(run.run_repository.load_manifest(run.run_id).stages["cable_loss"].status,
                          StageStatus.RUNNING)
            self.assertTrue((Path(run.run_directory) / "resume.sqlite3").is_file())
            workspace.navigate("visualization")
            view = workspace.history
            view.openPicker()
            self.wait_for_history(view)
            self.assertEqual(view.rows, [])
            view.cancel()
            wizard.returnToWelcome()
            controller = self.enter_mock_measurement(bundled_data=False)
            previous_run = run
            run = coordinator.prepared_run
            self.assertNotEqual(run.run_id, previous_run.run_id)
            cable = self.run_cable_loss(controller)
            cable_archive = Path(cable.result_reference["archive_path"])
            saved_losses = json.loads(cable_archive.read_text(encoding="utf-8"))["cable_losses"]
            self.assertTrue(saved_losses)
            for profile in saved_losses.values():
                self.assertNotIn("cable3", profile)
                self.assertAlmostEqual(profile["cable4"], profile["total_path2"] - profile["total_path1"])
            workspace.navigate("amplifier")
            self.assertEqual(workspace.stage, "amplifier")
            amplifier = workspace.amplifier_page
            self.assertEqual(amplifier.cable_loss_selection.path, cable.result_reference["archive_path"])
            self.assertIsNone(amplifier.driver_mapping_selection)
            self.assertTrue(self.visible_control("startCableLoss").isEnabled(), workspace.status.text)
            self.click("startCableLoss")
            self.wait_for_wiring("主功放")
            self.click("acceptWiring")
            completed = self.finish_measurement(controller)
            manifest = run.run_repository.load_manifest(run.run_id)
            self.assertIs(manifest.stages["driver_mapping"].status, StageStatus.SKIPPED)
            self.assertIsNone(manifest.stages["driver_mapping"].result)
            self.assertIs(manifest.stages["amplifier"].status, StageStatus.COMPLETED)
            workspace.navigate("visualization")
            self.wait_for_history(view)
            view.openPicker()
            self.wait_for_history(view)
            archive = Path(completed.result_reference["archive_path"])
            self.assertTrue(archive.is_file())
            self.assertEqual({row["filename"] for row in view.rows},
                             {archive.name, cable_archive.name})
            view.select(next(i for i, row in enumerate(view.rows) if row["filename"] == archive.name))
            view.loadSelected()
            self.wait_for_history(view)
            self.assertEqual(view.history.loaded.result.measurement_id, completed.measurement_id)
            self.assertEqual(coordinator.gui_data_service.results.list_results(), [])
            wizard.returnToWelcome()
            self.assertIs(view.history.query, coordinator.gui_data_service.results)
            self.assertIsNone(view.history.loaded)
            self.assertEqual(view.rows, [])
            self.assertEqual(view.errorText, "")
            self.assertFalse(view.hasSelection)

    def wait_for_wiring(self, title):
        wiring = self.wizard.workspace.wiring
        self.assertTrue(_wait_for_worker_quick(lambda: wiring.dialogOpen and title in wiring.title and wiring._ready,
                                               timeout_ms=15000), self.wizard.message)
        return wiring

    def test_cable_wiring_cancel_and_close_during_path2_ignore_late_confirmation(self):
        with patch("presentation.qt.measurement_worker_factories.simulation_sleep_fn", return_value=lambda _seconds: None):
            controller = self.enter_mock_measurement()
            self.click("viewCableDiagram")
            self.assertFalse(self.wait_for_wiring("连接图").confirmation)
            self.click("rejectWiring")
            self.click("startCableLoss")
            wiring = self.wait_for_wiring("路径 1")
            old = wiring.revision
            self.click("rejectWiring")
            self.assertIsNone(controller.current_worker)
            self.click("startCableLoss")
            self.wait_for_wiring("路径 1")
            wiring.finish(old, True)
            self.assertIsNone(controller.current_worker)
            self.click("acceptWiring")
            self.wait_for_wiring("路径 2")
            self.assertIs(controller.state.status, MeasurementStatus.WAITING_FOR_CONTINUE)
            revision = wiring.revision
            self.window.close()
            self.app.processEvents()
            self.assertTrue(self.wizard.closeConfirmationOpen)
            wiring.finish(revision, True)
            self.assertIs(controller.state.status, MeasurementStatus.WAITING_FOR_CONTINUE)
            self.wizard.confirmClose(False)
            self.assertTrue(wiring.dialogOpen)
            self.window.close()
            self.app.processEvents()
            self.wizard.confirmClose(True)
            self.assertTrue(wait_for_quick(lambda: not self.window.isVisible()))
            wiring.finish(revision, True)
            self.assertIsNone(controller.current_worker)
            self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)

    def test_path2_arriving_during_close_confirmation_cannot_cover_exit(self):
        with patch("presentation.qt.measurement_worker_factories.simulation_sleep_fn", return_value=lambda _seconds: None):
            controller = self.enter_mock_measurement()
            self.click("startCableLoss")
            wiring = self.wait_for_wiring("路径 1")
            # Close before queued worker events can open the second dialog.
            click_quick_control(self.window, "acceptWiring")
            self.assertFalse(self.window.close())
            self.assertTrue(_wait_for_worker_quick(lambda: controller.state.status is MeasurementStatus.WAITING_FOR_CONTINUE, timeout_ms=15000))
            self.assertTrue(self.wizard.closeConfirmationOpen)
            self.assertFalse(wiring.dialogOpen)
            self.click("cancelWizardClose")
            self.wait_for_wiring("路径 2")
            self.click("acceptWiring")
            self.finish_measurement(controller)

    def test_exit_can_be_confirmed_while_new_path2_request_is_deferred(self):
        with patch("presentation.qt.measurement_worker_factories.simulation_sleep_fn", return_value=lambda _seconds: None):
            controller = self.enter_mock_measurement()
            self.click("startCableLoss")
            wiring = self.wait_for_wiring("路径 1")
            revision = wiring.revision
            click_quick_control(self.window, "acceptWiring")
            self.assertFalse(self.window.close())
            self.assertTrue(_wait_for_worker_quick(lambda: controller.state.status is MeasurementStatus.WAITING_FOR_CONTINUE, timeout_ms=15000))
            self.assertFalse(wiring.dialogOpen)
            self.click("confirmWizardClose")
            self.assertTrue(wait_for_quick(lambda: not self.window.isVisible()))
            wiring.finish(revision, True)
            self.assertFalse(wiring.dialogOpen)
            self.assertIs(controller.state.status, MeasurementStatus.CANCELLED)

    def test_failed_close_reports_reason_in_workbench_and_can_retry(self):
        self.enter_mock_measurement()
        with patch.object(self.wizard.coordinator, "stop_instrument_worker", return_value=False):
            self.assertFalse(self.window.close())
            self.assertTrue(self.window.isVisible())
            self.assertIn("仪器连接线程未能", self.wizard.workspace.status.text)
            status = quick_control(self.window, "statusLine")
            self.assertIn("仪器连接线程未能", status.property("text"))
        self.window.close()
        self.assertTrue(wait_for_quick(lambda: not self.window.isVisible()))

    def test_cable_results_flush_to_four_curves_and_match_archived_simulation(self):
        with patch("presentation.qt.measurement_worker_factories.simulation_sleep_fn", return_value=lambda _seconds: None):
            controller = self.enter_mock_measurement()
            self.click("startCableLoss")
            self.wait_for_wiring("路径 1")
            self.click("acceptWiring")
            self.wait_for_wiring("路径 2")
            session = self.wizard.workspace.session
            self.assertGreater(len(session.result["frequencies"]), 0)
            self.assertEqual(session.result["metrics"][-1]["value"], "—")
            self.assertIn("dB", session.result["metrics"][0]["value"])
            self.click("acceptWiring")
            self.assertTrue(self._wait_for_background(lambda: not controller.is_busy, timeout_ms=30000))
            self.assertIs(controller.state.status, MeasurementStatus.COMPLETED)
            value = controller.state.view_state.result.value
            query = self.wizard.coordinator.current_result_query()
            archived = query.load_stage_result("cable_loss", value.result_reference["archive_path"]).result
            self.assertTrue(archived.points)
            for index, axis in enumerate(session.plot.figure.axes, 1):
                expected = [point.cable_losses.to_mapping()[f"cable{index}"] for point in archived.points]
                self.assertEqual(list(axis.lines[0].get_ydata()), expected)
            self.assertIn("归档", session.archivalText)
            metrics = {metric["label"]: metric["value"] for metric in session.result["metrics"]}
            self.assertIn("dB", metrics["线缆1"])
            self.assertIn("dB", metrics["线缆4"])

    def test_cable_live_frequency_follows_latest_sample_across_paths(self):
        self.wizard.motionEnabled = False
        controller = self.enter_mock_measurement()
        self.window.resize(1100, 680)
        self.app.processEvents()
        self.visible_control("plotFrame")
        session = self.wizard.workspace.session
        kind = MeasurementKind.CABLE_LOSS
        controller._set_state(kind, MeasurementViewState(kind, MeasurementStatus.RUNNING))

        def point(frequency, **losses):
            controller.signals.data_update.emit({"frequency": frequency, "cable_losses": losses})
            session.flush_results()

        try:
            point(1.0, cable1=3)
            point(2.0, cable1=4)
            point(1.0, cable3=5)
            self.assertEqual(session.result["frequencies"], [1.0, 2.0])
            self.assertEqual(session.result["current"], 1.0)
            metrics = {metric["label"]: metric["value"] for metric in session.result["metrics"]}
            self.assertIn("5.000", metrics["线缆3"])
            session.selectFrequency(2.0)
            self.assertEqual(session.result["current"], 2.0)
            point(1.0, cable3=6)
            self.assertEqual(session.result["current"], 2.0)
            session.followLatest()
            metrics = {metric["label"]: metric["value"] for metric in session.result["metrics"]}
            self.assertIn("6.000", metrics["线缆3"])
        finally:
            controller._state = ControllerState()

    def finish_measurement(self, controller, *, timeout_ms=30000):
        self._wait_for_background(lambda: not controller.is_busy, timeout_ms)
        self.assertFalse(controller.is_busy, (controller.state.status, self.wizard.workspace.status.text))
        self.assertIs(controller.state.status, MeasurementStatus.COMPLETED, self.wizard.workspace.status.text)
        return controller.state.view_state.result.value

    def run_cable_loss(self, controller):
        self.click("startCableLoss")
        self.wait_for_wiring("路径 1")
        self.click("acceptWiring")
        self.wait_for_wiring("路径 2")
        self.click("acceptWiring")
        return self.finish_measurement(controller)

    def pick_measurement_file(self, path=None, *, option=None):
        workspace = self.wizard.workspace
        if option is not None:
            self.assertTrue(workspace.picker.selectorOpen, "统一加载选择器应已打开")
            workspace.picker.selectOption(option)
        self.assertIsNotNone(workspace._pending_result)
        if path is None:
            workspace.picker.cancel()
        else:
            workspace.picker.selectedFile(QUrl.fromLocalFile(str(path)))
        self.app.processEvents()

    def test_driver_enabled_amplifier_rejects_skipped_mapping_stage(self):
        with patch("presentation.qt.measurement_worker_factories.simulation_sleep_fn", return_value=lambda _seconds: None):
            controller = self.enter_mock_measurement()
            run = self.wizard.coordinator.prepared_run
            self.assertTrue(run.configuration.test_plan.driver_enabled)

            self.run_cable_loss(controller)
            RunStageRecorder(run.run_repository, run.run_id).skip(
                "driver_mapping", note="G2 反例：有驱放运行错误跳过驱动映射"
            )
            workspace = self.wizard.workspace
            workspace.refresh_run_stage_statuses()
            workspace.navigate("amplifier")

            manifest = run.run_repository.load_manifest(run.run_id)
            self.assertEqual(manifest.stages["driver_mapping"].status, StageStatus.SKIPPED)
            self.assertEqual(manifest.stages["amplifier"].status, StageStatus.PENDING)
            self.assertIsNotNone(workspace.amplifier_page.cable_loss_selection)
            self.assertIsNone(workspace.amplifier_page.driver_mapping_selection)
            self.assertIn("驱动映射", workspace.amplifier_page.start_block_reason())

            with patch.object(controller, "start_amplifier", wraps=controller.start_amplifier) as start:
                self.click("startCableLoss")
                start.assert_not_called()
            self.assertFalse(workspace.wiring.dialogOpen)
            self.assertIn("驱动映射", workspace.status.text)

    def test_amplifier_rejects_driver_mapping_changed_after_selection(self):
        with patch("presentation.qt.measurement_worker_factories.simulation_sleep_fn", return_value=lambda _seconds: None):
            controller = self.enter_mock_measurement()
            coordinator = self.wizard.coordinator
            run = coordinator.prepared_run
            workspace = self.wizard.workspace
            self.run_cable_loss(controller)

            workspace.navigate("driver_mapping")
            self.click("startCableLoss")
            self.wait_for_wiring("驱动映射")
            self.click("acceptWiring")
            self.finish_measurement(controller)
            selection = workspace.amplifier_page.driver_mapping_selection
            self.assertIsNotNone(selection)
            workspace.navigate("amplifier")

            mapping_path = Path(selection.path)
            original_bytes = mapping_path.read_bytes()
            try:
                mapping_path.write_bytes(original_bytes + b"\n")
                self.click("startCableLoss")
                self.wait_for_wiring("主功放")
                with patch.object(controller, "start_amplifier", wraps=controller.start_amplifier) as start:
                    self.click("acceptWiring")
                    start.assert_called_once()
                    command = start.call_args.args[0]
                self.assertEqual(command.driver_mapping_path, Path(selection.path))
                self.assertEqual(command.driver_mapping_digest, selection.digest)
                self.assertTrue(
                    self._wait_for_background(
                        lambda: not controller.is_busy
                        and controller.state.status is MeasurementStatus.FAILED,
                        timeout_ms=30000,
                    ),
                    workspace.status.text,
                )
                self.assertIn(
                    "已被修改或替换",
                    controller.state.view_state.error_text,
                )
                manifest = run.run_repository.load_manifest(run.run_id)
                self.assertIs(manifest.stages["amplifier"].status, StageStatus.PENDING)
                self.assertIsNone(manifest.stages["amplifier"].result)
                self.assertIsNone(controller.current_worker)
                print(
                    "G2_DIGEST_REJECTION "
                    + json.dumps(
                        {
                            "run_id": run.run_id,
                            "amplifier_status": manifest.stages["amplifier"].status.value,
                            "rejected": True,
                        },
                        sort_keys=True,
                    ),
                    flush=True,
                )
            finally:
                mapping_path.write_bytes(original_bytes)

    def test_driver_and_amplifier_use_archived_calibrations_and_project_results(self):
        with patch("presentation.qt.measurement_worker_factories.simulation_sleep_fn", return_value=lambda _seconds: None):
            controller = self.enter_mock_measurement()
            coordinator = self.wizard.coordinator
            run = coordinator.prepared_run
            self.assertTrue(coordinator.is_mock_mode())
            self.assertTrue(run.configuration.test_plan.driver_enabled)
            port = coordinator.instrument_ctrl
            workspace = self.wizard.workspace
            workspace.navigate("driver_mapping")
            self.assertEqual(workspace.stage, "driver_mapping")
            self.click("startCableLoss")
            self.assertFalse(workspace.wiring.dialogOpen)
            self.assertIn("请先加载", workspace.status.text)
            workspace.navigate("cable_loss")
            cable = self.run_cable_loss(controller)
            driver = workspace.driver_mapping_page
            amplifier = workspace.amplifier_page
            selected = driver.cable_loss_selection
            self.assertEqual(selected.path, cable.result_reference["archive_path"])
            self.assertEqual(amplifier.cable_loss_selection, selected)
            workspace.navigate("driver_mapping")
            # 运行标识只有 coordinator 测量会话这一个来源，各页不再各自发布控制台快照。
            self.assertIsNotNone(coordinator.measurement_session.current_run_id())
            self.assertIn(selected.filename, quick_control(self.window, "loadCableLoss").property("loadTip"))
            # 查看只表达查看意图（只有关闭）；启动时的现场确认是另一个操作。
            self.click("viewCableDiagram")
            self.assertFalse(self.wait_for_wiring("连接图").confirmation)
            self.assertEqual(workspace.wiring.title, "驱动映射连接图")
            self.click("rejectWiring")
            with patch.object(workspace.picker, "open"):
                driver.controls.request("load")
                self.pick_measurement_file(option="driver_cable_loss")
                self.assertIs(driver.cable_loss_selection, selected)
                corrupt = Path(selected.path).with_name("corrupt.json")
                corrupt.write_text("{", encoding="utf-8")
                driver.controls.request("load")
                self.pick_measurement_file(corrupt, option="driver_cable_loss")
                self.assertIs(driver.cable_loss_selection, selected)
                self.assertIn("失败", workspace.status.text)
                workspace.navigate("amplifier")
                alternate = Path(selected.path).with_name("chosen.json")
                amplifier.show_loaded_cable_loss(path=str(alternate), filename=alternate.name,
                                                 created_at=selected.created_at, sha256=selected.digest.sha256,
                                                 size_bytes=selected.digest.size_bytes)
                self.assertIn(alternate.name, quick_control(self.window, "loadCableLoss").property("loadTip"))
                amplifier.show_loaded_cable_loss(path=selected.path, filename=selected.filename,
                                                  created_at=selected.created_at, sha256=selected.digest.sha256,
                                                  size_bytes=selected.digest.size_bytes)
                workspace.navigate("driver_mapping")
                corrupt.unlink(missing_ok=True)
            with patch.object(controller, "start_driver_mapping", wraps=controller.start_driver_mapping) as start:
                self.click("startCableLoss")
                self.wait_for_wiring("驱动映射")
                self.click("acceptWiring")
                mapping = self.finish_measurement(controller)
                command = start.call_args.args[0]
                self.assertEqual(command.cable_loss_path, Path(selected.path))
                self.assertEqual(command.cable_loss_digest, selected.digest)
            self.assertEqual(len(driver.plot.figure.axes), 2)
            self.assertTrue(driver.result["rows"])
            self.assertIn("频点", workspace.rail.item("driver_mapping").summary)
            self.assertGreater(len(driver.result["frequencies"]), 1)
            first = driver.result["frequencies"][0]
            self.click("plotPreviousFrequency")
            self.assertEqual(driver.result["current"], driver.result["frequencies"][-2])
            self.click("plotNextFrequency")
            self.assertEqual(driver.result["current"], driver.result["frequencies"][-1])
            driver.selectFrequency(first)
            self.assertEqual(driver.result["current"], first)
            self.assertTrue(driver.result["browsing"])
            driver.followLatest()
            self.assertEqual(driver.result["current"], driver.result["frequencies"][-1])
            mapping_selection = amplifier.driver_mapping_selection
            self.assertEqual(mapping_selection.path, mapping.result_reference["archive_path"])
            workspace.navigate("amplifier")
            live_bands = {}

            def observe_live_band(data):
                if "small_signal_gain_db" in data and data["small_signal_gain_db"] is not None:
                    live_bands.setdefault(
                        data["frequency"], amplifier.target_bands_for(data["frequency"])
                    )

            controller.signals.data_update.connect(observe_live_band)
            self.click("startCableLoss")
            self.wait_for_wiring("主功放")
            with patch.object(controller, "start_amplifier", wraps=controller.start_amplifier) as start:
                self.click("acceptWiring")
                completed = self.finish_measurement(controller, timeout_ms=120000)
                command = start.call_args.args[0]
                self.assertEqual(command.cable_loss_path, Path(amplifier.cable_loss_selection.path))
                self.assertEqual(command.cable_loss_digest, amplifier.cable_loss_selection.digest)
                self.assertEqual(command.driver_mapping_path, Path(mapping_selection.path))
                self.assertEqual(command.driver_mapping_digest, mapping_selection.digest)
            controller.signals.data_update.disconnect(observe_live_band)
            self.assertEqual(len(amplifier.plot.figure.axes), 4)
            self.assertTrue(amplifier.result["rows"])
            self.assertEqual(len(amplifier.result["frequencies"]), len(completed.frequencies))
            self.assertIn("归档", amplifier.archivalText)
            series, frequencies = result_plot_series(completed)
            for frequency in (frequencies[0], frequencies[-1]):
                amplifier.selectFrequency(frequency)
                expected = series[str(frequency)]["sweep_data"]
                self.assertEqual(list(amplifier.plot.ax2.lines[0].get_ydata()), expected["gain"])
                archived = next(row for row in completed.frequencies if float(row.frequency_ghz) == frequency)
                self.assertEqual(live_bands[frequency], compression_target_bands(
                    archived.small_signal_gain_db, archived.compression_type,
                ))
                self.assertEqual(amplifier.plot.target_bands(), compression_target_bands(
                    archived.small_signal_gain_db, archived.compression_type,
                ))
            manifest = run.run_repository.load_manifest(run.run_id)
            stage_results = {
                "cable_loss": cable,
                "driver_mapping": mapping,
                "amplifier": completed,
            }
            archive_root = Path(
                coordinator.measurement_session.current_result_paths().test_results_dir
            ).resolve()
            archive_files = set()
            stage_summary = {}
            for stage, result in stage_results.items():
                self.assertIs(manifest.stages[stage].status, StageStatus.COMPLETED)
                self.assertEqual(result.run_id, run.run_id)
                pointer = run.run_repository.read_run_json(
                    run.run_id, manifest.stages[stage].result
                )
                self.assertEqual(pointer["measurement_id"], result.measurement_id)
                archive_path = Path(result.result_reference["archive_path"]).resolve()
                self.assertTrue(archive_path.is_relative_to(archive_root))
                self.assertTrue(archive_path.is_file())
                archive_files.add(archive_path)
                stage_summary[stage] = {
                    "status": manifest.stages[stage].status.value,
                    "measurement_id": result.measurement_id,
                    "archive_path": archive_path.relative_to(archive_root).as_posix(),
                }
            workspace.navigate("visualization")
            view = workspace.history
            view.openPicker()
            # 此用例会列出、加载并报告定位刚完成的三阶段真实归档；兼容列表逐项
            # 读取完整 JSON、校验 manifest 和 SHA-256。Windows 离屏回归实测这些
            # 步骤可超过 15 秒，faulthandler 确认线程仍在 JSON 读取而非死锁。
            # 只为该重型归档管线的等待放宽到 60 秒，不跳过或弱化结果断言。
            self.wait_for_history(view, timeout_ms=60000)
            archive = Path(completed.result_reference["archive_path"])
            self.assertEqual({row["filename"] for row in view.rows}, {Path(result.result_reference["archive_path"]).name
                             for result in (cable, mapping, completed)})
            view.select(next(i for i, row in enumerate(view.rows) if row["filename"] == archive.name))
            view.loadSelected()
            self.wait_for_history(view, timeout_ms=60000)
            self.assertEqual(view.history.loaded.result.measurement_id, completed.measurement_id)
            self.visible_control("plotFrame")
            view.plot.flush_pending()
            self.assertEqual(len(view.plot.figure.axes), 4)
            self.assertEqual(list(view.plot.ax2.lines[0].get_ydata()), series[str(frequencies[0])]["sweep_data"]["gain"])
            report = view._reports.report_for_result(view.history.loaded.result_id)
            self.assertIs(report.state, ResultReportState.AVAILABLE, report.reason)
            report_path = Path(report.location)
            html = report_path.read_text(encoding="utf-8")
            images = re.findall(r'<img src="([^"]+)"', html)
            self.assertTrue(images, html)
            for image in images:
                self.assertTrue((report_path.parent / image).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            # 权威 CSV/报告在运行目录 artifacts/ 下（不在 test_results 阶段目录）：
            # 阶段目录 archive_root 只应包含三份正式结果 JSON，不混入交付产物。
            manifest_after = run.run_repository.load_manifest(run.run_id)
            csv_rec = manifest_after.find_artifact(
                ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
            )
            self.assertIsNotNone(csv_rec)
            self.assertIs(csv_rec.status, ArtifactStatus.COMPLETED)
            archived_csv = Path(run.run_repository.verify_artifact(run.run_id, csv_rec))
            self.assertEqual(
                archived_csv.resolve(),
                (Path(run.run_directory) / "artifacts" / "amplifier.csv").resolve(),
            )
            self.assertEqual(
                report_path.resolve(),
                (Path(run.run_directory) / "artifacts" / "amplifier_report.html").resolve(),
            )
            # Mock 线损启用持久断点后，本运行已有阶段任务 SQLite 库；主功放按已登记的 manifest
            # REPORT 权威定位可用；线损/驱放按 S4.3 无阶段任务库非主功放规则保持 NOT_APPLICABLE，
            # 且只读定位不得改写 resume.sqlite3、manifest 与已登记产物。
            db_path = Path(run.run_directory) / "resume.sqlite3"
            self.assertTrue(db_path.is_file())
            db_before_lookup = (db_path.read_bytes(), db_path.stat().st_mtime_ns)
            manifest_before_lookup = run.run_repository.load_manifest(run.run_id)
            amp_loc = view._reports.report_for_result(
                f"stage::amplifier::{completed.measurement_id}"
            )
            self.assertIs(amp_loc.state, ResultReportState.AVAILABLE, amp_loc.reason)
            self.assertEqual(
                Path(amp_loc.location).resolve(),
                (Path(run.run_directory) / "artifacts" / "amplifier_report.html").resolve(),
            )
            # 新 Mock 线损已有阶段任务存档与正式发布记录，报告按 manifest 权威定位；
            # 驱放仍是非阶段任务结果，保持旧非主功放 NOT_APPLICABLE 规则。
            cable_rid = f"stage::cable_loss::{stage_results['cable_loss'].measurement_id}"
            cable_loc = view._reports.report_for_result(cable_rid)
            self.assertIs(cable_loc.state, ResultReportState.AVAILABLE, cable_loc.reason)
            self.assertEqual(
                Path(cable_loc.location).resolve(),
                (Path(run.run_directory) / "artifacts" / "cable_loss_report.html").resolve(),
            )
            driver_rid = f"stage::driver_mapping::{stage_results['driver_mapping'].measurement_id}"
            driver_loc = view._reports.report_for_result(driver_rid)
            self.assertIs(driver_loc.state, ResultReportState.NOT_APPLICABLE, driver_loc.reason)
            self.assertIsNone(driver_loc.location)
            self.assertEqual((db_path.read_bytes(), db_path.stat().st_mtime_ns), db_before_lookup,
                             "报告定位不得改写阶段任务 SQLite 库")
            self.assertEqual(
                run.run_repository.load_manifest(run.run_id), manifest_before_lookup
            )
            run.run_repository.verify_artifact_files(run.run_id)
            actual_archive_files = {
                path.resolve()
                for path in archive_root.rglob("*")
                if path.is_file()
            }
            self.assertEqual(actual_archive_files, archive_files)
            self.assertIn(f'href="{archived_csv.name}"', html)
            with archived_csv.open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), len(completed.report_rows()))
            self.assertAlmostEqual(float(rows[0]["gain"]), completed.report_rows()[0]["gain"])
            with patch("presentation.qt.quick.history_session.QDesktopServices.openUrl", return_value=True) as open_url:
                view.openReport()
                self.wait_for_history(view, timeout_ms=60000)
                open_url.assert_called_once_with(QUrl.fromLocalFile(str(report_path)))
            # Exercise the real export service against archived simulation data.
            export_dir = coordinator.paths.project_root / "export"
            export_dir.mkdir()
            for suffix in ("json", "csv"):
                target = export_dir / f"仿真结果.{suffix}"
                with (patch.object(view, "exportRequested"),
                      patch.object(view._exports, "execute", wraps=view._exports.execute) as execute_export):
                    view.requestExport(suffix)
                    view.acceptExport(view.exportRevision, QUrl.fromLocalFile(str(target)))
                    self.assertTrue(self._wait_for_background(lambda: not view.busy and target.is_file(), 60000),
                                    (suffix, view.feedback, view.exportRevision, view.actionsEnabled,
                                     view.busy, execute_export.call_args_list,
                                     None if view._runner._thread is None else view._runner._thread.isRunning()))
                self.assertTrue(target.is_file(), view.feedback)
                if suffix == "json":
                    self.assertEqual(target.read_bytes(), archive.read_bytes())
                else:
                    with target.open(encoding="utf-8-sig", newline="") as handle:
                        exported_rows = list(csv.DictReader(handle))
                    expected_rows = completed.report_rows()
                    self.assertEqual(len(exported_rows), len(expected_rows))
                    for exported, expected in zip(exported_rows, expected_rows):
                        for column, value in expected.items():
                            self.assertAlmostEqual(float(exported[column]), float(value))
            formal_target = coordinator.paths.amplifier_results_dir / "other.json"
            formal_target.parent.mkdir(parents=True, exist_ok=True)
            formal_target.write_bytes(b"formal archive")
            with patch.object(view, "exportRequested"):
                view.requestExport("json")
            view.acceptExport(view.exportRevision, QUrl.fromLocalFile(str(formal_target)))
            self.wait_for_history(view, timeout_ms=60000)
            self.assertTrue(self._wait_for_background(lambda: "受保护" in view.feedback, 15000),
                            (view.feedback, view.busy))
            self.assertIn("受保护", view.feedback)
            self.assertEqual(formal_target.read_bytes(), b"formal archive")
            self.assertFalse(controller.is_busy)
            self.window.close()
            self.assertTrue(wait_for_quick(lambda: not self.window.isVisible()), self.wizard.message)
            self.assertIsNone(controller.current_worker)
            self.assertIsNone(coordinator.instrument_ctrl)
            cleanup = {
                "window_closed": not self.window.isVisible(),
                "port_detached": coordinator.instrument_ctrl is None,
                "simulation_port_closed": port.closed,
                "no_unreleased_ports": not coordinator.has_unreleased_ports(),
                "no_connection_worker": not coordinator.has_instrument_worker(),
                "no_measurement_worker": controller.current_worker is None,
                "no_discovery_worker": self.wizard.discovery.worker is None,
                "history_closed": view._closed and not view.busy,
                "history_worker_stopped": (
                    view._runner._thread is None or not view._runner._thread.isRunning()
                ),
            }
            self.assertTrue(all(cleanup.values()), cleanup)
            calibration_inputs_path = run.run_directory / "inputs" / "calibration_inputs.json"
            calibration_inputs_bytes = calibration_inputs_path.read_bytes()
            calibration_inputs = json.loads(calibration_inputs_bytes.decode("utf-8"))
            self.assertEqual(calibration_inputs["schema"], "pa_auto_test.calibration_inputs")
            self.assertEqual(calibration_inputs["version"], 1)
            self.assertEqual(calibration_inputs["run_id"], run.run_id)
            expected_inputs = {
                ("driver_power_mapping", "cable_loss"): cable,
                ("amplifier", "cable_loss"): cable,
                ("amplifier", "driver_mapping"): mapping,
            }
            actual_inputs = {
                (entry["measurement_type"], entry["stage"]): entry
                for entry in calibration_inputs["inputs"]
            }
            self.assertEqual(set(actual_inputs), set(expected_inputs))
            for key, result in expected_inputs.items():
                entry = actual_inputs[key]
                source_path = Path(result.result_reference["archive_path"]).resolve()
                self.assertEqual(Path(entry["path"]).resolve(), source_path)
                self.assertEqual(entry["measurement_id"], result.measurement_id)
                self.assertEqual(entry["source_run_id"], result.run_id)
                self.assertEqual(entry["size_bytes"], source_path.stat().st_size)
                self.assertEqual(entry["sha256"], sha256(source_path.read_bytes()).hexdigest())
            self.assertEqual(
                actual_inputs[("amplifier", "cable_loss")]["sha256"],
                command.cable_loss_digest.sha256,
            )
            self.assertEqual(
                actual_inputs[("amplifier", "driver_mapping")]["sha256"],
                command.driver_mapping_digest.sha256,
            )
            registered_inputs = {item.path: item for item in manifest.inputs}
            self.assertIn("inputs/calibration_inputs.json", registered_inputs)
            self.assertEqual(
                registered_inputs["inputs/calibration_inputs.json"].sha256,
                sha256(calibration_inputs_bytes).hexdigest(),
            )
            self.assertEqual(
                registered_inputs["inputs/calibration_inputs.json"].size_bytes,
                len(calibration_inputs_bytes),
            )
            archive_manifest = {
                "run_id": run.run_id,
                "calibration_sources": {
                    "cable_loss": {
                        "path": Path(selected.path).resolve().relative_to(archive_root).as_posix(),
                        "sha256": selected.digest.sha256,
                    },
                    "driver_mapping": {
                        "path": Path(mapping_selection.path).resolve().relative_to(archive_root).as_posix(),
                        "sha256": mapping_selection.digest.sha256,
                    },
                },
                "stages": stage_summary,
                "calibration_inputs": sorted(
                    calibration_inputs["inputs"],
                    key=lambda entry: (entry["measurement_type"], entry["stage"]),
                ),
                "artifacts": [
                    {
                        "path": path.relative_to(archive_root).as_posix(),
                        "sha256": sha256(path.read_bytes()).hexdigest(),
                    }
                    for path in sorted(archive_files)
                ],
                "run_files": sorted(
                    path.relative_to(run.run_directory).as_posix()
                    for path in run.run_directory.rglob("*")
                    if path.is_file()
                ),
                "run_file_hashes": [
                    {
                        "path": path.relative_to(run.run_directory).as_posix(),
                        "sha256": sha256(path.read_bytes()).hexdigest(),
                    }
                    for path in sorted(run.run_directory.rglob("*"))
                    if path.is_file()
                ],
                "cleanup": cleanup,
            }
            print("G2_ARCHIVE " + json.dumps(archive_manifest, ensure_ascii=False, sort_keys=True), flush=True)

    def test_no_driver_amplifier_asks_only_for_cable_loss(self):
        self.wizard.motionEnabled = False
        coordinator = self.open_saved_test_configuration(apply_test_mode(_fully_valid_gui_config(), False))
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: _ConnectedPort(), sleep_fn=lambda _seconds: None,
        )
        self.click("configurationFinalize")
        self.assertTrue(self._wait_for_background(lambda: self.wizard.page == "cable_loss", timeout_ms=5000),
                        (self.wizard.message, self.wizard.test.state["error"]))
        workspace = self.wizard.workspace
        workspace.navigate("driver_mapping")
        self.assertEqual(workspace.stage, "cable_loss")
        workspace.navigate("amplifier")
        self.click("startCableLoss")
        self.assertIn("线损", workspace.status.text)
        self.assertFalse(workspace.wiring.dialogOpen)
        with patch.object(workspace.picker, "open") as picker:
            self.click("loadCableLoss")
            self.assertTrue(workspace.picker.selectorOpen)
            option_keys = [row["key"] for row in workspace.picker.selectorOptions]
            self.assertIn("amplifier", option_keys)
            self.assertIn("amplifier_cable_loss", option_keys)
            self.assertNotIn("amplifier_driver_mapping", option_keys)
            self.assertFalse(workspace.calibrationOpen)
            self.pick_measurement_file(option="amplifier_cable_loss")
            picker.assert_called_once()
            self.assertIn("线损", picker.call_args.args[0])
        amplifier = workspace.amplifier_page
        amplifier.show_loaded_cable_loss(path="cable.json", filename="cable.json",
                                         created_at="2026-11-28", sha256="a" * 64, size_bytes=10)
        amplifier.show_loaded_driver_mapping(path="mapping.json", filename="mapping.json",
                                              created_at="2026-11-28", sha256="b" * 64, size_bytes=10)
        controller = coordinator.controller
        with patch.object(controller, "start_amplifier", return_value=False) as start:
            self.click("startCableLoss")
            self.wait_for_wiring("主功放")
            self.click("acceptWiring")
            command = start.call_args.args[0]
            self.assertEqual(command.cable_loss_path, Path("cable.json"))
            self.assertIsNone(command.driver_mapping_path)
            self.assertIsNone(command.driver_mapping_digest)
            self.assertIsNone(controller.current_worker)

        kind = MeasurementKind.AMPLIFIER
        view = MeasurementViewState(kind, MeasurementStatus.RUNNING)
        controller._set_state(kind, view)
        try:
            with patch.object(controller, "stop") as stop:
                self.click("stopCableLoss")
                stop.assert_called_once_with()
            stopped = view.stop("用户停止")
            controller._set_state(kind, stopped)
            controller.signals.stopped.emit(stopped.stop_reason)
            self.assertIn("停止", amplifier.archivalText)
        finally:
            controller._state = ControllerState()

    def test_imported_calibrations_complete_quick_run_manifest(self):
        """Quick 文件选择器把外部结果登记到当前运行，并刷新阶段和启动门禁。"""
        from application.ports.stage_result_repository import MeasurementStage
        from domain.run.models import STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING
        from infrastructure.persistence.stage_result_repository import (
            FileStageResultRepository,
        )

        coordinator = self.open_saved_test_configuration(
            _fully_valid_gui_config(driver_enabled=True)
        )
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: _ConnectedPort(), sleep_fn=lambda _seconds: None,
        )
        self.click("configurationFinalize")
        self.assertTrue(
            self._wait_for_background(lambda: self.wizard.page == "cable_loss", timeout_ms=5000),
            (self.wizard.message, self.wizard.test.state["error"]),
        )
        prepared = coordinator.prepared_run
        results = FileStageResultRepository(paths=coordinator.paths)
        cable_result = CableLossMeasurementResult(
            run_id="quick-source",
            measurement_id=generate_measurement_id(),
            points=(CableLossRow(
                frequency_ghz="2.4",
                cable_losses={
                    "cable1": 0.1, "cable2": 0.2, "cable3": 0.3, "cable4": 0.4,
                },
            ),),
        )
        cable_reference = results.save(MeasurementStage.CABLE_LOSS, cable_result)
        raw_points = tuple(
            DriverMappingRawPoint(
                frequency_ghz="2.4",
                source_power_dbm=float(power),
                driver_output_power_dbm=float(power),
            )
            for power in range(-10, 1)
        )
        mapping_result = DriverPowerMappingMeasurementResult(
            run_id="quick-source",
            measurement_id=generate_measurement_id(),
            raw_points=raw_points,
            target_points=tuple(
                DriverMappingTargetPoint(
                    frequency_ghz="2.4",
                    target_input_power_dbm=float(power),
                    source_power_dbm=float(power),
                    driver_output_power_dbm=float(power),
                )
                for power in range(-10, 1)
            ),
        )
        mapping_reference = results.save(
            MeasurementStage.DRIVER_MAPPING, mapping_result
        )
        workspace = self.wizard.workspace
        workspace.navigate("amplifier")

        workspace.choose_result("amplifier_cable_loss")
        self.pick_measurement_file(cable_reference.path)
        workspace.choose_result("amplifier_driver_mapping")
        self.pick_measurement_file(mapping_reference.path)

        manifest = prepared.run_repository.load_manifest(prepared.run_id)
        self.assertEqual(manifest.stage(STAGE_CABLE_LOSS).status, StageStatus.COMPLETED)
        self.assertEqual(manifest.stage(STAGE_DRIVER_MAPPING).status, StageStatus.COMPLETED)
        self.assertEqual(workspace.rail.item(STAGE_CABLE_LOSS).stateName, "completed")
        self.assertEqual(workspace.rail.item(STAGE_DRIVER_MAPPING).stateName, "completed")
        amplifier_start = self.visible_control("startCableLoss")
        self.assertTrue(amplifier_start.isEnabled())
        for stage in (STAGE_CABLE_LOSS, STAGE_DRIVER_MAPPING):
            record = manifest.stage(stage)
            self.assertEqual(record.status, StageStatus.COMPLETED)
            pointer = prepared.run_repository.read_run_json(prepared.run_id, record.result)
            self.assertEqual(pointer["measurement_id"], (
                cable_result.measurement_id if stage == STAGE_CABLE_LOSS
                else mapping_result.measurement_id
            ))

    def test_amplifier_failure_flushes_pending_measurement_points(self):
        controller = self.enter_mock_measurement()
        workspace = self.wizard.workspace
        workspace.navigate("amplifier")
        self.visible_control("plotFrame")
        session = workspace.amplifier_page
        kind = MeasurementKind.AMPLIFIER
        view = MeasurementViewState(kind, MeasurementStatus.RUNNING)
        controller._set_state(kind, view)
        try:
            controller.signals.data_update.emit({"frequency": 1.0, "sweep_data": {"gain": [20.0]}})
            controller.signals.data_update.emit({"frequency": 1.1, "sweep_data": {"gain": [21.0]}})
            self.assertFalse(session.result["frequencies"])
            failed = view.fail("测试注入的测量失败")
            controller._set_state(kind, failed)
            controller.signals.error.emit(failed.error_text)
            self.assertEqual(session.result["frequencies"], [1.0, 1.1])
            self.assertEqual(list(session.plot.ax2.lines[0].get_ydata()), [21.0])
            self.assertIn("失败", session.archivalText)
        finally:
            controller._state = ControllerState()

    def test_load_cable_result_preserves_selection_on_cancel_and_blocks_restart(self):
        with patch("presentation.qt.measurement_worker_factories.simulation_sleep_fn", return_value=lambda _seconds: None):
            controller = self.enter_mock_measurement()
            result = self.run_cable_loss(controller)
            workspace = self.wizard.workspace
            port = self.wizard.coordinator.instrument_ctrl
            self.assertFalse(quick_control(self.window, "startCableLoss").isEnabled())
            completed = workspace.session.result
            with patch.object(controller, "start_cable_loss", wraps=controller.start_cable_loss) as start:
                workspace.session.controls.request("start")
                start.assert_not_called()
            self.assertEqual(workspace.session.result, completed)
            self.assertFalse(workspace.wiring.dialogOpen)
            self.assertIs(self.wizard.coordinator.instrument_ctrl, port)
            previous_run = self.wizard.coordinator.current_run_id()
            self.wizard.returnToWelcome()
            controller = self.enter_mock_measurement()
            run = self.wizard.coordinator.prepared_run
            self.assertNotEqual(run.run_id, previous_run)
            self.assertEqual(quick_control(self.window, "cableMeasurementStatus").property("text"), "等待测量")
            session = self.wizard.workspace.session
            with patch.object(self.wizard.workspace.picker, "open"):
                self.click("loadCableLoss")
                self.pick_measurement_file(result.result_reference["archive_path"], option="cable_loss")
                projected = session.result
                self.assertIn(Path(result.result_reference["archive_path"]).name, projected["source"])
                self.click("loadCableLoss")
                self.pick_measurement_file(option="cable_loss")
                self.assertEqual(session.result, projected)
            manifest = run.run_repository.load_manifest(run.run_id)
            self.assertIs(manifest.stages["cable_loss"].status, StageStatus.COMPLETED)
            self.assertFalse(quick_control(self.window, "startCableLoss").isEnabled())
            with patch.object(controller, "start_cable_loss", wraps=controller.start_cable_loss) as start:
                session.controls.request("start")
                start.assert_not_called()
            self.assertFalse(workspace.wiring.dialogOpen)
            self.assertEqual(session.result, projected)

    def test_inline_launch_events_keep_terminal_archival_status_and_rejected_results(self):
        controller = self.enter_mock_measurement()
        session = self.wizard.workspace.session
        kind = MeasurementKind.CABLE_LOSS
        view = MeasurementViewState(kind, MeasurementStatus.RUNNING)
        for outcome in ("completed", "stopped", "failed", "rejected"):
            with self.subTest(outcome=outcome):
                controller._set_state(kind, view)
                controller.signals.data_update.emit({"frequency": 1.0, "cable_losses": {"cable1": 2}})
                session.flush_results()

                def launch():
                    controller.signals.data_update.emit({"frequency": 2.0, "cable_losses": {"cable1": 3}})
                    if outcome == "completed":
                        controller.signals.finished.emit()
                    elif outcome == "stopped":
                        controller.signals.stopped.emit("同步停止")
                    else:
                        controller.signals.error.emit("同步失败")
                    return outcome != "rejected"

                try:
                    self.assertEqual(session._launch(SimpleNamespace(launch=launch)), outcome != "rejected")
                    self.assertFalse(session._archival_pending)
                    self.assertEqual(session.result["frequencies"], [1.0] if outcome == "rejected" else [2.0])
                    self.assertIn({"completed": "未知", "stopped": "停止", "failed": "失败", "rejected": "失败"}[outcome],
                                  quick_control(self.window, "statusLine").property("text"))
                    self.assertFalse(quick_control(self.window, "measurementArchival").isVisible())
                finally:
                    controller._state = ControllerState()
                    session.reset()

    def test_confirmation_rechecks_stage_eligibility_before_starting_worker(self):
        controller = self.enter_mock_measurement()
        run = self.wizard.coordinator.prepared_run
        self.click("startCableLoss")
        self.wait_for_wiring("路径 1")
        RunStageRecorder(run.run_repository, run.run_id).fail("cable_loss", "阶段已由运行服务结算")
        with patch.object(controller, "start_cable_loss", wraps=controller.start_cable_loss) as start:
            self.click("acceptWiring")
            start.assert_not_called()
        self.assertFalse(quick_control(self.window, "startCableLoss").isEnabled())
        self.assertTrue(self.wizard.coordinator.measurement_session_ready())

    def test_cancel_queued_connection_and_retry_cleanup(self):
        self.wizard.motionEnabled = False
        coordinator = self.open_saved_test_configuration()

        class Port(_ConnectedPort):
            def close_all(self, *, close_rf=False):
                super().close_all(close_rf=close_rf)
                return [RuntimeError("close unconfirmed")] if self.close_calls == 1 else []

        port = Port()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None,
        )
        self.assertTrue(self.visible_control("configurationFinalize").isEnabled())
        click_quick_control(self.window, "configurationFinalize")
        worker = coordinator.instrument_worker
        self.assertIsNotNone(worker, (self.wizard.message, coordinator.state))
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
        self.wizard.motionEnabled = False
        coordinator = self.open_saved_test_configuration()

        class Port(_ConnectedPort):
            def close_all(self, *, close_rf=False):
                super().close_all(close_rf=close_rf)
                # 关窗入口先自动重试一次；让两次都失败，才能验证失败后窗口保持可见。
                return [RuntimeError("close unconfirmed")] if self.close_calls <= 2 else []

        port = Port()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None,
        )
        self.assertTrue(self.visible_control("configurationFinalize").isEnabled())
        click_quick_control(self.window, "configurationFinalize")
        worker = coordinator.instrument_worker
        self.assertIsNotNone(worker, (self.wizard.message, coordinator.state))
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
        self.assertEqual(port.close_calls, 2)
        self.assertTrue(pending.is_dir())
        self.assertTrue(coordinator.has_unreleased_ports())

        self.assertFalse(self.window.close())
        self.wizard.confirmClose(True)
        self.app.processEvents()
        self.assertFalse(self.window.isVisible())
        self.assertEqual(port.close_calls, 3)
        self.assertEqual(len(invalidations), 2)
        # 这里只加载了配置快照，没有已提交运行；关窗放弃本次连接后应撤销新建目录。
        self.assertFalse(pending.exists())
        self.assertIsNone(coordinator.instrument_ctrl)

    def test_recover_connection_and_cleanup_uses_frozen_run_without_resuming_measurement(self):
        coordinator = self.open_saved_test_configuration()

        class OfflinePort(_ConnectedPort):
            def close_all(self, *, close_rf=False):
                super().close_all(close_rf=close_rf)
                return [RuntimeError("signal source offline")] if self.close_calls <= 2 else []

        offline_port = OfflinePort()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: offline_port, sleep_fn=lambda _seconds: None,
        )
        click_quick_control(self.window, "configurationFinalize")
        self.assertTrue(coordinator.instrument_worker.wait(5000))
        self.app.processEvents()
        run = coordinator.prepared_run
        self.assertIsNotNone(run)
        self.assertFalse(self.window.close())
        self.app.processEvents()
        self.wizard.confirmClose(True)
        self.app.processEvents()
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)

        recovered_port = _ConnectedPort()
        coordinator._instrument_recovery_worker_factory = lambda frozen_run: InstrumentRecoveryWorker(
            frozen_run, connect_factory=lambda actual_run: recovered_port,
        )
        self.click("configurationRecoverConnection")
        deadline = monotonic() + 5
        while coordinator.instrument_recovery_in_progress() and monotonic() < deadline:
            self.app.processEvents()
            sleep(0.01)

        self.assertFalse(coordinator.instrument_recovery_in_progress(), self.wizard.message)
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertIs(coordinator.prepared_run, run)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertFalse(coordinator.has_unreleased_ports())
        self.assertEqual(recovered_port.close_calls, 1)
        self.assertFalse(coordinator.controller.is_busy)
        self.assertEqual(self.wizard.page, "test")

    def test_failed_recovery_restores_quick_controls_without_business_finished(self):
        coordinator = self.open_saved_test_configuration()

        class OfflinePort(_ConnectedPort):
            fail_close = True
            def close_all(self, *, close_rf=False):
                super().close_all(close_rf=close_rf)
                return [RuntimeError("signal source offline")] if self.fail_close else []

        offline_port = OfflinePort()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: offline_port, sleep_fn=lambda _seconds: None,
        )
        click_quick_control(self.window, "configurationFinalize")
        self.assertTrue(coordinator.instrument_worker.wait(5000))
        self.app.processEvents()
        self.assertFalse(self.window.close())
        self.app.processEvents()
        self.wizard.confirmClose(True)
        self.app.processEvents()
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)

        def fail_connect(_run):
            raise OSError("recovery offline")

        coordinator._instrument_recovery_worker_factory = lambda run: InstrumentRecoveryWorker(
            run, connect_factory=fail_connect,
        )
        self.click("configurationRecoverConnection")
        deadline = monotonic() + 5
        while coordinator.instrument_recovery_in_progress() and monotonic() < deadline:
            self.app.processEvents()
            sleep(0.01)

        self.assertFalse(coordinator.instrument_recovery_in_progress())
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertFalse(self.wizard.test.state["recovering"])
        self.assertTrue(quick_control(self.window, "configurationRetryCleanup").property("enabled"))
        offline_port.fail_close = False
        self.click("configurationRetryCleanup")
        self.assertFalse(coordinator.has_unreleased_ports())

    def test_close_failure_after_connection_commit_keeps_forms_frozen(self):
        coordinator = self.open_saved_test_configuration()

        class Port(_ConnectedPort):
            def close_all(self, *, close_rf=False):
                super().close_all(close_rf=close_rf)
                return [RuntimeError("close unconfirmed")] if self.close_calls <= 2 else []

        port = Port()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None,
        )
        click_quick_control(self.window, "configurationFinalize")
        self.assertTrue(coordinator.instrument_worker.wait(5000))
        self.assertFalse(self.window.close())
        self.app.processEvents()
        run = coordinator.prepared_run
        self.assertIsNotNone(run)
        self.assertEqual(self.wizard.page, "test")
        self.assertFalse(self.wizard.test.state["editable"])
        self.click("confirmWizardClose")
        self.assertTrue(self.window.isVisible())
        self.assertEqual(self.wizard.page, "test")
        self.assertIs(coordinator.state, RunFlowState.MANUAL_CLEANUP_REQUIRED)
        self.assertFalse(self.wizard.test.state["editable"])
        self.assertFalse(self.wizard.power.state["editable"])
        self.click("configurationRetryCleanup")
        self.assertIs(coordinator.state, RunFlowState.RECONNECT_REQUIRED)
        self.assertIs(coordinator.prepared_run, run)
        self.assertTrue(run.run_directory.is_dir())
        self.assertTrue(self.wizard.test.state["finalize"])
        self.assertFalse(self.wizard.test.state["editable"])
        self.assertEqual(port.close_calls, 3)
        reconnected = _ConnectedPort()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: reconnected, sleep_fn=lambda _seconds: None,
        )
        click_quick_control(self.window, "configurationFinalize")
        self.assertTrue(coordinator.instrument_worker.wait(5000))
        self.app.processEvents()
        self.assertEqual(self.wizard.page, "cable_loss")
        self.assertIs(coordinator.prepared_run, run)
        self.assertIs(coordinator.instrument_ctrl, reconnected)

    def test_cancel_close_after_connection_commit_resumes_deferred_handoff(self):
        coordinator = self.open_saved_test_configuration()
        port = _ConnectedPort()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None,
        )
        click_quick_control(self.window, "configurationFinalize")
        worker = coordinator.instrument_worker
        self.assertIsNotNone(worker)
        signals = worker.signals
        self.assertTrue(worker.wait(5000))
        self.assertFalse(self.window.close())
        self.app.processEvents()
        flush_deferred_deletes()
        self.assertEqual(self.wizard.page, "test")
        self.assertFalse(self.wizard.test.state["editable"])
        # 结果已在确认关窗期间提交，但必须延迟工作台绑定，不能被取消误丢。
        self.assertIs(coordinator.prepared_run, worker.prepared_run)
        self.assertTrue(self.wizard._handoff_deferred)
        self.assertIsNone(coordinator.instrument_worker)
        self.assertFalse(isValid(signals))
        self.click("cancelWizardClose")
        self.assertEqual(self.wizard.page, "cable_loss")
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertFalse(self.wizard._handoff_deferred)
        self.assertEqual(port.close_calls, 0)
        self.assertFalse(coordinator.controller.is_busy)

    def test_connection_arriving_during_close_confirmation_survives_cancel(self):
        coordinator = self.open_saved_test_configuration()
        port = _ConnectedPort()
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def connect(_run):
            started.set()
            if not release.wait(5):
                raise RuntimeError("test release timed out")
            return port

        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=connect, sleep_fn=lambda _seconds: None,
        )
        click_quick_control(self.window, "configurationFinalize")
        worker = coordinator.instrument_worker
        self.assertIsNotNone(worker)
        try:
            self.assertTrue(started.wait(5000))
            # 不先处理排队事件：连接仍在阻塞，关窗只应打开确认层。
            self.assertFalse(self.wizard.close_binding.requestClose())
            self.assertTrue(self.wizard.closeConfirmationOpen)
            release.set()
            self.assertTrue(worker.wait(5000))
            self.app.processEvents()
            self.assertTrue(self.wizard._handoff_deferred)
            self.assertEqual(self.wizard.page, "test")
            self.assertIs(coordinator.prepared_run, worker.prepared_run)
            self.assertIsNone(coordinator.instrument_worker)
            self.assertEqual(port.close_calls, 0)
            self.click("cancelWizardClose")
            self.assertEqual(self.wizard.page, "cable_loss")
            self.assertIs(coordinator.instrument_ctrl, port)
            self.assertFalse(self.wizard._handoff_deferred)
            self.assertEqual(port.close_calls, 0)
            self.assertFalse(coordinator.controller.is_busy)
        finally:
            release.set()
            if isValid(worker):
                self.assertTrue(worker.wait(5000))

    def test_confirm_close_discards_queued_connection_before_window_actions(self):
        coordinator = self.open_saved_test_configuration()
        port = _ConnectedPort()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run, connect_factory=lambda _run: port, sleep_fn=lambda _seconds: None,
        )
        click_quick_control(self.window, "configurationFinalize")
        worker = coordinator.instrument_worker
        self.assertIsNotNone(worker)
        pending = worker.prepared_run.run_directory
        self.assertTrue(worker.wait(5000))
        # 直接走公开关窗协议，避免 window.close() 内部先消费排队的业务结果。
        self.assertFalse(self.wizard.close_binding.requestClose())
        self.assertTrue(self.wizard.closeConfirmationOpen)
        self.wizard.confirmClose(True)
        self.app.processEvents()
        self.assertFalse(self.window.isVisible(), self.wizard.message)
        self.assertEqual(self.wizard.page, "test")
        self.assertIsNone(coordinator.prepared_run)
        self.assertIsNone(coordinator.instrument_ctrl)
        self.assertIsNone(coordinator.instrument_worker)
        self.assertFalse(coordinator.has_unreleased_ports())
        self.assertEqual(port.close_calls, 1)
        self.assertFalse(pending.exists())

    def test_rack_transition_uses_selected_instrument_identities_and_rectangles(self):
        wizard = self.wizard
        self.window.resize(1000, 680)
        registry = migrated_registry()
        registry.upsert(InstrumentIdentity.from_idn(SMW_IDN), role="signal_generator")
        registry.upsert(InstrumentIdentity.from_idn(CEYEAR_IDN), role="spectrum_analyzer")
        wizard.discovery.scanner_factory = lambda _mode: build_scanner(
            registry=registry, mode=SCAN_MODE_SIMULATED, timeout_s=0.02,
            responses={
                ("192.168.1.201", 5025): SMW_IDN,
                ("192.168.1.202", 5025): CEYEAR_IDN,
                ("192.168.1.102", 5555): DP832A_IDN,
            },
        )
        self.click("welcomeWithoutDriver")
        self.scan_devices()
        self.click("discoverySelectAll")
        transition = quick_control(self.window, "wizardCardTransition")

        def rect(name):
            item = quick_control(self.window, name)
            return item.mapRectToItem(transition, QRectF(0, 0, item.width(), item.height()))

        def animation_rects():
            return {entry["role"]: (entry["from"], entry["to"])
                    for entry in transition.property("cards").toVariant()}

        destinations = {"signal_generator": "rackSignalSource", "spectrum_analyzer": "rackSpectrumAnalyzer"}
        for include_power in (False, True):
            with self.subTest(include_power=include_power):
                if include_power:
                    self.click("discoverySelectAll")
                    self.assertTrue(
                        wait_for_quick(
                            lambda: len(wizard.discovery.selectedCards) == 3, 2000
                        ),
                        "返回后发现页的全选没有重新选中电源",
                    )
                else:
                    for choice in wizard.discovery.selectedCards:
                        if choice["role"] == "power_supply":
                            wizard.discovery.select(choice["key"], False)
                cards = wizard.discovery.selectedCards
                origins = {card["role"]: rect("discovered_" + card["key"]) for card in cards}
                expected_roles = set(destinations) | ({"power_supply"} if include_power else set())
                self.assertEqual(set(origins), expected_roles)
                target_names = dict(destinations)
                for card in cards:
                    if card["role"] == "power_supply":
                        target_names[card["role"]] = "tray_" + card["supply"]
                self.click("discoveryApply")
                self.assertEqual(self.wizard.page, "rack")
                QTest.qWait(50)
                ends = {role: rect(name) for role, name in target_names.items()}
                self.assertTrue(transition.property("running"))
                self.assertEqual(animation_rects(), {role: (origins[role], ends[role]) for role in origins})
                click_quick_control(self.window, "rackBack")
                self.assertEqual(self.wizard.page, "rack")
                self.assertTrue(transition.property("running"))
                returned = {card["role"]: rect("discovered_" + card["key"]) for card in cards}
                self.assertEqual(animation_rects(), {role: (ends[role], returned[role]) for role in origins})
                self.wait_for_page("discovery")
                self.assertFalse(transition.property("running"))
                self.assertEqual(wizard.discovery.selectedCards, cards)
                self.assertEqual(wizard.discovery.state["status"], "")
                self.assertFalse(quick_control(self.window, "discoveryStatus").isVisible())
                self.assertFalse(quick_control(self.window, "discoveryDeal").property("running"))
                self.assertEqual(
                    {card["role"]: rect("discovered_" + card["key"]) for card in cards},
                    returned,
                )
        self.click("wizardMotion")
        self.assertFalse(transition.property("running"))

    def test_power_card_morph_uses_rack_and_form_rectangles_and_back_is_static(self):
        self.open_saved_test_configuration()
        self.click("configurationBack")
        self.click("powerBack")
        transition = quick_control(self.window, "wizardCardTransition")
        # Widgets 的“上一步”直接回到排布页，不再反向播放卡片展开。
        self.assertFalse(transition.property("running"))
        self.click("rackNext")
        self.assertEqual(self.wizard.page, "power")
        self.assertTrue(transition.property("running"))
        self.assertTrue(transition.property("powerMorph"))
        morph = quick_control(self.window, "wizardPowerMorph")
        self.assertTrue(morph.isVisible())
        QTest.qWait(100)
        self.assertGreater(transition.property("progress"), 0)
        self.assertLess(transition.property("progress"), 1)
        self.assertAlmostEqual(morph.property("progress"),
                               transition.property("progress"), places=3)
        self.click("powerBack")
        self.assertEqual(self.wizard.page, "rack")
        self.assertFalse(transition.property("running"))
        self.click("wizardMotion")
        self.assertFalse(transition.property("running"))
        self.click("rackNext")
        self.assertEqual(self.wizard.page, "power")
        self.assertFalse(transition.property("running"))
        self.assertEqual(self.wizard.power.rack_slots(), {"DP8B1519": 0})

    def test_return_preserves_discovery_scroll_and_bindings_without_redealing(self):
        wizard = self.wizard
        self.window.resize(760, 500)
        wizard.motionEnabled = False
        registry = migrated_registry()
        registry.upsert(InstrumentIdentity.from_idn(SMW_IDN), role="signal_generator")
        registry.upsert(InstrumentIdentity.from_idn(CEYEAR_IDN), role="spectrum_analyzer")
        wizard.discovery.scanner_factory = lambda _mode: build_scanner(
            registry=registry, mode=SCAN_MODE_SIMULATED, timeout_s=0.02,
            responses={
                ("192.168.1.102", 5555): DP832A_IDN,
                ("192.168.1.201", 5025): SMW_IDN,
                ("192.168.1.202", 5025): CEYEAR_IDN,
                ("192.168.1.150", 5025): "Keysight Technologies,N9020A,MY51234567,A.18.21",
                ("192.168.1.151", 5025): "Keysight Technologies,N9020A,MY51234568,A.18.21",
            },
        )
        self.click("welcomeWithoutDriver")
        self.scan_devices()
        self.click("discoverySelectAll")
        devices = quick_control(self.window, "discoveryDevices")
        self.assertGreater(devices.property("contentHeight"), devices.height())
        devices.setProperty("contentY", 100)
        self.app.processEvents()
        original_scroll = devices.property("contentY")
        self.assertGreater(original_scroll, 0)
        transition = quick_control(self.window, "wizardCardTransition")
        cards = wizard.discovery.selectedCards
        self.assertTrue(cards)

        def discovery_rect(card):
            item = quick_control(self.window, "discovered_" + card["key"])
            return item.mapRectToItem(transition, QRectF(0, 0, item.width(), item.height()))

        original = {card["key"]: discovery_rect(card) for card in cards}
        wizard.motionEnabled = True
        self.click("discoveryApply")
        click_quick_control(self.window, "rackBack")
        self.assertTrue(transition.property("running"))
        self.assertEqual(
            [record["to"] for record in transition.property("cards").toVariant()],
            list(original.values()),
        )
        # Resize interrupts the flight, but the pending Back still completes once.
        self.window.resize(770, 500)
        self.wait_for_page("discovery")
        self.assertFalse(transition.property("running"))
        self.assertEqual(devices.property("contentY"), original_scroll)
        self.assertEqual(wizard.discovery.selectedCards, cards)
        self.assertFalse(quick_control(self.window, "discoveryDeal").property("running"))

    def test_back_to_power_and_test_preserves_scroll_and_edits(self):
        wizard = self.wizard
        self.window.resize(760, 400)
        wizard.motionEnabled = False
        self.click("welcomeWithoutDriver")
        self.scan_devices()
        self.click("discoverySelectAll")
        self.click("discoveryApply")
        self.assertEqual(wizard.page, "rack")
        wizard.rack.place("DP8B1519", 0)
        wizard.rack.place("DP8B0885", 6)
        self.click("rackNext")
        power_scroll = quick_control(self.window, "powerScrollView").property("contentItem")
        self.assertGreater(power_scroll.property("contentHeight"), power_scroll.height() + 30)
        power_scroll.setProperty("contentY", 30)
        wizard.power.role("DP8B1519", "CH1", "dut")
        wizard.power.edit("DP8B1519", "CH1", "voltage", "12.5")
        self.click("powerNext")
        test_scroll = quick_control(self.window, "testConfigurationScrollView").property("contentItem")
        self.assertGreater(test_scroll.property("contentHeight"), test_scroll.height() + 80)
        test_scroll.setProperty("contentY", 80)

        self.click("configurationBack")
        self.assertEqual(power_scroll.property("contentY"), 30)
        self.assertEqual(wizard.power.devices["DP8B1519"]["channels"]["CH1"]["voltage"], "12.5")
        self.click("powerNext")
        self.assertEqual(test_scroll.property("contentY"), 80)

        self.click("configurationBack")
        self.click("powerBack")
        self.assertEqual(wizard.rack.slots(), {"DP8B1519": 0, "DP8B0885": 6})
        self.assertEqual(quick_control(self.window, "rackTitle").opacity(), 1)
        self.assertFalse(quick_control(self.window, "wizardCardTransition").property("running"))
        self.click("rackNext")
        self.assertEqual(power_scroll.property("contentY"), power_scroll.property("originY"))

    def test_rebuilding_the_window_repeatedly_leaves_no_reference_cycle_to_the_root(self):
        """反复装、拆窗口不得把已销毁的 QML 根窗口留在引用环里。

        旧实现让 ``workspace.window`` 强引用根窗口，QML 一侧又反过来引用工作台，
        两者构成只能由循环 GC 回收的环。同进程再装窗口时，回收恰好落在 QML 装配
        中途，Qt 仍在使用已销毁的包装对象，进程以原生中止退出（本模块默认的第 5
        轮装配即可复现）。工作台改为弱引用后环断开，已销毁窗口的包装对象立即释放。
        """
        reports = []
        for round_index in range(6):
            with self.subTest(round=round_index):
                baseline = tuple(self.app.topLevelWindows())
                temporary = TemporaryDirectory()
                self.addCleanup(temporary.cleanup)
                paths = PathService(Path(temporary.name))
                shutil.copy2(Path(__file__).resolve().parents[2] / "config.mock.json",
                             paths.project_root)
                paths.config_file.write_text(json.dumps(_fully_valid_gui_config()), encoding="utf-8")
                engine, window, wizard = build_configuration_window(
                    paths=paths, scanner_factory=two_supply_factory,
                )
                window.show()
                self.app.processEvents()
                self.assertTrue(window.isVisible())
                self.assertIs(wizard.workspace.window, window)
                window.close()
                if wizard.closeConfirmationOpen:
                    wizard.confirmClose(True)
                self.app.processEvents()
                self.assertFalse(window.isVisible(), wizard.message)
                destruction = destroy_qml_window(window, engine, close=False)
                self.assertEqual(
                    [candidate for candidate in self.app.topLevelWindows() if candidate not in baseline], []
                )
                # 引擎删除后根窗口在 C++ 侧已销毁，工作台不得再交回一个失效的包装对象。
                self.assertIsNone(wizard.workspace.window)
                del engine, window, wizard
                # 公开销毁 + DeferredDelete 后，包装对象由引用计数立即释放。
                destruction.assert_released()
                reports.append(f"第 {round_index + 1} 轮：{destruction.report()}")
        self.assertEqual(len(reports), 6)
        print("QML 多轮装拆销毁证据\n" + "\n".join(reports))


class RootConfigurationRebuildTests(unittest.TestCase):
    """S1.4：真实装配下 1.0 根配置只读提示与显式备份重建。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QGuiApplication.instance() or QGuiApplication([])

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = PathService(Path(temporary.name))
        shutil.copy2(
            Path(__file__).resolve().parents[2] / "config.mock.json",
            self.paths.project_root,
        )
        legacy = _fully_valid_gui_config()
        legacy["schema_version"] = "1.0"
        self.legacy_raw = json.dumps(
            legacy, ensure_ascii=False, indent=2
        ).encode("utf-8")
        self.paths.config_file.write_bytes(self.legacy_raw)
        self.template_path = self.paths.project_root / "config.default.json"
        self.template_path.write_text(
            json.dumps(_fully_valid_gui_config(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.engine, self.window, self.wizard = build_configuration_window(
            paths=self.paths, scanner_factory=two_supply_factory,
        )
        self.addCleanup(self.destroy_window)
        self._template_env = patch(
            "infrastructure.config.config_templates.load_env_value",
            return_value=None,
        )
        self._template_env.start()
        self.addCleanup(self._template_env.stop)
        self.window.show()
        self.app.processEvents()

    def destroy_window(self):
        if self.wizard is None:
            return
        window = self.wizard.workspace.window
        if window is not None and window.isVisible():
            window.close()
            if self.wizard.closeConfirmationOpen:
                self.wizard.confirmClose(True)
            self.app.processEvents()
            self.assertFalse(window.isVisible(), self.wizard.message)
        if not self.engine.is_destroyed:
            destruction = destroy_qml_window(window, self.engine, close=False)
            self.window = None
            self.engine = None
            self.wizard = None
            del window
            import gc

            gc.collect()
            destruction.assert_released()

    def _visible_control(self, name):
        deadline = monotonic() + 5
        while True:
            try:
                item = quick_control(self.window, name)
            except AssertionError:
                pass
            else:
                if item.isVisible() and item.width() > 0 and item.height() > 0:
                    return item
            if monotonic() >= deadline:
                self.fail(f"控件未就绪：{name}（页面 {self.wizard.page}）")
            self.app.processEvents()
            sleep(0.01)

    def _click(self, name):
        self._visible_control(name)
        click_quick_control(self.window, name)
        self.app.processEvents()

    def _start_retired_session(self):
        self._click("welcomeWithoutDriver")
        self.assertEqual(self.wizard.page, "discovery")
        self.assertTrue(self.wizard.configurationRebuildRequired)
        return self.wizard.coordinator

    def test_retired_root_load_and_explicit_rebuild_backs_up_then_writes_template(self):
        coordinator = self.wizard.coordinator
        adapter = coordinator.gui_data_service.configuration
        template = json.loads(self.template_path.read_text(encoding="utf-8"))
        with patch.object(adapter, "save", wraps=adapter.save) as save_spy:
            self._start_retired_session()
            self.assertTrue(coordinator.configuration_rebuild_required())
            self.assertIsNotNone(coordinator.editing_read_only_reason())
            self.assertFalse(self.wizard.test.state["editable"])
            self.assertEqual(self.paths.config_file.read_bytes(), self.legacy_raw)
            self.assertFalse(
                (self.paths.project_root / "config_backups").exists()
            )
            save_spy.assert_not_called()
            self._visible_control("configurationRebuildButton")
            self.assertIn(
                "1.0 已停止支持",
                quick_control(self.window, "configurationRebuildText").property("text"),
            )
            self.assertIn(
                "备份", quick_control(self.window, "configurationRebuildText").property("text")
            )

            self._click("configurationRebuildButton")
            self.app.processEvents()

            save_spy.assert_called_once()
            written = save_spy.call_args[0][0]
            self.assertEqual(written, template)
            self.assertIsNot(written, template)
            saved = json.loads(self.paths.config_file.read_text(encoding="utf-8"))
            self.assertEqual(saved, template)
            self.assertEqual(saved["schema_version"], "1.2")
            backups = sorted(
                (self.paths.project_root / "config_backups").iterdir()
            )
            self.assertEqual(len(backups), 1)
            self.assertRegex(
                backups[0].name, r"^config\.json\.1\.0\.\d{8}T\d{6}Z\.json$"
            )
            self.assertEqual(backups[0].read_bytes(), self.legacy_raw)
            self.assertFalse(coordinator.configuration_rebuild_required())
            self.assertFalse(self.wizard.configurationRebuildRequired)
            self.assertIsNone(coordinator.editing_read_only_reason())
            self.assertTrue(self.wizard.test.state["editable"])
            self.assertTrue(self.wizard.power.state["editable"])
            self.assertEqual(coordinator.config["schema_version"], "1.2")
            self.assertEqual(coordinator.config["test_plan"], template["test_plan"])
            self.assertEqual(
                coordinator.config["test_frequencies"], template["test_frequencies"]
            )
            self.assertIn("config_backups", self.wizard.message)
            self.app.processEvents()
            self.assertFalse(
                quick_control(self.window, "configurationRebuildPrompt").isVisible()
            )

    def test_invalid_templates_fail_without_save_backup_or_state_change(self):
        coordinator = self._start_retired_session()
        adapter = coordinator.gui_data_service.configuration
        invalid_document = _fully_valid_gui_config()
        invalid_document["test_plan"]["frequencies"]["values"] = []
        mixed_test_plan = _fully_valid_gui_config()
        mixed_test_plan["test_plan"]["schema_version"] = "1.1"
        mixed_run_mapping = _fully_valid_gui_config()
        mixed_run_mapping["run_mapping"]["schema_version"] = "1.1"
        cases = (
            ("not_current", {"schema_version": "1.1"}),
            ("non_mapping", [["schema_version", "1.2"]]),
            ("missing_formal_sections", {"schema_version": "1.2"}),
            ("validation_issue", invalid_document),
            ("mixed_test_plan_version", mixed_test_plan),
            ("mixed_run_mapping_version", mixed_run_mapping),
        )
        with patch.object(adapter, "save", wraps=adapter.save) as save_spy:
            for label, document in cases:
                with self.subTest(label=label):
                    self.template_path.write_text(
                        json.dumps(document, ensure_ascii=False), encoding="utf-8"
                    )
                    before_config = copy.deepcopy(coordinator.config)
                    before_fields = copy.deepcopy(self.wizard.test.fields)
                    before_devices = copy.deepcopy(self.wizard.power.devices)
                    self.wizard.report_message("")
                    self.app.processEvents()

                    self._click("configurationRebuildButton")
                    self.app.processEvents()

                    save_spy.assert_not_called()
                    self.assertEqual(
                        self.paths.config_file.read_bytes(), self.legacy_raw
                    )
                    self.assertFalse(
                        (self.paths.project_root / "config_backups").exists()
                    )
                    self.assertTrue(coordinator.configuration_rebuild_required())
                    self.assertTrue(self.wizard.configurationRebuildRequired)
                    self.assertIsNotNone(coordinator.editing_read_only_reason())
                    self.assertFalse(self.wizard.test.state["editable"])
                    self.assertEqual(coordinator.config, before_config)
                    self.assertEqual(self.wizard.test.fields, before_fields)
                    self.assertEqual(self.wizard.power.devices, before_devices)
                    self.assertIn("配置重建", self.wizard.message)
                    if label.startswith("mixed_"):
                        self.assertIn("schema_version", self.wizard.message)
                        self.assertIn("必须同为当前 1.2", self.wizard.message)
                    self.assertTrue(
                        quick_control(
                            self.window, "configurationRebuildPrompt"
                        ).isVisible()
                    )

    def test_backup_and_write_failures_keep_original_retired_file(self):
        coordinator = self._start_retired_session()
        backups = self.paths.project_root / "config_backups"
        backup_error = OSError("备份失败")
        with patch(
            "infrastructure.config.json_config_repository.shutil.copy2",
            side_effect=backup_error,
        ):
            self._click("configurationRebuildButton")
            self.app.processEvents()
        backup_error.__traceback__ = None
        self.assertEqual(self.paths.config_file.read_bytes(), self.legacy_raw)
        self.assertTrue(coordinator.configuration_rebuild_required())
        self.assertIsNotNone(coordinator.editing_read_only_reason())
        self.assertFalse(self.wizard.test.state["editable"])
        self.assertIn("配置重建", self.wizard.message)
        self.assertTrue(
            not backups.exists() or not any(backups.iterdir())
        )

        write_error = OSError("写回失败")
        with patch(
            "infrastructure.config.json_config_repository.write_json_atomic",
            side_effect=write_error,
        ):
            self._click("configurationRebuildButton")
            self.app.processEvents()
        write_error.__traceback__ = None
        self.assertEqual(self.paths.config_file.read_bytes(), self.legacy_raw)
        self.assertTrue(coordinator.configuration_rebuild_required())
        self.assertIsNotNone(coordinator.editing_read_only_reason())
        self.assertFalse(self.wizard.test.state["editable"])
        self.assertIn("写回失败", self.wizard.message)
        entries = sorted(backups.iterdir())
        self.assertEqual(len(entries), 1)
        self.assertRegex(
            entries[0].name, r"^config\.json\.1\.0\.\d{8}T\d{6}Z\.json$"
        )
        self.assertEqual(entries[0].read_bytes(), self.legacy_raw)


    def test_named_1_0_snapshot_load_is_rejected_as_read_only_draft_or_root_rebuild(self):
        """S1.5：1.0 命名快照只拒绝加载，不回填草稿/页面，也不写快照或根配置。"""
        coordinator = self.wizard.coordinator
        adapter = coordinator.gui_data_service.configuration
        repository = coordinator.configuration_snapshots
        legacy = _fully_valid_gui_config()
        legacy["schema_version"] = "1.0"
        snapshot = repository.save("Legacy snapshot", legacy)
        snapshot_path = Path(snapshot.configuration_path)
        snapshot_raw = snapshot_path.read_bytes()
        coordinator.load_configuration()
        self.assertTrue(coordinator.configuration_rebuild_required())
        config_ref = coordinator.config
        before_config = copy.deepcopy(coordinator.config)
        before_fields = copy.deepcopy(self.wizard.test.fields)
        before_devices = copy.deepcopy(self.wizard.power.devices)
        before_test_state = copy.deepcopy(self.wizard.test.state)
        before_power_state = copy.deepcopy(self.wizard.power.state)
        before_rack_state = copy.deepcopy(self.wizard.rack.state)
        before_entries = repository.list()
        prepare = Mock()

        with patch.object(repository, "save", wraps=repository.save) as snapshot_save_spy, \
                patch.object(adapter, "save", wraps=adapter.save) as root_save_spy:
            self.assertFalse(
                coordinator.load_named_configuration(
                    snapshot.configuration_path,
                    display_name=snapshot.display_name,
                    prepare_projection=prepare,
                )
            )
            self._click("welcomeLoadSnapshot")
            index = next(
                i
                for i, entry in enumerate(repository.list())
                if entry.display_name == snapshot.display_name
            )
            self._click(f"snapshotRow{index}")
            self._click("snapshotLoad")
            self.app.processEvents()

            self.assertIn("停止支持", str(coordinator.last_load_error))
            self.assertIn("加载配置失败", self.wizard.message)
            self.assertEqual(self.wizard.page, "welcome")
            self.assertFalse(self.wizard.snapshotPickerOpen)
            self.assertIs(coordinator.config, config_ref)
            self.assertEqual(coordinator.config, before_config)
            self.assertEqual(self.wizard.test.fields, before_fields)
            self.assertEqual(self.wizard.power.devices, before_devices)
            self.assertEqual(self.wizard.test.state, before_test_state)
            self.assertEqual(self.wizard.power.state, before_power_state)
            self.assertEqual(self.wizard.rack.state, before_rack_state)
            self.assertTrue(coordinator.configuration_rebuild_required())
            self.assertTrue(self.wizard.configurationRebuildRequired)
            prepare.assert_not_called()
            snapshot_save_spy.assert_not_called()
            root_save_spy.assert_not_called()
            self.assertEqual(repository.list(), before_entries)
            self.assertEqual(snapshot_path.read_bytes(), snapshot_raw)
            self.assertEqual(self.paths.config_file.read_bytes(), self.legacy_raw)
            self.assertFalse(
                (self.paths.project_root / "config_backups").exists()
            )


class _MigrationWizardHarness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QGuiApplication.instance() or QGuiApplication([])

    def _build(self, template_document=None, root_document=None):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = PathService(Path(temporary.name))
        template = template_document or json.loads(
            (Path(__file__).resolve().parents[2] / "config.mock.json").read_text(
                encoding="utf-8"
            )
        )
        (self.paths.project_root / "config.mock.json").write_text(
            json.dumps(template, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.paths.config_file.write_text(
            json.dumps(
                root_document or _fully_valid_gui_config(),
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.engine, self.window, self.wizard = build_configuration_window(
            paths=self.paths, scanner_factory=two_supply_factory,
        )
        self.addCleanup(self.destroy_window)
        self.window.show()
        self.app.processEvents()

    def destroy_window(self):
        if self.wizard is None:
            return
        window = self.wizard.workspace.window
        if window is not None and window.isVisible():
            window.close()
            if self.wizard.closeConfirmationOpen:
                self.wizard.confirmClose(True)
            self.app.processEvents()
            self.assertFalse(window.isVisible(), self.wizard.message)
        if not self.engine.is_destroyed:
            destruction = destroy_qml_window(window, self.engine, close=False)
            self.window = None
            self.engine = None
            self.wizard = None
            del window
            import gc

            gc.collect()
            destruction.assert_released()

    def visible_control(self, name):
        deadline = monotonic() + 5
        while True:
            try:
                item = quick_control(self.window, name)
            except AssertionError:
                pass
            else:
                if item.isVisible() and item.width() > 0 and item.height() > 0:
                    return item
            if monotonic() >= deadline:
                self.fail(f"控件未就绪：{name}（页面 {self.wizard.page}）")
            self.app.processEvents()
            sleep(0.01)

    def click(self, name):
        self.visible_control(name)
        click_quick_control(self.window, name)
        self.app.processEvents()

    def migration_dialog(self):
        dialog = self.window.findChild(QObject, "configurationMigrationDialog")
        self.assertIsNotNone(dialog)
        return dialog

    def _legacy_document(self):
        fixture = (
            Path(__file__).resolve().parents[1]
            / "fixtures"
            / "power_supply_identity"
            / "config_one_supply.json"
        )
        return json.loads(fixture.read_text(encoding="utf-8"))

    def _fill_migration_inputs(self):
        dialog = self.migration_dialog()
        deadline = monotonic() + 5
        previous_geometry = None
        stable_samples = 0
        while stable_samples < 3:
            self.app.processEvents()
            geometry = tuple(
                float(dialog.property(name))
                for name in ("x", "y", "width", "height")
            )
            if dialog.property("visible") and geometry == previous_geometry:
                stable_samples += 1
            else:
                stable_samples = 0
            previous_geometry = geometry
            if monotonic() >= deadline:
                self.fail("配置迁移对话框未完成定位")
            sleep(0.01)

        self.click("migrationPowerReferenceConfirm")
        checkbox = self.visible_control("migrationPowerReferenceConfirm")
        self.assertTrue(checkbox.property("checked"), "迁移功率参考复选框未勾选")
        field = self.visible_control("migrationMaxInputPowerField")
        field.setProperty("text", "12.5")
        self.app.processEvents()

    def _assert_finalization_after_migration_creates_run(self, coordinator):
        page = coordinator._configuration_editing.test_config_page
        if "driver_gain" in page.input_errors():
            # 迁移夹具启用了驱动模式但未填写增益；运行前按界面要求补全该可编辑输入。
            page.driver_gain.setText("20.0")
            page.changed.emit()
        port = _ConnectedPort()
        coordinator._instrument_worker_factory = lambda run: InstrumentWorker(
            run,
            connect_factory=lambda _run: port,
            sleep_fn=lambda _seconds: None,
        )
        self.assertTrue(
            coordinator.finalize_configuration(self.wizard.connection.bind),
            (
                self.wizard.message,
                getattr(coordinator, "state", None),
                coordinator._configuration_editing.last_save_error,
            ),
        )
        worker = coordinator.instrument_worker
        self.assertIsNotNone(worker)
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        run = coordinator.prepared_run
        self.assertIsNotNone(run)
        self.assertIs(run, worker.prepared_run)
        self.assertIs(coordinator.instrument_ctrl, port)
        self.assertEqual(coordinator.config["schema_version"], "1.2")
        self.assertFalse(coordinator.migration_pending)

    def _post_write_partial_result(self):
        issue = ConfigurationMigrationIssue(
            code="configuration.migration.post_write_validation",
            path="driver_mode.max_input_power",
            message="写后校验发现问题",
        )
        return ConfigurationMigrationResult(
            status=ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
            failure_stage=ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION,
            failure_reason=ConfigurationMigrationFailureReason(
                code="configuration.migration.post_write_validation",
                message="写后校验未通过",
            ),
            validation_issues=(issue,),
        )


class RootConfigurationMigrationWizardTests(_MigrationWizardHarness):
    """S3.6：真实组装窗口中的根 1.1 预览、取消、重开与确认写回。"""

    def test_root_1_1_preview_blocks_save_and_quick_controls_confirm_upgrade(self):
        legacy = self._legacy_document()
        self._build(root_document=legacy)
        wizard = self.wizard
        coordinator = wizard.coordinator
        adapter = coordinator.gui_data_service.configuration
        raw = self.paths.config_file.read_bytes()

        with patch.object(adapter, "save", wraps=adapter.save) as save_spy:
            loaded = coordinator.load_configuration()
            self.app.processEvents()
            self.assertEqual(loaded["schema_version"], "1.1")
            self.assertTrue(coordinator.migration_pending)
            self.assertTrue(wizard.migrationPending)
            self.assertTrue(self.migration_dialog().property("visible"))
            self.assertTrue(quick_control(self.window, "migrationEntryButton").isEnabled())
            self.assertTrue(self.visible_control("migrationPowerReferenceConfirm").isVisible())
            migration_power_field = self.visible_control("migrationMaxInputPowerField")
            self.assertTrue(migration_power_field.isVisible())
            placeholder = migration_power_field.property("placeholderText")
            self.assertIn("dBm", placeholder)
            self.assertNotIn("（W）", placeholder)
            save_spy.assert_not_called()
            self.assertEqual(self.paths.config_file.read_bytes(), raw)

            self.assertFalse(coordinator.save_configuration())
            outcome = coordinator.save_named_configuration("确认前不得写入")
            self.assertFalse(outcome.configuration_saved)
            self.assertIsNone(outcome.snapshot)
            save_spy.assert_not_called()
            self.assertEqual(self.paths.config_file.read_bytes(), raw)

            self.click("migrationCancelButton")
            self.assertFalse(coordinator.migration_pending)
            self.assertFalse(wizard.migrationPending)
            self.assertFalse(self.migration_dialog().property("visible"))
            self.assertFalse(quick_control(self.window, "migrationEntryButton").isEnabled())
            self.assertEqual(self.paths.config_file.read_bytes(), raw)
            save_spy.assert_not_called()

            self.assertTrue(coordinator.request_configuration_migration_preview())
            self.app.processEvents()
            self.assertTrue(wizard.migrationPending)
            self.assertTrue(quick_control(self.window, "migrationEntryButton").isEnabled())
            self.assertTrue(self.migration_dialog().property("visible"))

            self._fill_migration_inputs()
            self.click("migrationConfirmButton")

            save_spy.assert_called_once()
            self.assertFalse(coordinator.migration_pending)
            self.assertFalse(wizard.migrationPending)
            self.assertFalse(self.migration_dialog().property("visible"))
            saved = json.loads(self.paths.config_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["schema_version"], "1.2")
            self.assertEqual(coordinator.config["schema_version"], "1.2")
            backups = sorted((self.paths.project_root / "config_backups").glob("config.json.1.1.*.json"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), raw)
            audit_path = self.paths.test_results_dir / "configuration_migration_log.json"
            self.assertTrue(audit_path.is_file())
            events = json.loads(audit_path.read_text(encoding="utf-8"))["events"]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["source"], "root_config")

    def test_cancelled_root_preview_reopens_on_save_gate_failure_without_writing(self):
        legacy = self._legacy_document()
        self._build(root_document=legacy)
        wizard = self.wizard
        coordinator = wizard.coordinator
        adapter = coordinator.gui_data_service.configuration
        raw = self.paths.config_file.read_bytes()
        with patch.object(adapter, "save", wraps=adapter.save) as save_spy:
            coordinator.load_configuration()
            self.app.processEvents()
            self.assertTrue(coordinator.migration_pending)
            self.click("migrationCancelButton")
            self.assertFalse(coordinator.migration_pending)
            self.assertFalse(wizard.migrationPending)
            self.assertFalse(
                quick_control(self.window, "migrationEntryButton").isEnabled()
            )

            self.assertFalse(coordinator.save_configuration())
            self.app.processEvents()

            for hint in ("升级", "预览", "确认"):
                self.assertIn(hint, str(coordinator.last_save_error))
            self.assertTrue(coordinator.migration_pending)
            self.assertTrue(wizard.migrationPending)
            self.assertTrue(
                quick_control(self.window, "migrationEntryButton").isEnabled()
            )
            self.assertTrue(self.migration_dialog().property("visible"))
            save_spy.assert_not_called()
            self.assertEqual(self.paths.config_file.read_bytes(), raw)
            self.assertEqual(coordinator.config["schema_version"], "1.1")

    def test_root_confirm_upgrade_then_run_creation_succeeds(self):
        self._build(root_document=self._legacy_document())
        wizard = self.wizard
        coordinator = wizard.coordinator
        coordinator.load_configuration()
        self.app.processEvents()
        self._fill_migration_inputs()
        self.click("migrationConfirmButton")

        self.assertFalse(coordinator.migration_pending)
        self.assertFalse(wizard.migrationPending)
        self.assertEqual(coordinator.config["schema_version"], "1.2")

        self._assert_finalization_after_migration_creates_run(coordinator)

    def test_window_migration_observer_unregisters_on_replacement_and_destroy(self):
        self._build(root_document=self._legacy_document())
        wizard = self.wizard
        coordinator = wizard.coordinator
        self.assertTrue(
            any(
                getattr(observer, "__self__", None) is wizard
                for observer in coordinator._migration_state_observers
            )
        )

        replaced_unregister = Mock()
        replacement = SimpleNamespace(
            migration_pending=False,
            migration_preview=None,
            migration_result=None,
            migration_message="",
            add_migration_state_observer=Mock(return_value=replaced_unregister),
        )
        wizard.coordinator = replacement
        self.assertFalse(
            any(
                getattr(observer, "__self__", None) is wizard
                for observer in coordinator._migration_state_observers
            )
        )
        replacement.add_migration_state_observer.assert_called_once_with(
            wizard._on_migration_state_changed
        )

        wizard.coordinator = coordinator
        replaced_unregister.assert_called_once_with()
        self.assertTrue(
            any(
                getattr(observer, "__self__", None) is wizard
                for observer in coordinator._migration_state_observers
            )
        )

        self.destroy_window()
        self.assertFalse(
            any(
                getattr(observer, "__self__", None) is wizard
                for observer in coordinator._migration_state_observers
            )
        )

    def test_confirm_keeps_bound_preview_when_source_changed_after_preview(self):
        legacy = self._legacy_document()
        self._build(root_document=legacy)
        wizard = self.wizard
        coordinator = wizard.coordinator
        raw = self.paths.config_file.read_bytes()
        adapter = coordinator.gui_data_service.configuration
        with patch.object(adapter, "save", wraps=adapter.save) as save_spy:
            coordinator.load_configuration()
            self.app.processEvents()
            bound_preview = coordinator.migration_preview
            self.assertTrue(coordinator.migration_pending)

            changed = copy.deepcopy(legacy)
            changed["test_frequencies"] = [1.0]
            self.paths.config_file.write_text(
                json.dumps(changed, indent=4, ensure_ascii=False),
                encoding="utf-8",
            )
            changed_bytes = self.paths.config_file.read_bytes()
            self.assertNotEqual(changed_bytes, raw)

            self._fill_migration_inputs()
            self.click("migrationConfirmButton")
            self.app.processEvents()

            save_spy.assert_not_called()
            self.assertTrue(coordinator.migration_pending)
            self.assertTrue(wizard.migrationPending)
            self.assertIs(coordinator.migration_preview, bound_preview)
            self.assertEqual(coordinator.config["test_frequencies"], [2.4, 2.5])
            self.assertEqual(self.paths.config_file.read_bytes(), changed_bytes)
            self.assertFalse((self.paths.project_root / "config_backups").exists())
            self.assertFalse(
                (self.paths.test_results_dir / "configuration_migration_log.json").exists()
            )
            self.assertIn("不一致", wizard.migrationMessage)
            self.assertTrue(coordinator.request_configuration_migration_preview())
            self.assertIs(coordinator.migration_preview, bound_preview)

    def test_post_write_validation_partial_success_shows_stage_and_issue_outside_dialog(self):
        self._build(root_document=self._legacy_document())
        wizard = self.wizard
        coordinator = wizard.coordinator
        executor = Mock(return_value=self._post_write_partial_result())
        with patch.object(
            coordinator._configuration_editing,
            "_configuration_migration_execute_root",
            executor,
        ):
            coordinator.load_configuration()
            self.app.processEvents()
            self._fill_migration_inputs()
            self.click("migrationConfirmButton")
            self.app.processEvents()

            self.assertFalse(coordinator.migration_pending)
            self.assertFalse(wizard.migrationPending)
            self.assertFalse(self.migration_dialog().property("visible"))
            message_item = quick_control(self.window, "wizardMessage")
            self.assertTrue(message_item.isVisible())
            message = message_item.property("text")
            self.assertIn("升级已写入但写后校验未通过，备份已保留", message)
            self.assertIn("driver_mode.max_input_power", message)
            self.assertIn("写后校验发现问题", message)
            self.assertNotIn("审计失败", message)
            self.assertEqual(coordinator.config["schema_version"], "1.2")
            executor.assert_called_once()

    def test_overflowing_max_input_power_text_is_rejected_without_execution(self):
        legacy = self._legacy_document()
        self._build(root_document=legacy)
        wizard = self.wizard
        coordinator = wizard.coordinator
        adapter = coordinator.gui_data_service.configuration
        raw = self.paths.config_file.read_bytes()
        executor = Mock()
        with patch.object(adapter, "save", wraps=adapter.save) as save_spy, patch.object(
            coordinator._configuration_editing,
            "_configuration_migration_execute_root",
            executor,
        ):
            coordinator.load_configuration()
            self.app.processEvents()
            self.click("migrationPowerReferenceConfirm")
            field = self.visible_control("migrationMaxInputPowerField")
            field.setProperty("text", "9" * 4000)
            self.app.processEvents()
            self.click("migrationConfirmButton")
            self.app.processEvents()

            executor.assert_not_called()
            save_spy.assert_not_called()
            self.assertTrue(coordinator.migration_pending)
            self.assertTrue(wizard.migrationPending)
            self.assertTrue(self.migration_dialog().property("visible"))
            self.assertIn("有限数值", wizard.message)
            self.assertEqual(self.paths.config_file.read_bytes(), raw)


class SnapshotConfigurationMigrationWizardTests(_MigrationWizardHarness):
    """S3.6：真实组装窗口中的命名快照延迟回填、取消与原地升级。"""

    def test_snapshot_1_1_preview_defers_backfill_and_confirm_upgrades_in_place(self):
        self._build()
        wizard = self.wizard
        coordinator = wizard.coordinator
        legacy = self._legacy_document()
        repository = coordinator.configuration_snapshots
        snapshot = repository.save(
            "旧版快照", legacy, rack_slots={"DP8B1519": 4},
        )
        raw = snapshot.configuration_path.read_bytes()
        original_config = copy.deepcopy(coordinator.config)
        archive_root = snapshot.directory.parent / ".archive"

        wizard.load_snapshot(snapshot)
        self.app.processEvents()

        self.assertTrue(coordinator.migration_pending)
        self.assertTrue(wizard.migrationPending)
        self.assertEqual(wizard.page, "welcome")
        self.assertEqual(coordinator.config, original_config)
        self.assertEqual(snapshot.configuration_path.read_bytes(), raw)
        self.assertFalse(archive_root.exists())
        self.assertTrue(self.migration_dialog().property("visible"))

        self.click("migrationCancelButton")
        self.assertFalse(coordinator.migration_pending)
        self.assertFalse(wizard.migrationPending)
        self.assertEqual(wizard.page, "welcome")
        self.assertEqual(coordinator.config, original_config)
        self.assertEqual(snapshot.configuration_path.read_bytes(), raw)
        self.assertFalse(archive_root.exists())

        wizard.load_snapshot(snapshot)
        self.app.processEvents()
        self.assertTrue(coordinator.migration_pending)
        self.assertEqual(wizard.page, "welcome")
        self.assertEqual(coordinator.config, original_config)
        self.assertEqual(snapshot.configuration_path.read_bytes(), raw)

        self._fill_migration_inputs()
        self.click("migrationConfirmButton")
        self.app.processEvents()

        self.assertFalse(coordinator.migration_pending)
        self.assertFalse(wizard.migrationPending)
        self.assertEqual(wizard.page, "test")
        self.assertEqual(coordinator.config["schema_version"], "1.2")
        self.assertEqual(wizard.rack.slots(), {"DP8B1519": 4})
        entries = [entry for entry in repository.list() if entry.display_name == "旧版快照"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].directory, snapshot.directory)
        self.assertEqual(entries[0].rack_slots, {"DP8B1519": 4})
        upgraded = repository.load(entries[0].configuration_path)
        self.assertEqual(upgraded["schema_version"], "1.2")
        self.assertTrue(archive_root.is_dir())
        archived = list(archive_root.glob("旧版快照_*/*.json"))
        self.assertTrue(any(path.read_bytes() == raw for path in archived))

        self._assert_finalization_after_migration_creates_run(coordinator)

    def test_post_write_validation_partial_success_shows_issue_outside_dialog(self):
        self._build()
        wizard = self.wizard
        coordinator = wizard.coordinator
        legacy = self._legacy_document()
        snapshot = coordinator.configuration_snapshots.save(
            "旧版快照", legacy, rack_slots={"DP8B1519": 4},
        )
        executor = Mock(return_value=self._post_write_partial_result())
        with patch.object(
            coordinator._configuration_editing,
            "_configuration_migration_execute_snapshot",
            executor,
        ):
            wizard.load_snapshot(snapshot)
            self.app.processEvents()
            self.assertTrue(coordinator.migration_pending)
            self._fill_migration_inputs()
            self.click("migrationConfirmButton")
            self.app.processEvents()

            self.assertFalse(coordinator.migration_pending)
            self.assertFalse(wizard.migrationPending)
            self.assertFalse(self.migration_dialog().property("visible"))
            self.assertEqual(wizard.page, "test")
            self.assertEqual(coordinator.config["schema_version"], "1.2")
            self.assertEqual(wizard.rack.slots(), {"DP8B1519": 4})
            message_item = quick_control(self.window, "wizardMessage")
            self.assertTrue(message_item.isVisible())
            message = message_item.property("text")
            self.assertIn("升级已写入但写后校验未通过，备份已保留", message)
            self.assertIn("driver_mode.max_input_power", message)
            self.assertIn("写后校验发现问题", message)
            self.assertNotIn("审计失败", message)
            executor.assert_called_once()

    def test_template_1_1_snapshot_never_enters_in_place_upgrade(self):
        legacy = self._legacy_document()
        self._build(template_document=legacy)
        wizard = self.wizard
        coordinator = wizard.coordinator
        repository = coordinator.configuration_snapshots
        template = next(entry for entry in repository.list() if entry.is_template)
        original_bytes = template.configuration_path.read_bytes()
        executor = Mock()
        with patch.object(
            coordinator._configuration_editing,
            "_configuration_migration_execute_snapshot",
            executor,
        ):
            wizard.load_snapshot(template)
            self.app.processEvents()

            self.assertFalse(coordinator.migration_pending)
            self.assertFalse(wizard.migrationPending)
            self.assertEqual(wizard.page, "test")
            self.assertFalse(quick_control(self.window, "migrationEntryButton").isEnabled())
            executor.assert_not_called()
            self.assertEqual(template.configuration_path.read_bytes(), original_bytes)
            self.assertFalse((self.paths.configuration_snapshots_dir / ".archive").exists())
            self.assertFalse(
                (self.paths.test_results_dir / "configuration_migration_log.json").exists()
            )


class NoDriverMockPathTests(unittest.TestCase):
    def test_quick_preview_no_driver_mock_path_exits_cleanly(self):
        with TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, "-X", "faulthandler", "-u", "-m", __spec__.name, directory],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
                env=dict(os.environ, PYTHONIOENCODING="utf-8", QT_QPA_PLATFORM="offscreen",
                         QT_QUICK_BACKEND="software"),
            )
            print(result.stdout, end="", flush=True)
            if result.stderr:
                print(result.stderr, file=sys.stderr, end="", flush=True)
            print(f"G1_EXIT {result.returncode}", flush=True)
            self.assertEqual(result.returncode, 0, "--quick-preview process did not exit cleanly")
            self.assertTrue(any(line.startswith("G1_ARCHIVE ") for line in result.stdout.splitlines()),
                            "process exited without completing the Mock path")


def launch_no_driver_mock_path(directory):
    import launcher
    from infrastructure.logging.app_logging import setup_logging

    paths = PathService(Path(directory))
    shutil.copy2(Path(__file__).resolve().parents[2] / "config.mock.json", paths.project_root)
    shutil.copy2(paths.project_root / "config.mock.json", paths.config_file)
    test = IndependentWizardTests()
    archive = None
    pages = []

    def drive_window():
        nonlocal archive
        try:
            archive = test.run_no_driver_mock_path()
        except Exception:  # The Qt callback must forward assertion failures to the launcher.
            traceback.print_exc()
            if isValid(test.window) and test.window.isVisible():
                test.window.close()
                if test.wizard.closeConfirmationOpen:
                    test.wizard.confirmClose(True)
            # A refused close must not force Qt to destroy a window that still owns workers.
            if not test.window.isVisible():
                test.app.exit(1)

    def build_fixture_window():
        test.app = QGuiApplication.instance()
        test.engine, test.window, test.wizard = build_configuration_window(
            paths=paths, scanner_factory=Mock(side_effect=AssertionError("use scripted discovery")),
        )
        pages.append(test.wizard.page)
        test.wizard.pageChanged.connect(lambda: pages.append(test.wizard.page))
        QTimer.singleShot(0, drive_window)
        return test.engine, test.window, test.wizard

    with (
        patch("presentation.qt.quick.configuration_window.build_configuration_window", side_effect=build_fixture_window),
        patch("presentation.qt.measurement_worker_factories.simulation_sleep_fn", return_value=lambda _seconds: None),
        patch("app.qt_composition.connect_instruments", side_effect=AssertionError("Mock must not connect to instruments")) as connect,
        patch("pyvisa.ResourceManager", side_effect=AssertionError("Mock must not open VISA")) as visa,
        patch.object(launcher, "setup_logging", side_effect=lambda: setup_logging(paths=paths)),
    ):
        code = launcher.main(["--quick-preview", "--silent"])
    if archive is None:
        return code or 1
    connect.assert_not_called()
    visa.assert_not_called()
    test.assertFalse(isValid(test.engine))
    test.assertFalse(isValid(test.window))
    test.assertEqual(pages, ["welcome", "discovery", "rack", "power", "test", "welcome", "test",
                             "cable_loss", "amplifier", "visualization"])
    archive.update(pages=pages, qt=QGuiApplication.platformName())
    print("G1_ARCHIVE " + json.dumps(archive, ensure_ascii=False, sort_keys=True), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(launch_no_driver_mock_path(sys.argv[1]))
